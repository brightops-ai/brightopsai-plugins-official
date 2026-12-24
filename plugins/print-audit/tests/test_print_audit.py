"""Unit tests for print-audit CLI engine, Bambu parser, statics deltas, and 3D viewer server."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "print-audit" / "scripts"


def _load_script_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


AUDIT = _load_script_module("audit_print", SCRIPTS_DIR / "audit_print.py")
SERVE = _load_script_module("serve_report", SCRIPTS_DIR / "serve_report.py")

try:
    import trimesh as _trimesh
except ImportError:  # pragma: no cover - stdlib-only CI fallback
    _trimesh = None


def _make_box_verts_faces(
    extents: tuple[float, float, float],
    center: tuple[float, float, float],
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    """Generate watertight outward-wound axis-aligned box via trimesh (if present) or exact topology."""
    if _trimesh is not None:
        box = _trimesh.creation.box(extents=extents)
        box.apply_translation(center)
        return (
            [tuple(map(float, v)) for v in box.vertices],
            [tuple(map(int, f)) for f in box.faces],
        )

    hx, hy, hz = extents[0] * 0.5, extents[1] * 0.5, extents[2] * 0.5
    cx, cy, cz = center
    verts = [
        (cx - hx, cy - hy, cz - hz),  # 0
        (cx + hx, cy - hy, cz - hz),  # 1
        (cx + hx, cy + hy, cz - hz),  # 2
        (cx - hx, cy + hy, cz - hz),  # 3
        (cx - hx, cy - hy, cz + hz),  # 4
        (cx + hx, cy - hy, cz + hz),  # 5
        (cx + hx, cy + hy, cz + hz),  # 6
        (cx - hx, cy + hy, cz + hz),  # 7
    ]
    faces = [
        (0, 2, 1), (0, 3, 2),  # bottom (-Z)
        (4, 5, 6), (4, 6, 7),  # top (+Z)
        (0, 1, 5), (0, 5, 4),  # front (-Y)
        (2, 3, 7), (2, 7, 6),  # back (+Y)
        (1, 2, 6), (1, 6, 5),  # right (+X)
        (3, 0, 4), (3, 4, 7),  # left (-X)
    ]
    return verts, faces


def _write_boxes_stl(
    dest: Path,
    boxes: list[tuple[tuple[float, float, float], tuple[float, float, float]]],
) -> Path:
    all_v: list[tuple[float, float, float]] = []
    all_f: list[tuple[int, int, int]] = []
    for extents, center in boxes:
        v, f = _make_box_verts_faces(extents, center)
        base = len(all_v)
        all_v.extend(v)
        all_f.extend((a + base, b + base, c + base) for a, b, c in f)
    pm = AUDIT.PartMesh(name=dest.stem, vertices=all_v, faces=all_f)
    dest.write_bytes(pm.to_binary_stl_bytes())
    return dest


class TestPrintAuditEngine(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(prefix="print-audit-unit-")
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def test_clean_flat_cube_passes_strict_support_free(self) -> None:
        cube_stl = _write_boxes_stl(
            self.tmp / "clean_cube.stl",
            [((20.0, 20.0, 20.0), (0.0, 0.0, 10.0))],
        )
        report, _ = AUDIT.run_full_audit(
            target=cube_stl,
            material_key="pla",
            nozzle_mm=0.4,
            strict_support_free=True,
            slicer_override="none",
        )
        base = report["baseline"]
        self.assertEqual(base["summary"]["floating_islands"], 0)
        self.assertEqual(base["summary"]["cantilever_jumps"], 0)
        self.assertEqual(base["summary"]["overhang_area_threshold_mm2"], 0.0)
        self.assertTrue(base["parts"][0]["topology"]["is_watertight"])
        self.assertAlmostEqual(base["parts"][0]["stability"]["bed_contact_area_mm2"], 400.0, delta=10.0)
        self.assertTrue(base["strict_gate"]["passed"])

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = AUDIT.main([str(cube_stl), "--strict-support-free", "--slicer-path", "none", "--json"])
        self.assertEqual(rc, 0)

    def test_floating_island_pinpoints_xyz_and_fails_strict(self) -> None:
        floating_stl = _write_boxes_stl(
            self.tmp / "floating_boss.stl",
            [
                ((18.0, 18.0, 14.0), (0.0, 0.0, 7.0)),
                ((8.0, 8.0, 5.0), (22.0, -6.0, 12.8)),  # starts in mid-air at z = 10.3 mm!
            ],
        )
        report, _ = AUDIT.run_full_audit(
            target=floating_stl,
            material_key="silk-pla",
            object_type="cosmetic",
            strict_support_free=True,
            slicer_override="none",
        )
        base = report["baseline"]
        self.assertGreaterEqual(base["summary"]["floating_islands"], 1)
        self.assertFalse(base["strict_gate"]["passed"])

        islands = base["parts"][0]["forensics"]["floating_islands"]
        self.assertTrue(islands)
        isl = islands[0]
        self.assertAlmostEqual(isl["x_mm"], 22.0, delta=0.6)
        self.assertAlmostEqual(isl["y_mm"], -6.0, delta=0.6)
        self.assertAlmostEqual(isl["z_mm"], 10.3, delta=0.35)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = AUDIT.main([str(floating_stl), "--strict-support-free", "--slicer-path", "none"])
        self.assertNotEqual(rc, 0)

    def test_thin_neck_bracket_detects_bottleneck_and_positive_deltas(self) -> None:
        # Stacked hourglass/pedestal with a sharp thin neck along Z between z=10 and z=16
        # Touching boxes slightly overlap (0.2 mm) so Z-slicing crosses every region cleanly
        bracket_stl = _write_boxes_stl(
            self.tmp / "thin_neck_bracket.stl",
            [
                ((24.0, 24.0, 10.2), (0.0, 0.0, 5.1)),
                ((3.2, 4.0, 6.4), (0.0, 0.0, 13.0)),
                ((22.0, 22.0, 10.2), (0.0, 0.0, 21.1)),
            ],
        )
        report, _ = AUDIT.run_full_audit(
            target=bracket_stl,
            material_key="pla",
            object_type="bracket",
            try_orientations=True,
            slicer_override="none",
        )
        base = report["baseline"]
        part0 = base["parts"][0]
        necks = part0["statics"]["bottlenecks"]
        self.assertTrue(necks, "Expected structural bottleneck at thin Z neck")
        z_necks = [n for n in necks if n["axis"] == "Z"]
        self.assertTrue(z_necks)
        self.assertTrue(z_necks[0]["z_layer_peel_aligned"])
        self.assertTrue(9.5 <= z_necks[0]["location_mm"][2] <= 16.5)

        recs_by_id = {r["id"]: r for r in base["recommendations"]}
        for rec_id in ("rec_slicer_4walls_gyroid", "rec_orient_90_side", "rec_cad_root_fillet"):
            self.assertIn(rec_id, recs_by_id)
            deltas = recs_by_id[rec_id]["deltas"]
            self.assertGreater(deltas["bending_rigidity_pct"], 0.0, rec_id)
            self.assertGreater(deltas["z_layer_strength_pct"], 0.0, rec_id)

        self.assertEqual(len(base["orientations"]), 6)

    def test_tall_skinny_tower_flags_bed_stability_and_brim(self) -> None:
        tower_stl = _write_boxes_stl(
            self.tmp / "skinny_tower.stl",
            [((4.0, 4.0, 56.0), (0.0, 0.0, 28.0))],
        )
        report, _ = AUDIT.run_full_audit(
            target=tower_stl,
            material_key="pla",
            slicer_override="none",
        )
        base = report["baseline"]
        stab = base["parts"][0]["stability"]
        self.assertGreater(stab["stability_ratio"], 10.0)
        self.assertTrue(stab["brim_recommended"])
        categories = {f["category"] for f in base["findings"]}
        self.assertIn("stability", categories)
        recs_by_id = {r["id"]: r for r in base["recommendations"]}
        self.assertIn("rec_slicer_brim_spacing", recs_by_id)
        self.assertEqual(recs_by_id["rec_slicer_brim_spacing"]["deltas"]["support_waste_g"], 0.0)
        self.assertGreater(recs_by_id["rec_slicer_brim_spacing"]["deltas"]["total_filament_g"], 0.0)

    def test_3mf_production_extension_loader(self) -> None:
        v, f = _make_box_verts_faces((12.0, 10.0, 8.0), (0.0, 0.0, 4.0))
        v_xml = "\n".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in v)
        t_xml = "\n".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in f)
        child_model = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <object id="1" type="model">
      <mesh><vertices>{v_xml}</vertices><triangles>{t_xml}</triangles></mesh>
    </object>
  </resources>
</model>"""
        root_model = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter"
  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
  xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">
  <resources>
    <object id="2" type="model">
      <components>
        <component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 100 120 0"/>
      </components>
    </object>
  </resources>
  <build>
    <item objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/>
  </build>
