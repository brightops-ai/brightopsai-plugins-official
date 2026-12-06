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
from contextlib import redirect_stdout
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