</model>"""
        model_settings = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2"><metadata key="name" value="test-chassis"/><metadata key="extruder" value="1"/></object>
  <plate>
    <metadata key="plater_id" value="2"/>
    <metadata key="plater_name" value="Plate 2"/>
    <model_instance><metadata key="object_id" value="2"/></model_instance>
  </plate>
</config>"""
        path_3mf = self.tmp / "sample_bambu.3mf"
        with zipfile.ZipFile(path_3mf, "w") as zf:
            zf.writestr("3D/3dmodel.model", root_model)
            zf.writestr("3D/Objects/object_1.model", child_model)
            zf.writestr("Metadata/model_settings.config", model_settings)
            zf.writestr("Metadata/project_settings.config", json.dumps({"wall_loops": "3"}))

        parts, info = AUDIT.load_3mf_file(path_3mf)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].name, "test-chassis")
        self.assertEqual(parts[0].plate_id, 2)
        bmin, bmax = parts[0].bounds()
        self.assertAlmostEqual(bmin[0], 94.0, delta=0.05)
        self.assertAlmostEqual(bmax[0], 106.0, delta=0.05)
        self.assertEqual(info["project_settings"]["wall_loops"], "3")

    def test_compare_diff_export_html_and_local_server(self) -> None:
        before_stl = _write_boxes_stl(
            self.tmp / "before_design.stl",
            [
                ((16.0, 16.0, 12.0), (0.0, 0.0, 6.0)),
                ((6.0, 6.0, 4.0), (18.0, 0.0, 10.0)),
            ],
        )
        after_stl = _write_boxes_stl(
            self.tmp / "after_design.stl",
            [((16.0, 16.0, 12.0), (0.0, 0.0, 6.0))],
        )
        out_dir = self.tmp / "bundle"
        html_file = self.tmp / "standalone_report.html"

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = AUDIT.main(
                [
                    str(before_stl),
                    "--compare",
                    str(after_stl),
                    "--out-dir",
                    str(out_dir),
                    "--export-html",
                    str(html_file),
                    "--strict-support-free",
                    "--slicer-path",
                    "none",
                ]
            )
        self.assertEqual(rc, 0, "Fixed after_design.stl passes strict-support-free gate")
        self.assertTrue((out_dir / "audit.json").is_file())
        self.assertTrue((out_dir / "meshes" / "before_part_0.stl").is_file())
        self.assertTrue((out_dir / "meshes" / "after_part_0.stl").is_file())
        self.assertTrue(html_file.is_file())

        html_text = html_file.read_text(encoding="utf-8")
        self.assertIn("window.__PRINT_AUDIT_BOOTSTRAP__", html_text)
        self.assertIn("window.THREE=", html_text)
        self.assertNotIn("https://unpkg.com", html_text)

        saved_report = json.loads((out_dir / "audit.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_report["mode"], "compare")
        self.assertFalse(saved_report["comparison"]["strict_before"])
        self.assertTrue(saved_report["comparison"]["strict_after"])
        self.assertLess(saved_report["comparison"]["metrics_diff"]["floating_islands"]["delta"], 0)

        # Verify non-loopback bind is rejected
        with self.assertRaises(ValueError):
            SERVE.create_report_server(out_dir, host="0.0.0.0", port=0)

        # Start local HTTP server on ephemeral port and verify every route cleanly
        server, port = SERVE.create_report_server(out_dir, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        base_url = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base_url}/favicon.ico", timeout=5) as r_fav:
            self.assertEqual(r_fav.status, 204)

        with urllib.request.urlopen(f"{base_url}/", timeout=5) as r_idx:
            self.assertEqual(r_idx.status, 200)
            self.assertIn("Print Audit Workbench", r_idx.read().decode("utf-8"))

        with urllib.request.urlopen(f"{base_url}/api/report", timeout=5) as r_rep:
            self.assertEqual(r_rep.status, 200)
            api_rep = json.loads(r_rep.read().decode("utf-8"))
            self.assertEqual(api_rep["mode"], "compare")

        with urllib.request.urlopen(f"{base_url}/api/mesh/before_part_0", timeout=5) as r_mesh:
            self.assertEqual(r_mesh.status, 200)
            stl_bytes = r_mesh.read()
            self.assertGreater(len(stl_bytes), 84)

        with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
            urllib.request.urlopen(f"{base_url}/api/mesh/..%2Faudit.json", timeout=5)
        self.assertIn(ctx_bad.exception.code, (400, 404))
        ctx_bad.exception.close()

        plan_body = json.dumps(
            {
                "selected_ids": ["rec_slicer_4walls_gyroid"],
                "selected_recommendations": [],
                "combined_deltas": {"bending_rigidity_pct": 42.0},
                "action_prompt": "Apply 4 wall loops.",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/api/export-plan",
            data=plan_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r_post:
            self.assertEqual(r_post.status, 200)
            resp_json = json.loads(r_post.read().decode("utf-8"))
            self.assertTrue(resp_json["ok"])

        fixes_file = out_dir / "selected_fixes.json"
        self.assertTrue(fixes_file.is_file())
        fixes_data = json.loads(fixes_file.read_text(encoding="utf-8"))
        self.assertEqual(fixes_data["selected_ids"], ["rec_slicer_4walls_gyroid"])

    def test_mocked_bambu_cli_warnings_and_rc_minus_101_collision(self) -> None:
        mock_slicer = self.tmp / "mock_bambu_cli.py"
        mock_slicer.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json, os, sys, zipfile
                from pathlib import Path

                args = sys.argv[1:]
                outdir = Path(args[args.index("--outputdir") + 1])
                settings_arg = args[args.index("--load-settings") + 1]
                proc_path = Path(settings_arg.split(";")[1])
                proc_cfg = json.loads(proc_path.read_text(encoding="utf-8"))
                support_on = str(proc_cfg.get("enable_support", "0")) == "1"

                if not support_on:
                    rj = {
                        "return_code": 0,
                        "error_string": "Success.",
                        "wall_loops": 2,
                        "sparse_infill_density": 15.0,
                        "sliced_plates": [
                            {
                                "id": 1,
                                "total_predication": 2400.0,
                                "feature_type_times": {"Overhang wall": 54.2, "Bridge": 31.0},
                                "filaments": [{"id": 1, "total_used_g": 18.4}],
                                "warning_message": (
                                    "It seems object model.stl has floating regions.\\n"
                                    "It seems object model.stl has floating cantilever."
                                ),
                                "objects": [],
                            }
                        ],
                    }
                    (outdir / "result.json").write_text(json.dumps(rj), encoding="utf-8")
                    slice_xml = '''<?xml version="1.0" encoding="UTF-8"?>
                    <config>
                      <plate>
                        <metadata key="index" value="1"/>
                        <metadata key="prediction" value="2400"/>
                        <metadata key="weight" value="18.4"/>
                        <metadata key="outside" value="false"/>
                        <metadata key="support_used" value="false"/>
                        <warning msg="floating_regions_detected"/>
                      </plate>
                    </config>'''
                    with zipfile.ZipFile(outdir / "sliced.3mf", "w") as zf:
                        zf.writestr("Metadata/slice_info.config", slice_xml)
                    sys.exit(0)
                else:
                    rj = {
                        "return_code": -101,
                        "error_string": "Gcode path conflicts detected between support tree and adjacent object.",
                        "sliced_plates": [
                            {
                                "id": 1,
                                "total_predication": 2910.0,
                                "feature_type_times": {"Support": 340.0, "Support interface": 80.0},
                                "filaments": [{"id": 1, "total_used_g": 22.1}],
                                "warning_message": "Support tree has unreached overhangs.",
                                "objects": [],
                            }
                        ],
                    }
                    (outdir / "result.json").write_text(json.dumps(rj), encoding="utf-8")
                    sys.exit(155)
                """
            ),
            encoding="utf-8",
        )
        mock_slicer.chmod(mock_slicer.stat().st_mode | stat.S_IXUSR)

        part_stl = _write_boxes_stl(
            self.tmp / "mock_target.stl",
            [((20.0, 20.0, 12.0), (0.0, 0.0, 6.0))],
        )
        report, _ = AUDIT.run_full_audit(
            target=part_stl,
            material_key="silk-pla",
            object_type="cosmetic",
            probe_supports=True,
            slicer_override=str(mock_slicer),
        )
        base = report["baseline"]
        slicer = base["slicer"]
        self.assertTrue(slicer["slicer_available"])
        self.assertEqual(slicer["pass1"]["total_grams"], 18.4)
        self.assertGreaterEqual(len(slicer["pass1"]["warnings"]), 2)
        self.assertTrue(slicer["support_delta"]["collision_rc_101"])
        self.assertAlmostEqual(slicer["support_delta"]["extra_grams"], 3.7, places=2)

        cats = {f["category"] for f in base["findings"]}
        self.assertIn("slicer_warning", cats)
        self.assertIn("plate_collision", cats)
        self.assertFalse(base["strict_gate"]["passed"])

        recs_by_id = {r["id"]: r for r in base["recommendations"]}
        tree_rec = recs_by_id["rec_slicer_tree_supports"]
        self.assertTrue(tree_rec["deltas"]["support_is_new"])
        self.assertEqual(tree_rec["deltas"]["support_waste_pct"], 0.0)
        self.assertAlmostEqual(tree_rec["deltas"]["support_waste_g"], 3.7, places=2)
        md_text = AUDIT.format_markdown_summary(report)
        self.assertIn("New (+3.70g)", md_text)
        self.assertNotIn("+100% (+3.7g)", md_text)

    def test_thin_walled_solid_mass_cap_and_viewer_defaults(self) -> None:
        # Thin 40x40x1.4 mm shell-like plate where 2 wall loops already fill nearly 100% of volume
        thin_stl = _write_boxes_stl(
            self.tmp / "thin_shell_panel.stl",
            [((40.0, 40.0, 1.4), (0.0, 0.0, 0.7))],
        )
        report, meshes = AUDIT.run_full_audit(
            target=thin_stl,
            material_key="silk-pla",
            object_type="cosmetic",
            slicer_override="none",
        )
        base = report["baseline"]
        solid_mass_g = base["summary"]["solid_mass_g"]
        base_grams = base["summary"]["filament_g"]
        recs_by_id = {r["id"]: r for r in base["recommendations"]}
        walls_delta_g = recs_by_id["rec_slicer_4walls_gyroid"]["deltas"]["total_filament_g"]
        self.assertLessEqual(
            base_grams + walls_delta_g,
            solid_mass_g + 1e-6,
            f"4-wall estimate {base_grams + walls_delta_g}g exceeded solid mass {solid_mass_g}g",
        )

        # Also verify cap holds when Pass 1 slicer reports ~94% of solid mass
        vol_mm3 = base["parts"][0]["topology"]["volume_mm3"]
        exact_solid_g = (vol_mm3 / 1000.0) * AUDIT.MATERIALS["silk-pla"]["density_g_cm3"]
        slicer_near_solid = {
            "slicer_available": True,
            "slicer_binary": "BambuStudio",
            "pass1": {
                "wall_loops": 2,
                "sparse_infill_density_pct": 15.0,
                "total_grams": round(exact_solid_g * 0.94, 3),
                "total_time_s": 600.0,
                "plates": [{"plate_id": 1, "support_used": False}],
                "warnings": [],
            },
            "support_delta": None,
        }
        capped_recs = AUDIT.generate_recommendations(
            part_reports=base["parts"],
            slicer_report=slicer_near_solid,
            findings=base["findings"],
            orientations=[],
            split_proposals=[],
            material_key="silk-pla",
            nozzle_mm=0.4,
            object_type="cosmetic",
            support_policy="minimal",
        )
        w_rec = next(r for r in capped_recs if r["id"] == "rec_slicer_4walls_gyroid")
        self.assertLessEqual(
            slicer_near_solid["pass1"]["total_grams"] + w_rec["deltas"]["total_filament_g"],
            exact_solid_g + 1e-6,
        )

        # Verify viewer HTML defaults: inline SVG favicon, camera presets, focus selector, split controls, and unchecked Necks
        html_out = self.tmp / "viewer_check.html"
        AUDIT.export_standalone_html(html_out, report, meshes)
        html_str = html_out.read_text(encoding="utf-8")
        self.assertIn('rel="icon" href="data:image/svg+xml,', html_str)
        self.assertIn('id="focus-select"', html_str)
        for cam in ("iso", "top", "bottom", "front", "right"):
            self.assertIn(f'data-cam="{cam}"', html_str)
        self.assertIn('id="toggle-split-preview"', html_str)
        self.assertIn('id="btn-reset-cut"', html_str)
        self.assertIn("<h2>What-If Fixes &amp; Expected % Deltas</h2>", html_str)
        self.assertNotIn("<code>%</code>", html_str)
        self.assertIn('<input type="checkbox" id="toggle-necks">', html_str)
        self.assertNotIn('<input type="checkbox" id="toggle-necks" checked>', html_str)

    def test_viewer_app_js_syntax_check(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")
        app_js = PLUGIN_ROOT / "skills" / "print-audit" / "viewer" / "app.js"
        proc = subprocess.run([node_bin, "--check", str(app_js)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_obj_negative_face_indices_in_stdlib_and_geo_backends(self) -> None:
        # Interleave vertex groups with negative relative face indices (-4 -3 -2 / -4 -2 -1)
        obj_text = textwrap.dedent(
            """\
            # Bottom quad at z=0 and top quad at z=10 using negative OBJ indices
            v -10.0 -10.0 0.0
            v  10.0 -10.0 0.0
            v  10.0  10.0 0.0
            v -10.0  10.0 0.0
            f -4 -2 -3
            f -4 -1 -2
            v -10.0 -10.0 10.0
            v  10.0 -10.0 10.0
            v  10.0  10.0 10.0
            v -10.0  10.0 10.0
            f -4 -3 -2 -1
            f -8 -7 -3 -4
            f -6 -5 -1 -2
            f -7 -6 -2 -3
            f -5 -8 -4 -1
            """
        )
        obj_path = self.tmp / "negative_faces.obj"
        obj_path.write_text(obj_text, encoding="utf-8")

        with mock.patch.object(AUDIT, "HAS_GEO_DEPS", False):
            pm_stdlib = AUDIT.load_obj_file(obj_path)
        self.assertEqual(len(pm_stdlib.vertices), 8)
        self.assertEqual(len(pm_stdlib.faces), 12)

        report, _ = AUDIT.run_full_audit(
            target=obj_path,
            material_key="pla",
            strict_support_free=True,
            slicer_override="none",
        )
        part0 = report["baseline"]["parts"][0]
        self.assertEqual(part0["topology"]["triangle_count"], 12)
        self.assertTrue(part0["topology"]["is_watertight"])
        self.assertAlmostEqual(part0["stability"]["bed_contact_area_mm2"], 400.0, delta=5.0)
        self.assertTrue(report["baseline"]["strict_gate"]["passed"])

    def test_3mf_repeated_instances_preserve_distinct_plates_and_part_ids(self) -> None:
        v, f = _make_box_verts_faces((14.0, 14.0, 8.0), (0.0, 0.0, 4.0))
        v_xml = "\n".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in v)
        t_xml = "\n".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in f)
        root_model = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <object id="2" type="model">
      <mesh><vertices>{v_xml}</vertices><triangles>{t_xml}</triangles></mesh>
    </object>
  </resources>
  <build>
    <item objectid="2" transform="1 0 0 0 1 0 0 0 1 40 40 0" printable="1"/>
    <item objectid="2" transform="1 0 0 0 1 0 0 0 1 200 40 0" printable="1"/>
  </build>
</model>"""
        model_settings = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2"><metadata key="name" value="aero-disc"/><metadata key="extruder" value="1"/></object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <metadata key="plater_name" value="Plate 1"/>
    <model_instance>
      <metadata key="object_id" value="2"/>
      <metadata key="instance_id" value="0"/>
    </model_instance>
  </plate>
  <plate>
    <metadata key="plater_id" value="2"/>
    <metadata key="plater_name" value="Plate 2"/>
    <model_instance>
      <metadata key="object_id" value="2"/>
      <metadata key="instance_id" value="1"/>
    </model_instance>
  </plate>
</config>"""
        path_3mf = self.tmp / "two_plates_same_object.3mf"
        with zipfile.ZipFile(path_3mf, "w") as zf:
            zf.writestr("3D/3dmodel.model", root_model)
            zf.writestr("Metadata/model_settings.config", model_settings)

        report, _ = AUDIT.run_full_audit(target=path_3mf, slicer_override="none")
        parts = report["baseline"]["parts"]
        self.assertEqual(len(parts), 2)
        self.assertEqual([p["plate_id"] for p in parts], [1, 2])
        self.assertEqual([p["part_id"] for p in parts], ["part_0", "part_1"])
        self.assertEqual(report["baseline"]["summary"]["plate_count"], 2)
        for sp_prop in report["baseline"]["split_proposals"]:
            self.assertIn(sp_prop["part_id"], ("part_0", "part_1"))

    def test_hollow_nested_contour_preserves_annular_cavity_area(self) -> None:
        # Explicit watertight square tube: outer 20x20 mm (400 mm^2), inner hole 12x12 mm (144 mm^2) => 256 mm^2
        ro, ri, h = 10.0, 6.0, 10.0
        verts = [
            # Outer bottom 0..3, outer top 4..7
            (-ro, -ro, 0.0), (ro, -ro, 0.0), (ro, ro, 0.0), (-ro, ro, 0.0),
            (-ro, -ro, h), (ro, -ro, h), (ro, ro, h), (-ro, ro, h),
            # Inner bottom 8..11, inner top 12..15
            (-ri, -ri, 0.0), (ri, -ri, 0.0), (ri, ri, 0.0), (-ri, ri, 0.0),
            (-ri, -ri, h), (ri, -ri, h), (ri, ri, h), (-ri, ri, h),
        ]
        faces = [
            # Outer walls (outward normals)
            (0, 1, 5), (0, 5, 4),
            (1, 2, 6), (1, 6, 5),
            (2, 3, 7), (2, 7, 6),
            (3, 0, 4), (3, 4, 7),
            # Inner walls (normals pointing inward into the hole)
            (8, 12, 13), (8, 13, 9),
            (9, 13, 14), (9, 14, 10),
            (10, 14, 15), (10, 15, 11),
            (11, 15, 12), (11, 12, 8),
            # Bottom annular ring (-Z normal)
            (0, 9, 1), (0, 8, 9),
            (1, 10, 2), (1, 9, 10),
            (2, 11, 3), (2, 10, 11),
            (3, 8, 0), (3, 11, 8),
            # Top annular ring (+Z normal)
            (4, 5, 13), (4, 13, 12),
            (5, 6, 14), (5, 14, 13),
            (6, 7, 15), (6, 15, 14),
            (7, 4, 12), (7, 12, 15),
        ]
        tube_stl = self.tmp / "hollow_tube.stl"
        tube_stl.write_bytes(AUDIT.PartMesh("hollow_tube", verts, faces).to_binary_stl_bytes())

        report, _ = AUDIT.run_full_audit(target=tube_stl, slicer_override="none")
        bed_area = report["baseline"]["parts"][0]["stability"]["bed_contact_area_mm2"]
        self.assertAlmostEqual(bed_area, 256.0, delta=2.0)

    def test_rotated_45deg_beam_uses_principal_moment_of_inertia(self) -> None:
        # 20 x 2 x 12 mm beam rotated 45 degrees in XY: true I_min = (20 * 2^3) / 12 = 13.33 mm^4 (not ~673 mm^4)
        v, f = _make_box_verts_faces((20.0, 2.0, 12.0), (0.0, 0.0, 6.0))
        c45 = 0.7071067811865476
        rot_v = [(x * c45 - y * c45, x * c45 + y * c45, z) for x, y, z in v]
        pm = AUDIT.PartMesh("rotated_beam", rot_v, f)
        stat = AUDIT.analyze_part_statics(pm, material_key="pla", nozzle_mm=0.4, object_type="bracket")
        z_ax = stat["principal_axes"]["Z"]
        self.assertAlmostEqual(z_ax["min_i_min_mm4"], 13.33, delta=0.5)
        self.assertAlmostEqual(z_ax["min_s_min_mm3"], 13.33, delta=0.6)

    def test_supported_stacked_shells_pass_and_tall_sweep_exceeds_300mm(self) -> None:
        # Two disconnected watertight boxes where upper box (z=10..16) rests directly on lower box (z=0..10)
        stacked_stl = _write_boxes_stl(
            self.tmp / "stacked_supported.stl",
            [
                ((20.0, 20.0, 10.0), (0.0, 0.0, 5.0)),
                ((10.0, 10.0, 6.0), (0.0, 0.0, 13.0)),
            ],
        )
        rep_stack, _ = AUDIT.run_full_audit(
            target=stacked_stl,
            strict_support_free=True,
            slicer_override="none",
        )
        self.assertEqual(rep_stack["baseline"]["summary"]["floating_islands"], 0)
        self.assertTrue(rep_stack["baseline"]["strict_gate"]["passed"])

        # 330 mm tall model (> 1,500 layers at 0.2 mm) with a floating boss at z = 318 mm
        tall_stl = _write_boxes_stl(
            self.tmp / "tall_with_upper_island.stl",
            [
                ((30.0, 30.0, 330.0), (0.0, 0.0, 165.0)),
                ((8.0, 8.0, 6.0), (26.0, 0.0, 321.0)),  # starts in mid-air at z = 318.0 mm (> 300 mm!)
            ],
        )
        rep_tall, _ = AUDIT.run_full_audit(
            target=tall_stl,
            strict_support_free=True,
            slicer_override="none",
        )
        forensics = rep_tall["baseline"]["parts"][0]["forensics"]
        self.assertFalse(forensics["sweep_incomplete"])
        self.assertGreater(forensics["swept_layers"], 1600)
        self.assertTrue(any(isl["z_mm"] > 315.0 for isl in forensics["floating_islands"]))
        self.assertFalse(rep_tall["baseline"]["strict_gate"]["passed"])

    def test_surface_to_surface_clearance_catches_face_gap_and_intersections(self) -> None:
        # Small 2x2x2 box facing the center of a 40x40x40 box: surface gap is 0.12 mm while all big-box vertices are >20 mm away!
        v_big, f_big = _make_box_verts_faces((40.0, 40.0, 40.0), (-20.0, 0.0, 20.0))
        v_small, f_small = _make_box_verts_faces((2.0, 2.0, 2.0), (1.12, 0.0, 20.0))
        pm_big = AUDIT.PartMesh("big_wall", v_big, f_big, plate_id=1)
        pm_small = AUDIT.PartMesh("small_pin", v_small, f_small, plate_id=1)

        cls_gap = AUDIT.compute_multi_part_clearances([pm_big, pm_small], ["part_0", "part_1"])
        self.assertEqual(len(cls_gap), 1)
        self.assertAlmostEqual(cls_gap[0]["min_clearance_mm"], 0.12, places=2)
        self.assertEqual(cls_gap[0]["part_a_id"], "part_0")
        self.assertEqual(cls_gap[0]["part_b_id"], "part_1")

        # Penetrating / intersecting boxes must report 0.0 mm clearance
        v_pen, f_pen = _make_box_verts_faces((2.0, 2.0, 2.0), (-0.4, 0.0, 20.0))
        pm_pen = AUDIT.PartMesh("penetrating_pin", v_pen, f_pen, plate_id=1)
        cls_pen = AUDIT.compute_multi_part_clearances([pm_big, pm_pen], ["part_0", "part_1"])
        self.assertEqual(len(cls_pen), 1)
        self.assertEqual(cls_pen[0]["min_clearance_mm"], 0.0)

    def test_empty_meshes_rejected_and_levitating_part_fails_strict_gate(self) -> None:
        # 84-byte binary STL with 0 triangles must be rejected instead of passing strict gate
        empty_stl = self.tmp / "empty.stl"
        empty_stl.write_bytes(b"\x00" * 84)
        with self.assertRaises(ValueError):
            AUDIT.run_full_audit(target=empty_stl, strict_support_free=True, slicer_override="none")

        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc_empty = AUDIT.main([str(empty_stl), "--strict-support-free", "--slicer-path", "none"])
        self.assertEqual(rc_empty, 1)

        # Levitating cube starting at Z = 10 mm with no slicer must fail strict_gate
        lev_stl = _write_boxes_stl(
            self.tmp / "levitating_cube.stl",
            [((20.0, 20.0, 20.0), (0.0, 0.0, 20.0))],
        )
        rep_lev, _ = AUDIT.run_full_audit(
            target=lev_stl,
            strict_support_free=True,
            slicer_override="none",
        )
        self.assertIn("levitating_part", {f["category"] for f in rep_lev["baseline"]["findings"]})
        self.assertFalse(rep_lev["baseline"]["strict_gate"]["passed"])

    def test_slicer_failures_relative_paths_3mf_pass1_and_ams_interface_validation(self) -> None:
        # Build a mock slicer that records received process settings and verifies input file existence from cwd=td
        log_json = self.tmp / "slicer_invocations.json"
        mock_slicer = self.tmp / "rel_mock_slicer.py"
        mock_slicer.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json, sys
                from pathlib import Path

                args = sys.argv[1:]
                outdir = Path(args[args.index("--outputdir") + 1])
                settings_arg = args[args.index("--load-settings") + 1]
                proc_cfg = json.loads(Path(settings_arg.split(";")[1]).read_text(encoding="utf-8"))
                input_file = Path(args[-1])
                assert input_file.is_file(), f"Input file missing from slicer cwd: {{input_file}}"

                log_path = Path({json.dumps(str(log_json))})
                entries = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
                entries.append(proc_cfg)
                log_path.write_text(json.dumps(entries), encoding="utf-8")

                rj = {{
                    "return_code": 0,
                    "error_string": "Success.",
                    "wall_loops": 4,
                    "sparse_infill_density": 20.0,
                    "sliced_plates": [
                        {{
                            "id": 1,
                            "total_predication": 1200.0,
                            "feature_type_times": {{}},
                            "filaments": [{{"id": 1, "total_used_g": 12.0 if proc_cfg.get("enable_support") == "0" else 15.5}}],
                            "warning_message": "",
                            "objects": [],
                        }}
                    ],
                }}
                (outdir / "result.json").write_text(json.dumps(rj), encoding="utf-8")
                """
            ),
            encoding="utf-8",
        )
        mock_slicer.chmod(mock_slicer.stat().st_mode | stat.S_IXUSR)

        # 1. Create a 3MF with enable_support="1" in project_settings and NO interface filament
        v, f = _make_box_verts_faces((16.0, 16.0, 10.0), (0.0, 0.0, 5.0))
        v_xml = "\n".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in v)
        t_xml = "\n".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in f)
        model_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources><object id="1" type="model"><mesh><vertices>{v_xml}</vertices><triangles>{t_xml}</triangles></mesh></object></resources>
  <build><item objectid="1" printable="1"/></build>
</model>"""
        single_fil_3mf = self.tmp / "preset_supported.3mf"
        with zipfile.ZipFile(single_fil_3mf, "w") as zf:
            zf.writestr("3D/3dmodel.model", model_xml)
            zf.writestr(
                "Metadata/project_settings.config",
                json.dumps({"enable_support": "1", "filament_type": ["PLA"]}),
            )

        # Invoke using RELATIVE paths for both target and slicer binary
        old_cwd = Path.cwd()
        os.chdir(self.tmp)
        try:
            rep_unval, _ = AUDIT.run_full_audit(
                target=Path("preset_supported.3mf"),
                material_key="pla",
                support_policy="ams-interface",
                probe_supports=True,
                slicer_override="./rel_mock_slicer.py",
            )
        finally:
            os.chdir(old_cwd)

        calls = json.loads(log_json.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["enable_support"], "0", "Pass 1 must force supports off even on 3MF")
        self.assertNotEqual(
            calls[1]["support_top_z_distance"],
            "0",
            "ams-interface without dedicated interface filament must not set 0 mm Top Z",
        )
        self.assertFalse(rep_unval["baseline"]["slicer"]["ams_interface_validated"])
        tree_rec_unval = next(
            r for r in rep_unval["baseline"]["recommendations"] if r["id"] == "rec_slicer_tree_supports"
        )
        self.assertIn("0.20", tree_rec_unval["action_summary"])

        # 2. Now validate a 3MF with a compatible breakaway interface filament (PLA model + PETG interface on slot 2)
        log_json.unlink()
        ams_3mf = self.tmp / "valid_ams.3mf"
        with zipfile.ZipFile(ams_3mf, "w") as zf:
            zf.writestr("3D/3dmodel.model", model_xml)
            zf.writestr(
                "Metadata/project_settings.config",
                json.dumps(
                    {
                        "support_interface_filament": "2",
                        "filament_type": ["PLA", "PETG"],
                        "filament_settings_id": ["Bambu PLA Basic", "Bambu PETG HF"],
                    }
                ),
            )
        rep_ams, _ = AUDIT.run_full_audit(
            target=ams_3mf,
            material_key="pla",
            support_policy="ams-interface",
            probe_supports=True,
            slicer_override=str(mock_slicer),
        )
        calls_ams = json.loads(log_json.read_text(encoding="utf-8"))
        self.assertTrue(rep_ams["baseline"]["slicer"]["ams_interface_validated"])
        self.assertEqual(calls_ams[1]["support_top_z_distance"], "0")
        self.assertEqual(calls_ams[1]["support_interface_filament"], "2")

        # 3. Verify Pass 2 TimeoutExpired preserves Pass 1 data, omits fabricated support_delta, and fails strict gate
        real_run = subprocess.run

        def _timeout_on_pass2(cmd, *a, **kw):
            if any("process_pass2.json" in str(part) for part in cmd):
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=180)
            return real_run(cmd, *a, **kw)

        with mock.patch.object(AUDIT.subprocess, "run", side_effect=_timeout_on_pass2):
            rep_to, _ = AUDIT.run_full_audit(
                target=ams_3mf,
                material_key="pla",
                probe_supports=True,
                strict_support_free=True,
                slicer_override=str(mock_slicer),
            )
        s_to = rep_to["baseline"]["slicer"]
        self.assertFalse(s_to["pass1_failed"])
        self.assertEqual(s_to["pass1"]["total_grams"], 12.0)
        self.assertTrue(s_to["pass2_failed"])
        self.assertIsNone(s_to["support_delta"])
        self.assertFalse(rep_to["baseline"]["strict_gate"]["passed"])

        # 4. Verify failed/empty Pass 1 slicer exit fails strict gate
        fail_slicer = self.tmp / "fail_slicer.py"
        fail_slicer.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('Invalid profile\\n')\nsys.exit(2)\n", encoding="utf-8")
        fail_slicer.chmod(fail_slicer.stat().st_mode | stat.S_IXUSR)
        rep_fail1, _ = AUDIT.run_full_audit(
            target=ams_3mf,
            strict_support_free=True,
            slicer_override=str(fail_slicer),
        )
        self.assertTrue(rep_fail1["baseline"]["slicer"]["pass1_failed"])
        self.assertIn("slicer_error", {f["category"] for f in rep_fail1["baseline"]["findings"]})
        self.assertFalse(rep_fail1["baseline"]["strict_gate"]["passed"])

    def test_unified_baseline_3mf_walls_unfloored_thin_section_and_snap_strain(self) -> None:
        # 1. Unified fallback baseline on 20 mm PLA cube
        cube_stl = _write_boxes_stl(
            self.tmp / "cube20.stl",
            [((20.0, 20.0, 20.0), (0.0, 0.0, 10.0))],
        )
        rep_cube, _ = AUDIT.run_full_audit(target=cube_stl, material_key="pla", slicer_override="none")
        sum_g = rep_cube["baseline"]["summary"]["filament_g"]
        rec_4w = next(
            r for r in rep_cube["baseline"]["recommendations"] if r["id"] == "rec_slicer_4walls_gyroid"
        )
        self.assertAlmostEqual(
            rec_4w["deltas"]["total_filament_pct"],
            round(rec_4w["deltas"]["total_filament_g"] / sum_g * 100.0, 1),
            places=1,
        )

        # 2. 6-wall 3MF without slicer evaluates 6 -> 8 walls (not 2 -> 4)
        v, f = _make_box_verts_faces((24.0, 24.0, 16.0), (0.0, 0.0, 8.0))
        v_xml = "\n".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in v)
        t_xml = "\n".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in f)
        six_wall_3mf = self.tmp / "six_walls.3mf"
        with zipfile.ZipFile(six_wall_3mf, "w") as zf:
            zf.writestr(
                "3D/3dmodel.model",
                f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources><object id="1" type="model"><mesh><vertices>{v_xml}</vertices><triangles>{t_xml}</triangles></mesh></object></resources><build><item objectid="1" printable="1"/></build></model>',
            )
            zf.writestr(
                "Metadata/project_settings.config",
                json.dumps({"wall_loops": "6", "sparse_infill_density": "30%"}),
            )
        rep_6w, _ = AUDIT.run_full_audit(target=six_wall_3mf, slicer_override="none")
        rec_6w = next(
            r for r in rep_6w["baseline"]["recommendations"] if r["id"] == "rec_slicer_4walls_gyroid"
        )
        self.assertIn("6 -> 8", rec_6w["title"])
        self.assertIn("30%", rec_6w["title"])

        # 3. Thin 1.4 mm panel (already solid at 2 walls) reports 0.0% stiffness & Z-strength change (no 12%/15% floor)
        thin_stl = _write_boxes_stl(
            self.tmp / "thin_1_4mm.stl",
            [((40.0, 40.0, 1.4), (0.0, 0.0, 0.7))],
        )
        rep_thin, _ = AUDIT.run_full_audit(target=thin_stl, material_key="pla", slicer_override="none")
        rec_thin_4w = next(
            r for r in rep_thin["baseline"]["recommendations"] if r["id"] == "rec_slicer_4walls_gyroid"
        )
        self.assertEqual(rec_thin_4w["deltas"]["bending_rigidity_pct"], 0.0)
        self.assertEqual(rec_thin_4w["deltas"]["z_layer_strength_pct"], 0.0)

        # 4. Supports-off Pass 1 + probed Pass 2 never subtracts hypothetical support mass from baseline filament
        slicer_probe_only = {
            "slicer_available": True,
            "slicer_binary": "BambuStudio",
            "pass1": {
                "return_code": 0,
                "wall_loops": 2,
                "sparse_infill_density_pct": 15.0,
                "total_grams": 5.0,
                "total_time_s": 600.0,
                "plates": [{"plate_id": 1, "support_used": False}],
                "warnings": [{"plate_id": 1, "message": "floating_regions"}],
            },
            "support_delta": {
                "extra_grams": 8.0,
                "extra_time_s": 900.0,
                "collision_rc_101": False,
            },
        }
        findings_ov = [{"id": "F1", "category": "floating_island", "location_mm": [0.0, 0.0, 5.0]}]
        recs_probe = AUDIT.generate_recommendations(
            part_reports=rep_cube["baseline"]["parts"],
            slicer_report=slicer_probe_only,
            findings=findings_ov,
            orientations=[],
            split_proposals=rep_cube["baseline"]["split_proposals"],
            material_key="silk-pla",
            nozzle_mm=0.4,
            object_type="cosmetic",
            support_policy="minimal",
        )
        for r in recs_probe:
            d = r["deltas"]
            self.assertGreater(
                5.0 + d["total_filament_g"],
                0.0,
                f"Recommendation {r['id']} produced negative implied final mass",
            )
            if r["id"] in ("rec_orient_90_side", "rec_cad_chamfer_teardrop", "rec_split_snap_together", "rec_material_pla"):
                self.assertEqual(d["support_waste_g"], 0.0, r["id"])
                self.assertGreater(d["avoided_probe_support_g"], 0.0, r["id"])

        # 5. Material-aware XY snap-clip sizing obeys 70%-of-yield limit for every supported filament
        pm_cube = AUDIT.PartMesh("cube20", *_make_box_verts_faces((20.0, 20.0, 20.0), (0.0, 0.0, 10.0)))
        for mat_key, mat_info in AUDIT.MATERIALS.items():
            props = AUDIT.propose_split_planes([pm_cube], rep_cube["baseline"]["parts"], material_key=mat_key)
            self.assertTrue(props)
            spec = props[0]["snap_clip_spec"]
            self.assertTrue(spec["xy_oriented_required"])
            self.assertLessEqual(spec["root_strain_pct"], round(0.70 * mat_info["yield_strain_pct"], 2) + 1e-6, mat_key)

    def test_serve_report_security_headers_and_viewer_accessibility_contracts(self) -> None:
        cube_stl = _write_boxes_stl(
            self.tmp / "sec_cube.stl",
            [((16.0, 16.0, 16.0), (0.0, 0.0, 8.0))],
        )
        out_dir = self.tmp / "sec_bundle"
        rep, meshes = AUDIT.run_full_audit(target=cube_stl, slicer_override="none")
        AUDIT.write_report_bundle(out_dir, rep, meshes)

        server, port = SERVE.create_report_server(out_dir, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        base_url = f"http://127.0.0.1:{port}"
        valid_body = json.dumps({"selected_ids": ["rec_slicer_4walls_gyroid"]}).encode("utf-8")

        # 1. DNS-rebinding / port-mismatch Host headers must be rejected with 403 on GET and POST
        for bad_host in (f"evil.example:{port}", "127.0.0.1:9999", "localhost"):
            req_get = urllib.request.Request(f"{base_url}/api/report", headers={"Host": bad_host})
            with self.assertRaises(urllib.error.HTTPError) as ctx_h:
                urllib.request.urlopen(req_get, timeout=5)
            self.assertEqual(ctx_h.exception.code, 403, bad_host)
            ctx_h.exception.close()

        # 2. Foreign or null Origin headers must be rejected with 403
        for bad_origin in ("http://evil.example", "null", "http://127.0.0.1:9999"):
            req_orig = urllib.request.Request(
                f"{base_url}/api/export-plan",
                data=valid_body,
                headers={"Content-Type": "application/json", "Origin": bad_origin},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_o:
                urllib.request.urlopen(req_orig, timeout=5)
            self.assertEqual(ctx_o.exception.code, 403, bad_origin)
            ctx_o.exception.close()

        # 3. Simple-CORS Content-Type (text/plain) must be rejected with 415 without writing selected_fixes.json
        req_ct = urllib.request.Request(
            f"{base_url}/api/export-plan",
            data=valid_body,
            headers={"Content-Type": "text/plain", "Origin": f"http://127.0.0.1:{port}"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx_ct:
            urllib.request.urlopen(req_ct, timeout=5)
        self.assertEqual(ctx_ct.exception.code, 415)
        ctx_ct.exception.close()
        self.assertFalse((out_dir / "selected_fixes.json").exists())

        # 4. Same-origin loopback Origin + application/json succeeds
        req_ok = urllib.request.Request(
            f"{base_url}/api/export-plan",
            data=valid_body,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Origin": f"http://127.0.0.1:{port}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp_ok:
            self.assertEqual(resp_ok.status, 200)
        self.assertTrue((out_dir / "selected_fixes.json").is_file())

        # 5. Verify viewer JS includes GPU disposal, keyboard button semantics, checkbox aria-label, part_id & datasetRole scoping
        app_js_text = (PLUGIN_ROOT / "skills" / "print-audit" / "viewer" / "app.js").read_text(encoding="utf-8")
        self.assertIn("obj.geometry.dispose()", app_js_text)
        self.assertIn('card.setAttribute("role", "button")', app_js_text)
        self.assertIn('card.setAttribute("tabindex", "0")', app_js_text)
        self.assertIn('aria-label="${escapeHtml(`Select fix: ${cleanTitle}`)}"', app_js_text)
        self.assertIn("activeSplitProp.part_id", app_js_text)
        self.assertIn("datasetRole: src.role", app_js_text)


if __name__ == "__main__":
    unittest.main()
