#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "trimesh>=4.0",
#   "shapely>=2.0",
#   "numpy>=1.26",
#   "scipy>=1.11",
# ]
# ///
"""Cross-harness 3D printability, Bambu Studio two-pass slicer, and FDM statics engine.

Runs standalone via `uv run audit_print.py <target>` (installing trimesh, shapely,
numpy, and scipy in an isolated ephemeral environment) and also includes a pure
standard-library geometry fallback so unit tests and lightweight environments
work without compiled extensions.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict, deque
from datetime import datetime, timezone
from functools import reduce
from pathlib import Path
from typing import Any

try:
    import numpy as np
    import scipy.sparse as sp
    import scipy.sparse.csgraph as csgraph
    import trimesh
    from scipy.spatial import cKDTree
    from shapely.geometry import LineString, MultiLineString, Polygon
    from shapely.ops import polygonize, unary_union

    HAS_GEO_DEPS = True
except ImportError:  # pragma: no cover - exercised in stdlib-only CI environments
    HAS_GEO_DEPS = False


SCHEMA_VERSION = "0.1.0"
LAYER_HEIGHT_MM = 0.20
OVERHANG_THRESHOLDS_FROM_HORIZ_DEG = (15, 20, 25, 30, 35)

# Published representative anisotropic FDM mechanical properties (MPa, %, g/cm^3)
MATERIALS: dict[str, dict[str, Any]] = {
    "pla": {
        "display_name": "Basic PLA",
        "e_xy_mpa": 2850.0,
        "e_z_mpa": 2150.0,
        "sigma_xy_mpa": 52.0,
        "sigma_z_mpa": 26.0,
        "yield_strain_pct": 2.2,
        "density_g_cm3": 1.24,
        "support_threshold_deg": 25,
        "support_top_z_mm": 0.20,
        "bambu_filament_preset": "Bambu PLA Basic @BBL X1C",
        "warp_risk": "low",
        "notes": "High XY stiffness, crisp overhangs down to 25 deg from horizontal, brittle snap failure.",
    },
    "silk-pla": {
        "display_name": "Silk PLA",
        "e_xy_mpa": 2100.0,
        "e_z_mpa": 1450.0,
        "sigma_xy_mpa": 34.0,
        "sigma_z_mpa": 12.0,
        "yield_strain_pct": 2.6,
        "density_g_cm3": 1.24,
        "support_threshold_deg": 30,
        "support_top_z_mm": 0.22,
        "bambu_filament_preset": "Bambu PLA Silk @BBL X1C",
        "warp_risk": "low",
        "notes": "Elastomer-modified glossy blend: severe overhang curling past 30 deg from horizontal and ~54% weaker Z-layer bond than Basic PLA.",
    },
    "petg": {
        "display_name": "PETG",
        "e_xy_mpa": 2050.0,
        "e_z_mpa": 1550.0,
        "sigma_xy_mpa": 46.0,
        "sigma_z_mpa": 28.0,
        "yield_strain_pct": 4.2,
        "density_g_cm3": 1.27,
        "support_threshold_deg": 30,
        "support_top_z_mm": 0.25,
        "bambu_filament_preset": "Bambu PETG HF @BBL X1C",
        "warp_risk": "low",
        "notes": "Ductile 4.2% yield strain ideal for snap-fits and strong Z-bonding; supports weld tightly unless Top Z >= 0.25 mm or PLA interface is used.",
    },
    "tpu": {
        "display_name": "TPU 95A",
        "e_xy_mpa": 65.0,
        "e_z_mpa": 48.0,
        "sigma_xy_mpa": 28.0,
        "sigma_z_mpa": 22.0,
        "yield_strain_pct": 35.0,
        "density_g_cm3": 1.21,
        "support_threshold_deg": 35,
        "support_top_z_mm": 0.28,
        "bambu_filament_preset": "Bambu TPU 95A @BBL X1C",
        "warp_risk": "low",
        "notes": "Elastomeric impact and living-hinge durability; poor bridging and hard-to-remove supports.",
    },
    "abs": {
        "display_name": "ABS",
        "e_xy_mpa": 2150.0,
        "e_z_mpa": 1550.0,
        "sigma_xy_mpa": 41.0,
        "sigma_z_mpa": 21.0,
        "yield_strain_pct": 3.5,
        "density_g_cm3": 1.05,
        "support_threshold_deg": 25,
        "support_top_z_mm": 0.20,
        "bambu_filament_preset": "Bambu ABS @BBL X1C",
        "warp_risk": "high",
        "notes": "Thermal resistance (~95 C HDT) and tough ductility; requires enclosed chamber and brim on wide footprints.",
    },
    "asa": {
        "display_name": "ASA",
        "e_xy_mpa": 2100.0,
        "e_z_mpa": 1500.0,
        "sigma_xy_mpa": 40.0,
        "sigma_z_mpa": 22.0,
        "yield_strain_pct": 3.6,
        "density_g_cm3": 1.07,
        "support_threshold_deg": 25,
        "support_top_z_mm": 0.20,
        "bambu_filament_preset": "Bambu ASA @BBL X1C",
        "warp_risk": "high",
        "notes": "UV/weather-stable outdoor enclosures and brackets; enclosed chamber + brim recommended.",
    },
    "pa-cf": {
        "display_name": "PA-CF (Carbon-Fiber Nylon)",
        "e_xy_mpa": 5200.0,
        "e_z_mpa": 2300.0,
        "sigma_xy_mpa": 88.0,
        "sigma_z_mpa": 34.0,
        "yield_strain_pct": 1.9,
        "density_g_cm3": 1.25,
        "support_threshold_deg": 25,
        "support_top_z_mm": 0.22,
        "bambu_filament_preset": "Bambu PAHT-CF @BBL X1C",
        "warp_risk": "medium",
        "notes": "Ultra-stiff XY fiber reinforcement for structural brackets; requires hardened >= 0.4 mm nozzle and dry filament.",
    },
}

PALETTE_COLORS = (
    "#58A6FF",
    "#F0B429",
    "#3FB950",
    "#FF7B72",
    "#D2A8FF",
    "#79C0FF",
    "#FFA657",
)


# ---------------------------------------------------------------------------
# Lightweight Mesh Container (unifies trimesh + stdlib STL/OBJ/3MF I/O)
# ---------------------------------------------------------------------------


class PartMesh:
    """Normalized triangle mesh representation in millimeters."""

    def __init__(
        self,
        name: str,
        vertices: list[tuple[float, float, float]],
        faces: list[tuple[int, int, int]],
        plate_id: int = 1,
        color: str = "#58A6FF",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.vertices = vertices
        self.faces = faces
        self.plate_id = plate_id
        self.color = color
        self.metadata = metadata or {}
        self._tm: Any = None
        if HAS_GEO_DEPS and vertices and faces:
            self._tm = trimesh.Trimesh(
                vertices=np.asarray(vertices, dtype=np.float64),
                faces=np.asarray(faces, dtype=np.int64),
                process=True,
            )
            self.vertices = [tuple(map(float, v)) for v in self._tm.vertices]
            self.faces = [tuple(map(int, f)) for f in self._tm.faces]

    def bounds(self) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
        if not self.vertices:
            return ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
        if self._tm is not None:
            b = self._tm.bounds
            return (tuple(map(float, b[0])), tuple(map(float, b[1])))
        xs = [v[0] for v in self.vertices]
        ys = [v[1] for v in self.vertices]
        zs = [v[2] for v in self.vertices]
        return ((min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs)))

    def rotated_on_bed(self, rot_3x3: list[list[float]]) -> PartMesh:
        """Return a rotated copy shifted onto Z=0 around its XY centroid."""
        r0, r1, r2 = rot_3x3
        new_verts: list[tuple[float, float, float]] = []
        for x, y, z in self.vertices:
            nx = r0[0] * x + r0[1] * y + r0[2] * z
            ny = r1[0] * x + r1[1] * y + r1[2] * z
            nz = r2[0] * x + r2[1] * y + r2[2] * z
            new_verts.append((nx, ny, nz))
        if new_verts:
            min_z = min(v[2] for v in new_verts)
            cx = 0.5 * (min(v[0] for v in new_verts) + max(v[0] for v in new_verts))
            cy = 0.5 * (min(v[1] for v in new_verts) + max(v[1] for v in new_verts))
            new_verts = [(v[0] - cx, v[1] - cy, v[2] - min_z) for v in new_verts]
        return PartMesh(
            name=self.name,
            vertices=new_verts,
            faces=list(self.faces),
            plate_id=self.plate_id,
            color=self.color,
            metadata=dict(self.metadata),
        )

    def to_binary_stl_bytes(self) -> bytes:
        """Serialize mesh to standard binary STL bytes."""
        header = f"print-audit {self.name[:60]}".encode("ascii", errors="ignore").ljust(80, b"\x00")
        chunks = [header, struct.pack("<I", len(self.faces))]
        verts = self.vertices
        for i0, i1, i2 in self.faces:
            v0, v1, v2 = verts[i0], verts[i1], verts[i2]
            ux, uy, uz = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
            vx, vy, vz = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
            nx = uy * vz - uz * vy
            ny = uz * vx - ux * vz
            nz = ux * vy - uy * vx
            norm = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
            chunks.append(
                struct.pack(
                    "<12fH",
                    nx / norm,
                    ny / norm,
                    nz / norm,
                    v0[0],
                    v0[1],
                    v0[2],
                    v1[0],
                    v1[1],
                    v1[2],
                    v2[0],
                    v2[1],
                    v2[2],
                    0,
                )
            )
        return b"".join(chunks)


def _weld_triangles(
    triangles: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    vert_map: dict[tuple[int, int, int], int] = {}
    vertices: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    for tri in triangles:
        idxs: list[int] = []
        for vx, vy, vz in tri:
            key = (round(vx * 100000), round(vy * 100000), round(vz * 100000))
            idx = vert_map.get(key)
            if idx is None:
                idx = len(vertices)
                vert_map[key] = idx
                vertices.append((float(vx), float(vy), float(vz)))
            idxs.append(idx)
        if idxs[0] != idxs[1] and idxs[1] != idxs[2] and idxs[0] != idxs[2]:
            faces.append((idxs[0], idxs[1], idxs[2]))
    return vertices, faces


def load_stl_file(path: Path, plate_id: int = 1, color: str = "#58A6FF") -> PartMesh:
    if HAS_GEO_DEPS:
        loaded = trimesh.load(str(path), force="mesh")
        return PartMesh(
            name=path.stem,
            vertices=[tuple(map(float, v)) for v in loaded.vertices],
            faces=[tuple(map(int, f)) for f in loaded.faces],
            plate_id=plate_id,
            color=color,
        )

    raw = path.read_bytes()
    is_binary = False
    if len(raw) >= 84:
        tri_count = struct.unpack_from("<I", raw, 80)[0]
        if 84 + tri_count * 50 == len(raw):
            is_binary = True

    triangles = []
    if is_binary:
        tri_count = struct.unpack_from("<I", raw, 80)[0]
        offset = 84
        for _ in range(tri_count):
            vals = struct.unpack_from("<12fH", raw, offset)
            offset += 50
            v0 = (vals[3], vals[4], vals[5])
            v1 = (vals[6], vals[7], vals[8])
            v2 = (vals[9], vals[10], vals[11])
            triangles.append((v0, v1, v2))
    else:
        text = raw.decode("utf-8", errors="replace")
        cur: list[tuple[float, float, float]] = []
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("vertex "):
                parts = stripped.split()
                if len(parts) >= 4:
                    cur.append((float(parts[1]), float(parts[2]), float(parts[3])))
                    if len(cur) == 3:
                        triangles.append((cur[0], cur[1], cur[2]))
                        cur = []
    verts, faces = _weld_triangles(triangles)
    return PartMesh(name=path.stem, vertices=verts, faces=faces, plate_id=plate_id, color=color)


def load_obj_file(path: Path, plate_id: int = 1, color: str = "#58A6FF") -> PartMesh:
    if HAS_GEO_DEPS:
        loaded = trimesh.load(str(path), force="mesh")
        return PartMesh(
            name=path.stem,
            vertices=[tuple(map(float, v)) for v in loaded.vertices],
            faces=[tuple(map(int, f)) for f in loaded.faces],
            plate_id=plate_id,
            color=color,
        )

    vertices: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("v "):
            parts = s.split()
            vertices.append((float(parts[1]), float(parts[2]), float(parts[3])))
        elif s.startswith("f "):
            parts = s.split()[1:]
            idxs = [int(p.split("/")[0]) - 1 for p in parts]
            for k in range(1, len(idxs) - 1):
                faces.append((idxs[0], idxs[k], idxs[k + 1]))
    return PartMesh(name=path.stem, vertices=vertices, faces=faces, plate_id=plate_id, color=color)


def _parse_3mf_transform(raw: str | None) -> list[list[float]]:
    """Parse 3MF 12-float affine transform into 4x4 matrix."""
    if not raw:
        return [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ]
    vals = [float(x) for x in raw.strip().split()]
    if len(vals) != 12:
        return [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ]
    m00, m01, m02, m10, m11, m12, m20, m21, m22, m30, m31, m32 = vals
    return [
        [m00, m10, m20, m30],
        [m01, m11, m21, m31],
        [m02, m12, m22, m32],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _mat4_mul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    out = [[0.0] * 4 for _ in range(4)]
    for i in range(4):
        for j in range(4):
            out[i][j] = sum(a[i][k] * b[k][j] for k in range(4))
    return out


def _apply_mat4(
    verts: list[tuple[float, float, float]], m: list[list[float]], unit_scale: float = 1.0
) -> list[tuple[float, float, float]]:
    r0, r1, r2 = m[0], m[1], m[2]
    out: list[tuple[float, float, float]] = []
    for x, y, z in verts:
        nx = (r0[0] * x + r0[1] * y + r0[2] * z + r0[3]) * unit_scale
        ny = (r1[0] * x + r1[1] * y + r1[2] * z + r1[3]) * unit_scale
        nz = (r2[0] * x + r2[1] * y + r2[2] * z + r2[3]) * unit_scale
        out.append((nx, ny, nz))
    return out


def load_3mf_file(path: Path) -> tuple[list[PartMesh], dict[str, Any]]:
    """Parse standard and Bambu Production-Extension .3mf archives without lxml/networkx."""
    unit_scales = {
        "micron": 0.001,
        "millimeter": 1.0,
        "centimeter": 10.0,
        "inch": 25.4,
        "foot": 304.8,
        "meter": 1000.0,
    }
    project_settings: dict[str, Any] = {}
    object_names: dict[str, str] = {}
    object_extruders: dict[str, int] = {}
    object_plates: dict[str, int] = {}
    plate_names: dict[int, str] = {}
    filament_colors: list[str] = []

    with zipfile.ZipFile(path, "r") as zf:
        namelist = set(zf.namelist())
        if "Metadata/project_settings.config" in namelist:
            try:
                project_settings = json.loads(
                    zf.read("Metadata/project_settings.config").decode("utf-8", errors="replace")
                )
                raw_cols = project_settings.get("filament_colour") or []
                if isinstance(raw_cols, list):
                    filament_colors = [str(c) for c in raw_cols if str(c).startswith("#")]
            except json.JSONDecodeError:
                project_settings = {}

        if "Metadata/model_settings.config" in namelist:
            try:
                ms_root = ET.fromstring(zf.read("Metadata/model_settings.config"))
                for obj_el in ms_root.findall("object"):
                    oid = obj_el.attrib.get("id", "")
                    for md in obj_el.findall("metadata"):
                        k, v = md.attrib.get("key"), md.attrib.get("value", "")
                        if k == "name" and v:
                            object_names[oid] = v
                        elif k == "extruder" and v.isdigit():
                            object_extruders[oid] = int(v)
                for pl_el in ms_root.findall("plate"):
                    pl_id = 1
                    pl_name = ""
                    for md in pl_el.findall("metadata"):
                        k, v = md.attrib.get("key"), md.attrib.get("value", "")
                        if k == "plater_id" and v.isdigit():
                            pl_id = int(v)
                        elif k == "plater_name" and v:
                            pl_name = v
                    if pl_name:
                        plate_names[pl_id] = pl_name
                    for inst in pl_el.findall("model_instance"):
                        for md in inst.findall("metadata"):
                            if md.attrib.get("key") == "object_id":
                                object_plates[md.attrib.get("value", "")] = pl_id
            except ET.ParseError:
                pass

        # Parse all .model XML documents inside the archive
        model_xml_cache: dict[str, ET.Element] = {}
        for entry in namelist:
            if entry.endswith(".model"):
                norm_key = "/" + entry.lstrip("/")
                model_xml_cache[norm_key] = ET.fromstring(zf.read(entry))

        root_key = "/3D/3dmodel.model"
        if root_key not in model_xml_cache:
            for k in sorted(model_xml_cache):
                root_key = k
                break
        root_xml = model_xml_cache[root_key]
        unit_scale = unit_scales.get(root_xml.attrib.get("unit", "millimeter").lower(), 1.0)

        # Index all <object> nodes per model file
        objects_index: dict[tuple[str, str], ET.Element] = {}
        for mkey, mroot in model_xml_cache.items():
            for res in mroot.findall("{*}resources"):
                for obj_el in res.findall("{*}object"):
                    oid = obj_el.attrib.get("id", "")
                    if oid:
                        objects_index[(mkey, oid)] = obj_el

        def collect_object_geometry(
            model_key: str, obj_id: str, parent_mat: list[list[float]]
        ) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
            obj_el = objects_index.get((model_key, obj_id))
            if obj_el is None:
                return [], []
            all_verts: list[tuple[float, float, float]] = []
            all_faces: list[tuple[int, int, int]] = []

            mesh_el = obj_el.find("{*}mesh")
            if mesh_el is not None:
                verts_el = mesh_el.find("{*}vertices")
                tris_el = mesh_el.find("{*}triangles")
                if verts_el is not None and tris_el is not None:
                    raw_v = [
                        (
                            float(v.attrib["x"]),
                            float(v.attrib["y"]),
                            float(v.attrib["z"]),
                        )
                        for v in verts_el.findall("{*}vertex")
                    ]
                    transformed_v = _apply_mat4(raw_v, parent_mat, unit_scale)
                    base_idx = len(all_verts)
                    all_verts.extend(transformed_v)
                    for t in tris_el.findall("{*}triangle"):
                        all_faces.append(
                            (
                                base_idx + int(t.attrib["v1"]),
                                base_idx + int(t.attrib["v2"]),
                                base_idx + int(t.attrib["v3"]),
                            )
                        )

            comps_el = obj_el.find("{*}components")
            if comps_el is not None:
                for comp in comps_el.findall("{*}component"):
                    sub_id = comp.attrib.get("objectid", "")
                    sub_path = None
                    for attr_k, attr_v in comp.attrib.items():
                        if attr_k.endswith("path"):
                            sub_path = "/" + attr_v.lstrip("/")
                            break
                    target_model_key = sub_path if sub_path else model_key
                    comp_mat = _parse_3mf_transform(comp.attrib.get("transform"))
                    combined = _mat4_mul(parent_mat, comp_mat)
                    sv, sf = collect_object_geometry(target_model_key, sub_id, combined)
                    base_idx = len(all_verts)
                    all_verts.extend(sv)
                    all_faces.extend((a + base_idx, b + base_idx, c + base_idx) for a, b, c in sf)

            return all_verts, all_faces

        parts: list[PartMesh] = []
        build_el = root_xml.find("{*}build")
        items = build_el.findall("{*}item") if build_el is not None else []
        for idx, item in enumerate(items):
            if item.attrib.get("printable", "1") == "0":
                continue
            oid = item.attrib.get("objectid", "")
            item_mat = _parse_3mf_transform(item.attrib.get("transform"))
            verts, faces = collect_object_geometry(root_key, oid, item_mat)
            if not verts or not faces:
                continue
            name = object_names.get(oid) or f"object_{oid}"
            plate_id = object_plates.get(oid, 1)
            ext_idx = object_extruders.get(oid, 1) - 1
            color = (
                filament_colors[ext_idx]
                if 0 <= ext_idx < len(filament_colors)
                else PALETTE_COLORS[idx % len(PALETTE_COLORS)]
            )
            parts.append(
                PartMesh(
                    name=name,
                    vertices=verts,
                    faces=faces,
                    plate_id=plate_id,
                    color=color,
                    metadata={"object_id": oid, "plate_name": plate_names.get(plate_id, f"Plate {plate_id}")},
                )
            )

    container_info = {
        "project_settings": project_settings,
        "plate_names": plate_names,
    }
    return parts, container_info


def load_target_models(target: Path) -> tuple[list[PartMesh], str, dict[str, Any]]:
    """Load .3mf, .stl, .obj, or a directory of .stl/.obj files."""
    if not target.exists():
        raise FileNotFoundError(f"Target path does not exist: {target}")

    if target.is_dir():
        files = sorted(
            p for p in target.iterdir() if p.is_file() and p.suffix.lower() in (".stl", ".obj")
        )
        if not files:
            raise ValueError(f"No .stl or .obj files found in directory: {target.name}")
        parts: list[PartMesh] = []
        cursor_x = 0.0
        for idx, fp in enumerate(files):
            color = PALETTE_COLORS[idx % len(PALETTE_COLORS)]
            pm = (
                load_stl_file(fp, plate_id=1, color=color)
                if fp.suffix.lower() == ".stl"
                else load_obj_file(fp, plate_id=1, color=color)
            )
            bmin, bmax = pm.bounds()
            dx = bmax[0] - bmin[0]
            shift_x = cursor_x - bmin[0]
            shift_y = -0.5 * (bmin[1] + bmax[1])
            shift_z = -bmin[2] if bmin[2] < -0.05 else 0.0
            pm = PartMesh(
                name=pm.name,
                vertices=[(v[0] + shift_x, v[1] + shift_y, v[2] + shift_z) for v in pm.vertices],
                faces=pm.faces,
                plate_id=1,
                color=color,
            )
            cursor_x += dx + 15.0
            parts.append(pm)
        return parts, "stl_dir", {"project_settings": {}, "plate_names": {1: "Plate 1"}}

    ext = target.suffix.lower()
    if ext == ".3mf":
        parts, info = load_3mf_file(target)
        return parts, "3mf", info
    if ext == ".stl":
        return [load_stl_file(target)], "stl", {"project_settings": {}, "plate_names": {1: "Plate 1"}}
    if ext == ".obj":
        return [load_obj_file(target)], "obj", {"project_settings": {}, "plate_names": {1: "Plate 1"}}
    raise ValueError(f"Unsupported file extension '{ext}'. Expected .3mf, .stl, .obj, or directory.")


# ---------------------------------------------------------------------------
# Subsystem 1: Bambu Studio / OrcaSlicer Two-Pass CLI Audit
# ---------------------------------------------------------------------------


def find_slicer_binary(override: str | None = None) -> Path | None:
    """Auto-detect Bambu Studio CLI (or OrcaSlicer fallback) across OSes."""
    env_override = override or os.environ.get("PRINT_AUDIT_SLICER_PATH")
    if env_override:
        if env_override.lower() in ("none", "off", "disable", "disabled"):
            return None
        candidate = Path(env_override)
        return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None

    candidates: list[Path] = []
    sys_name = platform.system()
    if sys_name == "Darwin":
        candidates.extend(
            [
                Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"),
                Path("/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"),
            ]
        )
    elif sys_name == "Windows":
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        candidates.extend(
            [
                Path(prog) / "Bambu Studio" / "bambu-studio.exe",
                Path(prog) / "OrcaSlicer" / "orca-slicer.exe",
            ]
        )
    else:
        candidates.extend(
            [
                Path("/usr/bin/bambu-studio"),
                Path("/usr/local/bin/bambu-studio"),
                Path("/usr/bin/orca-slicer"),
            ]
        )

    for bin_name in ("bambu-studio", "BambuStudio", "orca-slicer", "OrcaSlicer"):
        found = shutil.which(bin_name)
        if found:
            candidates.insert(0, Path(found))

    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    return None


def _locate_bambu_profiles_dir(slicer_bin: Path) -> Path | None:
    rel_candidates = [
        slicer_bin.parent.parent / "Resources" / "profiles" / "BBL",
        slicer_bin.parent.parent / "resources" / "profiles" / "BBL",
        Path("/usr/share/bambu-studio/profiles/BBL"),
    ]
    for c in rel_candidates:
        if c.is_dir():
            return c
    return None


def _resolve_preset_chain(folder: Path, preset_name: str, _seen: set[str] | None = None) -> dict[str, Any]:
    """Recursively resolve Bambu Studio `inherits` and `include` JSON presets."""
    seen = _seen or set()
    if preset_name in seen:
        return {}
    seen.add(preset_name)

    target_file: Path | None = folder / f"{preset_name}.json"
    if not target_file.is_file():
        target_file = None
        for root, _, files in os.walk(folder):
            if f"{preset_name}.json" in files:
                target_file = Path(root) / f"{preset_name}.json"
                break
    if target_file is None or not target_file.is_file():
        return {}

    try:
        data = json.loads(target_file.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}

    merged: dict[str, Any] = {}
    parent = data.get("inherits")
    if isinstance(parent, str) and parent.strip():
        merged.update(_resolve_preset_chain(folder, parent.strip(), seen))
    includes = data.get("include")
    if isinstance(includes, list):
        for inc in includes:
            if isinstance(inc, str) and inc.strip():
                merged.update(_resolve_preset_chain(folder, inc.strip(), seen))
    for k, v in data.items():
        if k not in ("inherits", "include"):
            merged[k] = v
    return merged


def build_resolved_bambu_presets(
    slicer_bin: Path,
    material_key: str,
    nozzle_mm: float,
    project_settings: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build flattened machine, process, and filament dicts for Bambu CLI."""
    profiles_dir = _locate_bambu_profiles_dir(slicer_bin)
    nozzle_str = f"{nozzle_mm:.1f}"
    machine_name = str(
        project_settings.get("printer_settings_id") or f"Bambu Lab X1 Carbon {nozzle_str} nozzle"
    )
    process_name = str(
        project_settings.get("print_settings_id")
        or (f"0.20mm Standard @BBL X1C" if abs(nozzle_mm - 0.4) < 0.05 else f"{nozzle_mm * 0.5:.2f}mm Standard @BBL X1C {nozzle_str} nozzle")
    )
    mat_info = MATERIALS[material_key]
    filament_name = mat_info["bambu_filament_preset"]

    machine_cfg: dict[str, Any] = {}
    process_cfg: dict[str, Any] = {}
    filament_cfg: dict[str, Any] = {}

    if profiles_dir is not None:
        machine_cfg = _resolve_preset_chain(profiles_dir / "machine", machine_name)
        if not machine_cfg:
            machine_cfg = _resolve_preset_chain(profiles_dir / "machine", "Bambu Lab X1 Carbon 0.4 nozzle")
        process_cfg = _resolve_preset_chain(profiles_dir / "process", process_name)
        if not process_cfg:
            process_cfg = _resolve_preset_chain(profiles_dir / "process", "0.20mm Standard @BBL X1C")
        filament_cfg = _resolve_preset_chain(profiles_dir / "filament", filament_name)
        if not filament_cfg:
            filament_cfg = _resolve_preset_chain(profiles_dir / "filament", "Bambu PLA Basic @BBL X1C")

    # Fallback minimal valid configs when system preset folder is unavailable
    if not machine_cfg:
        machine_cfg = {
            "type": "machine",
            "name": machine_name,
            "printer_model": "Bambu Lab X1 Carbon",
            "gcode_flavor": "marlin",
            "nozzle_diameter": [nozzle_str],
            "printable_area": ["0x0", "256x0", "256x256", "0x256"],
            "printable_height": "250",
        }
    else:
        machine_cfg["nozzle_diameter"] = [nozzle_str]

    if not process_cfg:
        process_cfg = {
            "type": "process",
            "name": process_name,
            "layer_height": f"{min(0.20, nozzle_mm * 0.5):.2f}",
            "initial_layer_print_height": "0.20",
            "wall_loops": "2",
            "sparse_infill_density": "15%",
            "sparse_infill_pattern": "grid",
            "enable_support": "0",
            "support_type": "tree(auto)",
            "support_threshold_angle": str(mat_info["support_threshold_deg"]),
        }

    if not filament_cfg:
        filament_cfg = {
            "type": "filament",
            "name": filament_name,
            "filament_type": [material_key.upper()],
            "filament_density": [str(mat_info["density_g_cm3"])],
            "nozzle_temperature": ["220"],
        }

    return machine_cfg, process_cfg, filament_cfg


def parse_bambu_slice_outputs(
    return_code: int,
    stdout: str,
    stderr: str,
    result_json_path: Path,
    sliced_3mf_path: Path | None = None,
) -> dict[str, Any]:
    """Parse Bambu Studio CLI `result.json` and `Metadata/slice_info.config`."""
    parsed: dict[str, Any] = {
        "return_code": return_code,
        "error_string": "",
        "collision_rc_101": return_code in (-101, 155),
        "plates": [],
        "warnings": [],
        "total_grams": 0.0,
        "total_time_s": 0.0,
        "wall_loops": 2,
        "sparse_infill_density_pct": 15.0,
    }

    combined_out = f"{stdout}\n{stderr}".strip()
    if "conflict" in combined_out.lower() and return_code != 0:
        parsed["collision_rc_101"] = True

    slice_info_by_plate: dict[int, dict[str, Any]] = {}
    if sliced_3mf_path is not None and sliced_3mf_path.is_file():
        try:
            with zipfile.ZipFile(sliced_3mf_path, "r") as sz:
                if "Metadata/slice_info.config" in sz.namelist():
                    sroot = ET.fromstring(sz.read("Metadata/slice_info.config"))
                    for pl_el in sroot.findall("plate"):
                        p_idx = 1
                        meta: dict[str, str] = {}
                        for md in pl_el.findall("metadata"):
                            k, v = md.attrib.get("key", ""), md.attrib.get("value", "")
                            meta[k] = v
                            if k == "index" and v.isdigit():
                                p_idx = int(v)
                        xml_warnings: list[str] = []
                        for w_el in pl_el.findall("warning"):
                            msg = w_el.attrib.get("msg") or w_el.attrib.get("error_code") or (w_el.text or "")
                            if msg.strip():
                                xml_warnings.append(msg.strip())
                        support_fil_g = 0.0
                        for f_el in pl_el.findall("filament"):
                            if f_el.attrib.get("used_for_support", "false").lower() == "true":
                                try:
                                    support_fil_g += float(f_el.attrib.get("used_g", "0"))
                                except ValueError:
                                    pass
                        slice_info_by_plate[p_idx] = {
                            "outside": meta.get("outside", "false").lower() == "true",
                            "support_used": meta.get("support_used", "false").lower() == "true",
                            "prediction_s": float(meta.get("prediction", "0") or 0.0),
                            "weight_g": float(meta.get("weight", "0") or 0.0),
                            "support_filament_g": support_fil_g,
                            "xml_warnings": xml_warnings,
                        }
        except (zipfile.BadZipFile, ET.ParseError, OSError):
            pass

    if result_json_path.is_file():
        try:
            rj = json.loads(result_json_path.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError:
            rj = {}
        rj_rc = int(rj.get("return_code", return_code))
        parsed["return_code"] = rj_rc
        parsed["error_string"] = str(rj.get("error_string", ""))
        if rj_rc == -101 or "conflict" in parsed["error_string"].lower():
            parsed["collision_rc_101"] = True
        if "wall_loops" in rj:
            parsed["wall_loops"] = int(rj["wall_loops"])
        if "sparse_infill_density" in rj:
            parsed["sparse_infill_density_pct"] = float(rj["sparse_infill_density"])

        for sp_item in rj.get("sliced_plates", []):
            pid = int(sp_item.get("id", 1))
            ft = sp_item.get("feature_type_times", {}) or {}
            fils = sp_item.get("filaments", []) or []
            plate_g = sum(float(f.get("total_used_g", 0.0)) for f in fils)
            plate_s = float(sp_item.get("total_predication") or sp_item.get("main_predication") or 0.0)
            w_msg = str(sp_item.get("warning_message") or "").strip()
            sinfo = slice_info_by_plate.get(pid, {})

            if not plate_g and sinfo.get("weight_g"):
                plate_g = float(sinfo["weight_g"])
            if not plate_s and sinfo.get("prediction_s"):
                plate_s = float(sinfo["prediction_s"])

            plate_warnings: list[str] = []
            if w_msg:
                plate_warnings.extend(line.strip() for line in w_msg.splitlines() if line.strip())
            for xw in sinfo.get("xml_warnings", []):
                if xw not in plate_warnings:
                    plate_warnings.append(xw)
            if sinfo.get("outside"):
                plate_warnings.append("Object or support extends outside build plate boundary.")

            support_time_s = float(ft.get("Support", 0.0)) + float(ft.get("Support interface", 0.0))
            plate_entry = {
                "plate_id": pid,
                "filament_g": round(plate_g, 2),
                "print_time_s": round(plate_s, 1),
                "overhang_wall_s": round(float(ft.get("Overhang wall", 0.0)), 2),
                "bridge_s": round(float(ft.get("Bridge", 0.0)), 2),
                "brim_s": round(float(ft.get("Brim", 0.0)), 2),
                "support_time_s": round(support_time_s, 2),
                "outside": bool(sinfo.get("outside", False)),
                "support_used": bool(sinfo.get("support_used", False) or support_time_s > 0.1),
                "warning_messages": plate_warnings,
                "objects": sp_item.get("objects", []),
            }
            parsed["plates"].append(plate_entry)
            parsed["total_grams"] += plate_g
            parsed["total_time_s"] += plate_s
            for pw in plate_warnings:
                parsed["warnings"].append({"plate_id": pid, "message": pw})
    elif slice_info_by_plate:
        for pid, sinfo in sorted(slice_info_by_plate.items()):
            p_warns = list(sinfo.get("xml_warnings", []))
            if sinfo.get("outside"):
                p_warns.append("Object or support extends outside build plate boundary.")
            parsed["plates"].append(
                {
                    "plate_id": pid,
                    "filament_g": round(float(sinfo["weight_g"]), 2),
                    "print_time_s": round(float(sinfo["prediction_s"]), 1),
                    "overhang_wall_s": 0.0,
                    "bridge_s": 0.0,
                    "brim_s": 0.0,
                    "support_time_s": 0.0,
                    "outside": bool(sinfo["outside"]),
                    "support_used": bool(sinfo["support_used"]),
                    "warning_messages": p_warns,
                    "objects": [],
                }
            )
            parsed["total_grams"] += float(sinfo["weight_g"])
            parsed["total_time_s"] += float(sinfo["prediction_s"])
            for pw in p_warns:
                parsed["warnings"].append({"plate_id": pid, "message": pw})

    parsed["total_grams"] = round(parsed["total_grams"], 2)
    parsed["total_time_s"] = round(parsed["total_time_s"], 1)
    return parsed


def run_bambu_two_pass_audit(
    target: Path,
    input_kind: str,
    parts: list[PartMesh],
    project_settings: dict[str, Any],
    material_key: str,
    nozzle_mm: float,
    support_policy: str,
    probe_supports: bool,
    slicer_override: str | None = None,
) -> dict[str, Any]:
    """Execute Bambu Studio Pass 1 (as-is/supports off) and optional Pass 2 (Tree auto)."""
    slicer_bin = find_slicer_binary(slicer_override)
    if slicer_bin is None:
        return {
            "slicer_available": False,
            "slicer_binary": None,
            "pass1": None,
            "pass2": None,
            "support_delta": None,
        }

    mat_info = MATERIALS[material_key]
    machine_cfg, process_cfg, filament_cfg = build_resolved_bambu_presets(
        slicer_bin, material_key, nozzle_mm, project_settings
    )

    with tempfile.TemporaryDirectory(prefix="print-audit-bambu-") as td_raw:
        td = Path(td_raw)
        datadir = td / "datadir"
        out1 = td / "pass1"
        out2 = td / "pass2"
        datadir.mkdir()
        out1.mkdir()
        out2.mkdir()

        machine_json = td / "machine.json"
        proc1_json = td / "process_pass1.json"
        proc2_json = td / "process_pass2.json"
        fil_json = td / "filament.json"

        machine_json.write_text(json.dumps(machine_cfg, indent=2), encoding="utf-8")
        fil_json.write_text(json.dumps(filament_cfg, indent=2), encoding="utf-8")

        p1_cfg = dict(process_cfg)
        if input_kind != "3mf":
            p1_cfg["enable_support"] = "0"
        proc1_json.write_text(json.dumps(p1_cfg, indent=2), encoding="utf-8")

        # Prepare input file(s) for CLI
        slice_inputs: list[str] = []
        extra_cli_flags: list[str] = []
        if input_kind == "3mf":
            slice_inputs = [str(target)]
        elif input_kind in ("stl", "obj"):
            slice_inputs = [str(target)]
            extra_cli_flags = ["--arrange", "1", "--ensure-on-bed"]
        else:
            stls_dir = td / "plate_stls"
            stls_dir.mkdir()
            for idx, pm in enumerate(parts):
                sp_path = stls_dir / f"part_{idx}.stl"
                sp_path.write_bytes(pm.to_binary_stl_bytes())
                slice_inputs.append(str(sp_path))
            extra_cli_flags = ["--arrange", "1", "--ensure-on-bed"]

        cmd1 = [
            str(slicer_bin),
            "--datadir",
            str(datadir),
            "--outputdir",
            str(out1),
            "--debug",
            "2",
            *extra_cli_flags,
            "--load-settings",
            f"{machine_json};{proc1_json}",
        ]
        if input_kind != "3mf":
            cmd1.extend(["--load-filaments", str(fil_json)])
        cmd1.extend(["--slice", "0", "--export-3mf", "sliced.3mf", *slice_inputs])

        proc1 = subprocess.run(cmd1, cwd=td, capture_output=True, text=True, timeout=180, check=False)
        pass1 = parse_bambu_slice_outputs(
            proc1.returncode,
            proc1.stdout,
            proc1.stderr,
            out1 / "result.json",
            out1 / "sliced.3mf",
        )

        pass2 = None
        support_delta = None
        if probe_supports:
            p2_cfg = dict(process_cfg)
            p2_cfg["enable_support"] = "1"
            p2_cfg["support_type"] = "tree(auto)"
            p2_cfg["support_threshold_angle"] = str(mat_info["support_threshold_deg"])
            p2_cfg["support_top_z_distance"] = (
                "0" if support_policy == "ams-interface" else str(mat_info["support_top_z_mm"])
            )
            if support_policy == "minimal":
                p2_cfg["support_on_build_plate_only"] = "1"
            proc2_json.write_text(json.dumps(p2_cfg, indent=2), encoding="utf-8")

            cmd2 = [
                str(slicer_bin),
                "--datadir",
                str(datadir),
                "--outputdir",
                str(out2),
                "--debug",
                "2",
                *extra_cli_flags,
                "--load-settings",
                f"{machine_json};{proc2_json}",
            ]
            if input_kind != "3mf":
                cmd2.extend(["--load-filaments", str(fil_json)])
            cmd2.extend(["--slice", "0", "--export-3mf", "sliced.3mf", *slice_inputs])

            proc2 = subprocess.run(cmd2, cwd=td, capture_output=True, text=True, timeout=180, check=False)
            pass2 = parse_bambu_slice_outputs(
                proc2.returncode,
                proc2.stdout,
                proc2.stderr,
                out2 / "result.json",
                out2 / "sliced.3mf",
            )
            extra_g = round(max(0.0, pass2["total_grams"] - pass1["total_grams"]), 2)
            extra_s = round(max(0.0, pass2["total_time_s"] - pass1["total_time_s"]), 1)
            support_delta = {
                "threshold_angle_from_horiz_deg": mat_info["support_threshold_deg"],
                "top_z_distance_mm": 0.0 if support_policy == "ams-interface" else mat_info["support_top_z_mm"],
                "extra_grams": extra_g,
                "extra_time_s": extra_s,
                "collision_rc_101": bool(pass2["collision_rc_101"]),
                "pass2_return_code": pass2["return_code"],
                "pass2_error_string": pass2["error_string"],
                "pass2_warnings": pass2["warnings"],
            }

    return {
        "slicer_available": True,
        "slicer_binary": slicer_bin.name,
        "pass1": pass1,
        "pass2": pass2,
        "support_delta": support_delta,
    }


# ---------------------------------------------------------------------------
# Subsystem 2: Geometry & 0.2 mm Layer-by-Layer Forensics
# ---------------------------------------------------------------------------


def _triangle_normal_and_area(
    v0: tuple[float, float, float],
    v1: tuple[float, float, float],
    v2: tuple[float, float, float],
) -> tuple[tuple[float, float, float], float]:
    ux, uy, uz = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
    vx, vy, vz = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
    cx = uy * vz - uz * vy
    cy = uz * vx - ux * vz
    cz = ux * vy - uy * vx
    mag = math.sqrt(cx * cx + cy * cy + cz * cz)
    if mag < 1e-12:
        return ((0.0, 0.0, 1.0), 0.0)
    return ((cx / mag, cy / mag, cz / mag), 0.5 * mag)


def _connected_components_faces(
    num_verts: int, faces: list[tuple[int, int, int]]
) -> list[list[int]]:
    """Return list of vertex-connected face index groups without networkx."""
    if not faces:
        return []
    if HAS_GEO_DEPS and num_verts > 0:
        f_arr = np.asarray(faces, dtype=np.int64)
        rows = np.concatenate([f_arr[:, 0], f_arr[:, 1], f_arr[:, 2], f_arr[:, 0]])
        cols = np.concatenate([f_arr[:, 1], f_arr[:, 2], f_arr[:, 0], f_arr[:, 2]])
        data = np.ones(len(rows), dtype=np.int8)
        adj = sp.coo_matrix((data, (rows, cols)), shape=(num_verts, num_verts))
        _, labels = csgraph.connected_components(adj, directed=False)
        groups: dict[int, list[int]] = defaultdict(list)
        for f_idx, (i0, _, _) in enumerate(faces):
            groups[int(labels[i0])].append(f_idx)
        return list(groups.values())

    vert_to_faces: dict[int, list[int]] = defaultdict(list)
    for f_idx, (i0, i1, i2) in enumerate(faces):
        vert_to_faces[i0].append(f_idx)
        vert_to_faces[i1].append(f_idx)
        vert_to_faces[i2].append(f_idx)
    visited = [False] * len(faces)
    comps: list[list[int]] = []
    for start in range(len(faces)):
        if visited[start]:
            continue
        comp: list[int] = []
        q = deque([start])
        visited[start] = True
        while q:
            cur = q.popleft()
            comp.append(cur)
            for v_idx in faces[cur]:
                for nb in vert_to_faces[v_idx]:
                    if not visited[nb]:
                        visited[nb] = True
                        q.append(nb)
        comps.append(comp)
    return comps


def _slice_mesh_segments_along_axis(
    mesh: PartMesh, axis: int, heights: list[float]
) -> list[list[tuple[tuple[float, float], tuple[float, float]]]]:
    """Intersect mesh with planes `coord[axis] = h`, returning 2D segments per plane."""
    u_ax, v_ax = ((1, 2), (0, 2), (0, 1))[axis]
    if HAS_GEO_DEPS and mesh._tm is not None and heights:
        normal = [0.0, 0.0, 0.0]
        normal[axis] = 1.0
        lines_list, _, _ = trimesh.intersections.mesh_multiplane(
            mesh._tm, [0.0, 0.0, 0.0], normal, np.asarray(heights, dtype=np.float64)
        )
        # trimesh projects onto local plane frame; extract exact world (u_ax, v_ax) instead
        # using vectorized triangle-plane intersections for guaranteed coordinate alignment:
        verts = mesh._tm.vertices
        faces = mesh._tm.faces
        v0 = verts[faces[:, 0]]
        v1 = verts[faces[:, 1]]
        v2 = verts[faces[:, 2]]
        z0, z1, z2 = v0[:, axis], v1[:, axis], v2[:, axis]
        tmin = np.minimum(np.minimum(z0, z1), z2)
        tmax = np.maximum(np.maximum(z0, z1), z2)
        out: list[list[tuple[tuple[float, float], tuple[float, float]]]] = []
        for h in heights:
            mask = (tmin <= h + 1e-8) & (tmax >= h - 1e-8)
            if not np.any(mask):
                out.append([])
                continue
            p0, p1, p2 = v0[mask], v1[mask], v2[mask]
            d0 = p0[:, axis] - h
            d1 = p1[:, axis] - h
            d2 = p2[:, axis] - h
            d0 = np.where(np.abs(d0) < 1e-9, 1e-9, d0)
            d1 = np.where(np.abs(d1) < 1e-9, 1e-9, d1)
            d2 = np.where(np.abs(d2) < 1e-9, 1e-9, d2)
            segs_h: list[tuple[tuple[float, float], tuple[float, float]]] = []
            edges = ((p0, p1, d0, d1), (p1, p2, d1, d2), (p2, p0, d2, d0))
            pts_per_tri: list[list[tuple[float, float]]] = [[] for _ in range(len(p0))]
            for pa, pb, da, db in edges:
                cross = (da > 0) != (db > 0)
                idxs = np.nonzero(cross)[0]
                if len(idxs) == 0:
                    continue
                t = da[idxs] / (da[idxs] - db[idxs])
                iu = pa[idxs, u_ax] + t * (pb[idxs, u_ax] - pa[idxs, u_ax])
                iv = pa[idxs, v_ax] + t * (pb[idxs, v_ax] - pa[idxs, v_ax])
                for k, tri_i in enumerate(idxs):
                    pts_per_tri[int(tri_i)].append((float(iu[k]), float(iv[k])))
            for pts in pts_per_tri:
                if len(pts) == 2:
                    segs_h.append((pts[0], pts[1]))
            out.append(segs_h)
        return out

    verts_py = mesh.vertices
    out_py: list[list[tuple[tuple[float, float], tuple[float, float]]]] = [[] for _ in heights]
    if not heights or not mesh.faces:
        return out_py

    for i0, i1, i2 in mesh.faces:
        p0, p1, p2 = verts_py[i0], verts_py[i1], verts_py[i2]
        c0, c1, c2 = p0[axis], p1[axis], p2[axis]
        lo = min(c0, c1, c2)
        hi = max(c0, c1, c2)
        for h_idx, h in enumerate(heights):
            if h < lo - 1e-8 or h > hi + 1e-8:
                continue
            d0 = c0 - h if abs(c0 - h) >= 1e-9 else 1e-9
            d1 = c1 - h if abs(c1 - h) >= 1e-9 else 1e-9
            d2 = c2 - h if abs(c2 - h) >= 1e-9 else 1e-9
            pts: list[tuple[float, float]] = []
            for pa, pb, da, db in ((p0, p1, d0, d1), (p1, p2, d1, d2), (p2, p0, d2, d0)):
                if (da > 0.0) != (db > 0.0):
                    t = da / (da - db)
                    pts.append((pa[u_ax] + t * (pb[u_ax] - pa[u_ax]), pa[v_ax] + t * (pb[v_ax] - pa[v_ax])))
            if len(pts) == 2:
                out_py[h_idx].append((pts[0], pts[1]))
    return out_py


def _stitch_closed_loops(
    segments: list[tuple[tuple[float, float], tuple[float, float]]]
) -> list[list[tuple[float, float]]]:
    """Chain undirected 2D segments into closed rings (stdlib fallback & section helper)."""
    adj: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    coord_of: dict[tuple[int, int], tuple[float, float]] = {}
    edges_left: dict[tuple[tuple[int, int], tuple[int, int]], int] = defaultdict(int)

    for a, b in segments:
        ka = (round(a[0] * 5000), round(a[1] * 5000))
        kb = (round(b[0] * 5000), round(b[1] * 5000))
        if ka == kb:
            continue
        coord_of[ka] = a
        coord_of[kb] = b
        adj[ka].append(kb)
        adj[kb].append(ka)
        ekey = (ka, kb) if ka < kb else (kb, ka)
        edges_left[ekey] += 1

    loops: list[list[tuple[float, float]]] = []
    for start_k in list(adj.keys()):
        for second_k in adj[start_k]:
            ekey = (start_k, second_k) if start_k < second_k else (second_k, start_k)
            if edges_left[ekey] <= 0:
                continue
            edges_left[ekey] -= 1
            ring_keys = [start_k, second_k]
            cur = second_k
            while cur != start_k:
                nxt_found = None
                for cand in adj[cur]:
                    ce = (cur, cand) if cur < cand else (cand, cur)
                    if edges_left[ce] > 0:
                        edges_left[ce] -= 1
                        nxt_found = cand
                        break
                if nxt_found is None:
                    break
                ring_keys.append(nxt_found)
                cur = nxt_found
            if len(ring_keys) >= 4 and ring_keys[-1] == start_k:
                loops.append([coord_of[k] for k in ring_keys[:-1]])
    return loops


def _point_in_loop(pt: tuple[float, float], loop: list[tuple[float, float]]) -> bool:
    x, y = pt
    inside = False
    n = len(loop)
    j = n - 1
    for i in range(n):
        xi, yi = loop[i]
        xj, yj = loop[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _segments_to_shapely_geom(
    segments: list[tuple[tuple[float, float], tuple[float, float]]]
) -> Any:
    """Convert raw slice segments into an even-odd hole-aware Shapely geometry."""
    if not segments:
        return None
    snapped = [
        ((round(a[0], 4), round(a[1], 4)), (round(b[0], 4), round(b[1], 4)))
        for a, b in segments
        if (round(a[0], 4), round(a[1], 4)) != (round(b[0], 4), round(b[1], 4))
    ]
    if not snapped:
        return None
    mls = MultiLineString(snapped)
    polys = [p for p in polygonize(unary_union(mls)) if p.area > 1e-5]
    if not polys:
        return None
    geom = reduce(lambda a, b: a.symmetric_difference(b), polys)
    return geom if not geom.is_empty else None


def _rasterize_loops_even_odd(
    loops: list[list[tuple[float, float]]], cell: float
) -> set[tuple[int, int]]:
    """Scanline even-odd 2D grid rasterizer for stdlib fallback."""
    if not loops:
        return set()
    all_ys = [p[1] for lp in loops for p in lp]
    gy_min = math.floor(min(all_ys) / cell)
    gy_max = math.ceil(max(all_ys) / cell)
    filled: set[tuple[int, int]] = set()
    for gy in range(gy_min, gy_max + 1):
        y = (gy + 0.5) * cell
        xs: list[float] = []
        for lp in loops:
            n = len(lp)
            for i in range(n):
                x1, y1 = lp[i]
                x2, y2 = lp[(i + 1) % n]
                if (y1 <= y < y2) or (y2 <= y < y1):
                    xs.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
        xs.sort()
        for k in range(0, len(xs) - 1, 2):
            gx0 = math.floor(xs[k] / cell + 0.5)
            gx1 = math.ceil(xs[k + 1] / cell - 0.5)
            for gx in range(gx0, gx1 + 1):
                filled.add((gx, gy))
    return filled


def _grid_dilate(cells: set[tuple[int, int]], r: int) -> set[tuple[int, int]]:
    if not cells or r <= 0:
        return set(cells)
    offsets = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1) if dx * dx + dy * dy <= r * r + 1]
    out: set[tuple[int, int]] = set()
    for cx, cy in cells:
        for dx, dy in offsets:
            out.add((cx + dx, cy + dy))
    return out


def _grid_erode(cells: set[tuple[int, int]], r: int) -> set[tuple[int, int]]:
    if not cells or r <= 0:
        return set(cells)
    offsets = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1) if dx * dx + dy * dy <= r * r + 1]
    return {c for c in cells if all((c[0] + dx, c[1] + dy) in cells for dx, dy in offsets)}


def _grid_components(cells: set[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    rem = set(cells)
    comps: list[list[tuple[int, int]]] = []
    while rem:
        start = rem.pop()
        comp = [start]
        q = deque([start])
        while q:
            x, y = q.popleft()
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    nb = (x + dx, y + dy)
                    if nb in rem:
                        rem.remove(nb)
                        comp.append(nb)
                        q.append(nb)
        comps.append(comp)
    return comps


def _cluster_z_events(events: list[dict[str, Any]], xy_tol: float = 4.0, z_gap: float = 0.65) -> list[dict[str, Any]]:
    """Merge consecutive Z-slice detections of the same physical feature into one crisp finding."""
    clusters: list[dict[str, Any]] = []
    for ev in sorted(events, key=lambda e: e["z_mm"]):
        matched = None
        for cl in clusters:
            if (
                ev["z_mm"] - cl["z_end_mm"] <= z_gap
                and math.hypot(ev["x_mm"] - cl["x_mm"], ev["y_mm"] - cl["y_mm"]) <= xy_tol
            ):
                matched = cl
                break
        if matched is None:
            clusters.append(
                {
                    "x_mm": round(ev["x_mm"], 2),
                    "y_mm": round(ev["y_mm"], 2),
                    "z_mm": round(ev["z_mm"], 2),
                    "z_end_mm": round(ev["z_mm"], 2),
                    "peak_area_mm2": round(ev["area_mm2"], 2),
                    "max_protrusion_mm": round(ev.get("protrusion_mm", 0.0), 2),
                    "layer_count": 1,
                }
            )
        else:
            matched["z_end_mm"] = round(ev["z_mm"], 2)
            matched["peak_area_mm2"] = round(max(matched["peak_area_mm2"], ev["area_mm2"]), 2)
            matched["max_protrusion_mm"] = round(
                max(matched["max_protrusion_mm"], ev.get("protrusion_mm", 0.0)), 2
            )
            matched["layer_count"] += 1
    return clusters


def analyze_part_geometry(part: PartMesh, nozzle_mm: float) -> dict[str, Any]:
    """Compute topology, bed stability, overhangs, Z-slice islands, cantilevers, slots, and thin walls."""
    bmin, bmax = part.bounds()
    extents = (
        round(bmax[0] - bmin[0], 3),
        round(bmax[1] - bmin[1], 3),
        round(bmax[2] - bmin[2], 3),
    )
    z_min, z_max = bmin[2], bmax[2]
    height_mm = max(0.0, z_max - z_min)

    # Topology & signed volume + surface area + overhang triangles
    edge_counts: dict[tuple[int, int], int] = defaultdict(int)
    directed_edges: set[tuple[int, int]] = set()
    signed_vol6 = 0.0
    surface_area = 0.0
    bottom_face_area = 0.0
    overhang_by_thresh = {str(t): 0.0 for t in OVERHANG_THRESHOLDS_FROM_HORIZ_DEG}
    z_bands: dict[str, float] = defaultdict(float)

    verts = part.vertices
    for i0, i1, i2 in part.faces:
        v0, v1, v2 = verts[i0], verts[i1], verts[i2]
        for a, b in ((i0, i1), (i1, i2), (i2, i0)):
            ukey = (a, b) if a < b else (b, a)
            edge_counts[ukey] += 1
            directed_edges.add((a, b))

        signed_vol6 += (
            v0[0] * (v1[1] * v2[2] - v1[2] * v2[1])
            - v0[1] * (v1[0] * v2[2] - v1[2] * v2[0])
            + v0[2] * (v1[0] * v2[1] - v1[1] * v2[0])
        )
        normal, area = _triangle_normal_and_area(v0, v1, v2)
        surface_area += area
        fz = (v0[2] + v1[2] + v2[2]) / 3.0
        nz = normal[2]
        if nz < -0.95 and fz <= z_min + 0.12:
            bottom_face_area += area
        elif nz < -1e-3 and fz > z_min + 0.25:
            # Angle measured from the horizontal XY build plate: 0 deg = flat ceiling, 90 deg = vertical wall
            tilt_from_horiz_deg = math.degrees(math.acos(min(1.0, max(0.0, -nz))))
            for t in OVERHANG_THRESHOLDS_FROM_HORIZ_DEG:
                if tilt_from_horiz_deg <= float(t) + 1e-6:
                    overhang_by_thresh[str(t)] += area
            if tilt_from_horiz_deg <= 30.0 + 1e-6:
                band_lo = int((fz - z_min) // 2.0) * 2
                z_bands[f"{band_lo}-{band_lo + 2}mm"] += area

    boundary_edges = sum(1 for c in edge_counts.values() if c == 1)
    non_manifold_edges = sum(1 for c in edge_counts.values() if c > 2)
    winding_consistent = all((b, a) in directed_edges for (a, b) in directed_edges)
    is_watertight = (
        bool(part._tm.is_watertight)
        if part._tm is not None
        else (len(part.faces) >= 4 and boundary_edges == 0 and non_manifold_edges == 0 and winding_consistent)
    )

    comp_face_groups = _connected_components_faces(len(verts), part.faces)
    component_count = len(comp_face_groups)

    # Check disconnected components levitating above bed
    floating_raw: list[dict[str, Any]] = []
    for fgroup in comp_face_groups:
        c_verts = [verts[vi] for fi in fgroup for vi in part.faces[fi]]
        cz_min = min(v[2] for v in c_verts)
        if cz_min > z_min + 0.35:
            cx = sum(v[0] for v in c_verts) / len(c_verts)
            cy = sum(v[1] for v in c_verts) / len(c_verts)
            dx = max(v[0] for v in c_verts) - min(v[0] for v in c_verts)
            dy = max(v[1] for v in c_verts) - min(v[1] for v in c_verts)
            floating_raw.append(
                {
                    "x_mm": cx,
                    "y_mm": cy,
                    "z_mm": cz_min,
                    "area_mm2": max(0.25, dx * dy * 0.6),
                }
            )

    # 0.2 mm Z-slice diffing
    num_layers = max(1, min(1500, int(math.floor(height_mm / LAYER_HEIGHT_MM))))
    zs = [round(z_min + 0.10 + k * LAYER_HEIGHT_MM, 4) for k in range(num_layers) if z_min + 0.10 + k * LAYER_HEIGHT_MM < z_max - 1e-4]
    segs_per_z = _slice_mesh_segments_along_axis(part, 2, zs)

    cantilever_raw: list[dict[str, Any]] = []
    slot_raw: list[dict[str, Any]] = []
    thin_raw: list[dict[str, Any]] = []
    first_slice_area = 0.0

    if HAS_GEO_DEPS:
        geoms_by_z: list[Any] = [_segments_to_shapely_geom(segs) for segs in segs_per_z]
        if geoms_by_z and geoms_by_z[0] is not None:
            first_slice_area = float(geoms_by_z[0].area)

        for idx, (z, cur) in enumerate(zip(zs, geoms_by_z)):
            if cur is None or cur.is_empty:
                continue

            # Thin wall check (sample every 5th layer to keep runtime snappy on tall parts)
            if idx % 5 == 0:
                eroded = cur.buffer(-nozzle_mm * 0.98)
                reopened = eroded.buffer(nozzle_mm * 1.08) if not eroded.is_empty else Polygon()
                thin_diff = cur.difference(reopened)
                if not thin_diff.is_empty and thin_diff.area >= max(1.2, nozzle_mm * 3.0):
                    t_polys = list(thin_diff.geoms) if hasattr(thin_diff, "geoms") else [thin_diff]
                    for tp in t_polys:
                        if tp.area >= max(1.2, nozzle_mm * 3.0):
                            c = tp.centroid
                            thin_raw.append({"x_mm": c.x, "y_mm": c.y, "z_mm": z, "area_mm2": tp.area})

            if idx == 0:
                continue
            prev = geoms_by_z[idx - 1]
            cur_polys = list(cur.geoms) if hasattr(cur, "geoms") else [cur]

            if prev is None or prev.is_empty:
                for g in cur_polys:
                    if g.area >= 0.08:
                        c = g.centroid
                        floating_raw.append({"x_mm": c.x, "y_mm": c.y, "z_mm": z, "area_mm2": g.area})
                continue

            prev_island_buf = prev.buffer(nozzle_mm * 1.05)
            for g in cur_polys:
                if g.area >= 0.08 and not g.intersects(prev_island_buf):
                    c = g.centroid
                    floating_raw.append({"x_mm": c.x, "y_mm": c.y, "z_mm": z, "area_mm2": g.area})

            # Cantilever / steep unsupported jump (> 0.60 mm single-layer step)
            unsup = cur.difference(prev.buffer(0.60))
            if not unsup.is_empty:
                u_polys = list(unsup.geoms) if hasattr(unsup, "geoms") else [unsup]
                for up in u_polys:
                    if up.area >= max(0.8, nozzle_mm * 2.0) and up.intersects(prev.buffer(15.0)):
                        # Ignore pure floating islands already caught above
                        parent_touches = up.intersects(prev.buffer(3.5)) or cur.intersects(prev_island_buf)
                        if parent_touches:
                            c = up.centroid
                            protrusion = float(up.hausdorff_distance(prev.intersection(up.buffer(8.0)))) if not prev.intersection(up.buffer(8.0)).is_empty else 1.2
                            cantilever_raw.append(
                                {
                                    "x_mm": c.x,
                                    "y_mm": c.y,
                                    "z_mm": z,
                                    "area_mm2": up.area,
                                    "protrusion_mm": protrusion,
                                }
                            )
                            # Narrow horizontal slot check (< 2.0 mm gap to solid floor below)
                            lookback_max = min(idx, int(2.0 / LAYER_HEIGHT_MM))
                            for lb in range(2, lookback_max + 1):
                                lower_g = geoms_by_z[idx - lb]
                                if lower_g is not None and not lower_g.is_empty:
                                    overlap = up.intersection(lower_g)
                                    if not overlap.is_empty and overlap.area >= 1.5:
                                        sc = overlap.centroid
                                        slot_raw.append(
                                            {
                                                "x_mm": sc.x,
                                                "y_mm": sc.y,
                                                "z_mm": z,
                                                "area_mm2": overlap.area,
                                                "protrusion_mm": lb * LAYER_HEIGHT_MM,
                                            }
                                        )
                                        break
    else:
        cell = 0.35
        cell_area = cell * cell
        grids_by_z = [_rasterize_loops_even_odd(_stitch_closed_loops(segs), cell) for segs in segs_per_z]
        if segs_per_z:
            sec0 = _section_properties_from_segments(segs_per_z[0])
            first_slice_area = sec0["area_mm2"] if sec0 else (len(grids_by_z[0]) * cell_area if grids_by_z[0] else 0.0)
        r_island = max(1, round(nozzle_mm * 1.05 / cell))
        r_cant = max(2, round(0.60 / cell))
        r_nozzle = max(1, round(nozzle_mm / cell))

        for idx, (z, cur_cells) in enumerate(zip(zs, grids_by_z)):
            if not cur_cells:
                continue
            if idx % 5 == 0:
                er = _grid_erode(cur_cells, r_nozzle)
                reop = _grid_dilate(er, r_nozzle + 1) if er else set()
                thin_cells = cur_cells - reop
                for comp in _grid_components(thin_cells):
                    area = len(comp) * cell_area
                    if area >= max(1.2, nozzle_mm * 3.0):
                        cx = (sum(p[0] for p in comp) / len(comp) + 0.5) * cell
                        cy = (sum(p[1] for p in comp) / len(comp) + 0.5) * cell
                        thin_raw.append({"x_mm": cx, "y_mm": cy, "z_mm": z, "area_mm2": area})

            if idx == 0:
                continue
            prev_cells = grids_by_z[idx - 1]
            dil_island = _grid_dilate(prev_cells, r_island)
            for comp in _grid_components(cur_cells):
                area = len(comp) * cell_area
                if area >= 0.12 and all(p not in dil_island for p in comp):
                    cx = (sum(p[0] for p in comp) / len(comp) + 0.5) * cell
                    cy = (sum(p[1] for p in comp) / len(comp) + 0.5) * cell
                    floating_raw.append({"x_mm": cx, "y_mm": cy, "z_mm": z, "area_mm2": area})

            if prev_cells:
                dil_cant = _grid_dilate(prev_cells, r_cant)
                unsup_cells = cur_cells - dil_cant
                for comp in _grid_components(unsup_cells):
                    area = len(comp) * cell_area
                    if area >= max(0.8, nozzle_mm * 2.0) and any(p in dil_island for p in cur_cells):
                        cx = (sum(p[0] for p in comp) / len(comp) + 0.5) * cell
                        cy = (sum(p[1] for p in comp) / len(comp) + 0.5) * cell
                        cantilever_raw.append(
                            {"x_mm": cx, "y_mm": cy, "z_mm": z, "area_mm2": area, "protrusion_mm": 1.2}
                        )
                        lookback_max = min(idx, int(2.0 / LAYER_HEIGHT_MM))
                        comp_set = set(comp)
                        for lb in range(2, lookback_max + 1):
                            ov = comp_set & grids_by_z[idx - lb]
                            if len(ov) * cell_area >= 1.5:
                                slot_raw.append(
                                    {
                                        "x_mm": cx,
                                        "y_mm": cy,
                                        "z_mm": z,
                                        "area_mm2": len(ov) * cell_area,
                                        "protrusion_mm": lb * LAYER_HEIGHT_MM,
                                    }
                                )
                                break

    bed_area = max(bottom_face_area, first_slice_area)
    stability_ratio = round(height_mm / math.sqrt(max(bed_area, 0.01)), 2)

    return {
        "topology": {
            "triangle_count": len(part.faces),
            "vertex_count": len(part.vertices),
            "bbox_min_mm": [round(x, 3) for x in bmin],
            "bbox_max_mm": [round(x, 3) for x in bmax],
            "extents_mm": list(extents),
            "volume_mm3": round(abs(signed_vol6) / 6.0, 2),
            "surface_area_mm2": round(surface_area, 2),
            "is_watertight": is_watertight,
            "boundary_edges": boundary_edges,
            "non_manifold_edges": non_manifold_edges,
            "component_count": component_count,
        },
        "stability": {
            "z_min_offset_mm": round(z_min, 3),
            "bed_contact_area_mm2": round(bed_area, 2),
            "height_mm": round(height_mm, 2),
            "stability_ratio": stability_ratio,
            "brim_recommended": stability_ratio > 3.0 or bed_area < 25.0,
        },
        "overhangs": {
            "area_by_bambu_threshold_deg_mm2": {k: round(v, 2) for k, v in overhang_by_thresh.items()},
            "z_bands_30deg_mm2": {k: round(v, 2) for k, v in sorted(z_bands.items())},
        },
        "forensics": {
            "floating_islands": _cluster_z_events(floating_raw, xy_tol=5.0, z_gap=0.8),
            "cantilever_jumps": _cluster_z_events(cantilever_raw, xy_tol=6.0, z_gap=0.8),
            "narrow_slots": _cluster_z_events(slot_raw, xy_tol=6.0, z_gap=0.8),
            "thin_walls": _cluster_z_events(thin_raw, xy_tol=6.0, z_gap=2.5),
        },
    }


def compute_multi_part_clearances(parts: list[PartMesh]) -> list[dict[str, Any]]:
    """Compute minimum clearance between distinct shells/parts on the same plate."""
    # Expand multi-component parts into individual shells so print-in-place STL clearances are caught
    shells: list[tuple[str, int, list[tuple[float, float, float]]]] = []
    for pm in parts:
        groups = _connected_components_faces(len(pm.vertices), pm.faces)
        if len(groups) <= 1:
            shells.append((pm.name, pm.plate_id, pm.vertices))
        else:
            for c_idx, fg in enumerate(groups):
                v_ids = sorted({vi for fi in fg for vi in pm.faces[fi]})
                shells.append((f"{pm.name}#shell{c_idx + 1}", pm.plate_id, [pm.vertices[i] for i in v_ids]))

    results: list[dict[str, Any]] = []
    for i in range(len(shells)):
        name_a, plate_a, verts_a = shells[i]
        if not verts_a:
            continue
        ax0, ax1 = min(v[0] for v in verts_a), max(v[0] for v in verts_a)
        ay0, ay1 = min(v[1] for v in verts_a), max(v[1] for v in verts_a)
        az0, az1 = min(v[2] for v in verts_a), max(v[2] for v in verts_a)
        for j in range(i + 1, len(shells)):
            name_b, plate_b, verts_b = shells[j]
            if plate_a != plate_b or not verts_b:
                continue
            bx0, bx1 = min(v[0] for v in verts_b), max(v[0] for v in verts_b)
            by0, by1 = min(v[1] for v in verts_b), max(v[1] for v in verts_b)
            bz0, bz1 = min(v[2] for v in verts_b), max(v[2] for v in verts_b)
            gap_x = max(0.0, max(ax0 - bx1, bx0 - ax1))
            gap_y = max(0.0, max(ay0 - by1, by0 - ay1))
            gap_z = max(0.0, max(az0 - bz1, bz0 - az1))
            if math.sqrt(gap_x * gap_x + gap_y * gap_y + gap_z * gap_z) > 5.0:
                continue

            if HAS_GEO_DEPS:
                arr_a = np.asarray(verts_a, dtype=np.float64)
                arr_b = np.asarray(verts_b, dtype=np.float64)
                tree = cKDTree(arr_a)
                dists, idxs = tree.query(arr_b, k=1)
                min_pos = int(np.argmin(dists))
                min_dist = float(dists[min_pos])
                pa = arr_a[int(idxs[min_pos])]
                pb = arr_b[min_pos]
                mid = [round(0.5 * float(pa[k] + pb[k]), 2) for k in range(3)]
            else:
                step_a = max(1, len(verts_a) // 400)
                step_b = max(1, len(verts_b) // 400)
                min_dist = 1e9
                mid = [0.0, 0.0, 0.0]
                for va in verts_a[::step_a]:
                    for vb in verts_b[::step_b]:
                        d = math.sqrt((va[0] - vb[0]) ** 2 + (va[1] - vb[1]) ** 2 + (va[2] - vb[2]) ** 2)
                        if d < min_dist:
                            min_dist = d
                            mid = [round(0.5 * (va[k] + vb[k]), 2) for k in range(3)]

            results.append(
                {
                    "part_a": name_a,
                    "part_b": name_b,
                    "plate_id": plate_a,
                    "min_clearance_mm": round(min_dist, 3),
                    "location_mm": mid,
                }
            )
    return results


# ---------------------------------------------------------------------------
# Subsystem 3: FDM Anisotropic Statics & Expected `%` Delta Engine
# ---------------------------------------------------------------------------


def _section_properties_from_segments(
    segments: list[tuple[tuple[float, float], tuple[float, float]]]
) -> dict[str, float] | None:
    """Compute exact 2D cross-section Area A, centroid, I_u, I_v, S_min, and J via Green's theorem."""
    loops = _stitch_closed_loops(segments)
    if not loops:
        return None

    # Determine loop sign (+1 outer boundary, -1 hole) via containment parity
    loop_props = []
    for lp in loops:
        a2 = 0.0
        cx6 = 0.0
        cy6 = 0.0
        iu12 = 0.0
        iv12 = 0.0
        n = len(lp)
        for i in range(n):
            u0, v0 = lp[i]
            u1, v1 = lp[(i + 1) % n]
            cross = u0 * v1 - u1 * v0
            a2 += cross
            cx6 += (u0 + u1) * cross
            cy6 += (v0 + v1) * cross
            iu12 += cross * (v0 * v0 + v0 * v1 + v1 * v1)
            iv12 += cross * (u0 * u0 + u0 * u1 + u1 * u1)
        area = 0.5 * abs(a2)
        if area < 1e-4:
            continue
        orient = 1.0 if a2 > 0 else -1.0
        cu = (cx6 / (3.0 * a2))
        cv = (cy6 / (3.0 * a2))
        iu_orig = orient * iu12 / 12.0
        iv_orig = orient * iv12 / 12.0
        loop_props.append((lp, area, cu, cv, iu_orig, iv_orig))

    if not loop_props:
        return None

    total_a = 0.0
    sum_au = 0.0
    sum_av = 0.0
    sum_iu_orig = 0.0
    sum_iv_orig = 0.0

    for i, (lp_i, area_i, cu_i, cv_i, iu_i, iv_i) in enumerate(loop_props):
        test_pt = lp_i[0]
        depth = 0
        for j, (lp_j, area_j, *_rest) in enumerate(loop_props):
            if i != j and area_j > area_i and _point_in_loop(test_pt, lp_j):
                depth += 1
        sign = 1.0 if (depth % 2 == 0) else -1.0
        total_a += sign * area_i
        sum_au += sign * area_i * cu_i
        sum_av += sign * area_i * cv_i
        sum_iu_orig += sign * iu_i
        sum_iv_orig += sign * iv_i

    if total_a <= 1e-3:
        return None

    ubar = sum_au / total_a
    vbar = sum_av / total_a
    iu = max(1e-4, sum_iu_orig - total_a * vbar * vbar)
    iv = max(1e-4, sum_iv_orig - total_a * ubar * ubar)

    all_pts = [p for lp, *_ in loop_props for p in lp]
    cu_max = max(1e-2, max(abs(p[0] - ubar) for p in all_pts))
    cv_max = max(1e-2, max(abs(p[1] - vbar) for p in all_pts))
    su = iu / cv_max
    sv = iv / cu_max
    span_u = max(p[0] for p in all_pts) - min(p[0] for p in all_pts)
    span_v = max(p[1] for p in all_pts) - min(p[1] for p in all_pts)

    return {
        "area_mm2": total_a,
        "centroid_u": ubar,
        "centroid_v": vbar,
        "i_u_mm4": iu,
        "i_v_mm4": iv,
        "i_min_mm4": min(iu, iv),
        "s_min_mm3": min(su, sv),
        "j_polar_mm4": iu + iv,
        "span_u_mm": max(0.5, span_u),
        "span_v_mm": max(0.5, span_v),
    }


def compute_hollow_composite_ei(
    b_mm: float,
    h_mm: float,
    wall_loops: int,
    nozzle_mm: float,
    infill_frac: float,
    e_solid_mpa: float,
) -> tuple[float, float]:
    """Return (effective EI in N*mm^2, effective solid-equivalent area in mm^2) for rectangular proxy."""
    t_wall = wall_loops * nozzle_mm * 1.05
    b_in = max(0.0, b_mm - 2.0 * t_wall)
    h_in = max(0.0, h_mm - 2.0 * t_wall)
    i_outer = b_mm * (h_mm**3) / 12.0
    i_inner = b_in * (h_in**3) / 12.0
    # Gibson-Ashby cellular core stiffness scaling
    infill_stiff_factor = 0.35 * infill_frac + 0.65 * (infill_frac**2)
    ei_eff = e_solid_mpa * ((i_outer - i_inner) + infill_stiff_factor * i_inner)
    a_outer = b_mm * h_mm
    a_inner = b_in * h_in
    a_eff = (a_outer - a_inner) + infill_frac * a_inner
    return ei_eff, a_eff


def analyze_part_statics(
    part: PartMesh,
    material_key: str,
    nozzle_mm: float,
    object_type: str,
    wall_loops: int = 2,
    infill_pct: float = 15.0,
) -> dict[str, Any]:
    """Slice along principal axes X, Y, Z, pinpoint structural necks, and model anisotropic stiffness."""
    bmin, bmax = part.bounds()
    mat = MATERIALS[material_key]
    principal_axes: dict[str, Any] = {}
    bottlenecks: list[dict[str, Any]] = []

    for ax_idx, ax_name in enumerate(("X", "Y", "Z")):
        lo, hi = bmin[ax_idx], bmax[ax_idx]
        span = hi - lo
        if span < 1.0:
            continue
        n_samples = 28
        positions = [lo + span * (k + 0.5) / n_samples for k in range(n_samples)]
        segs_list = _slice_mesh_segments_along_axis(part, ax_idx, positions)
        props_list: list[tuple[float, dict[str, float]]] = []
        for pos, segs in zip(positions, segs_list):
            sp_res = _section_properties_from_segments(segs)
            if sp_res is not None:
                props_list.append((pos, sp_res))

        if not props_list:
            continue

        areas = sorted(p["area_mm2"] for _, p in props_list)
        imins = sorted(p["i_min_mm4"] for _, p in props_list)
        med_area = areas[len(areas) // 2]
        med_imin = imins[len(imins) // 2]

        # Inspect interior slices (10%..90% of span) for structural bottlenecks
        interior = [
            (pos, p)
            for pos, p in props_list
            if lo + 0.10 * span <= pos <= hi - 0.10 * span
        ] or props_list
        min_pos, min_sec = min(interior, key=lambda item: item[1]["i_min_mm4"])

        principal_axes[ax_name] = {
            "span_mm": round(span, 2),
            "median_area_mm2": round(med_area, 2),
            "min_area_mm2": round(min_sec["area_mm2"], 2),
            "median_i_min_mm4": round(med_imin, 2),
            "min_i_min_mm4": round(min_sec["i_min_mm4"], 2),
            "min_s_min_mm3": round(min_sec["s_min_mm3"], 2),
            "min_j_polar_mm4": round(min_sec["j_polar_mm4"], 2),
            "critical_pos_mm": round(min_pos, 2),
        }

        area_ratio = min_sec["area_mm2"] / max(med_area, 1e-3)
        imin_ratio = min_sec["i_min_mm4"] / max(med_imin, 1e-3)
        if (area_ratio < 0.48 or imin_ratio < 0.22) and med_area > 6.0:
            coord = [0.0, 0.0, 0.0]
            u_ax, v_ax = ((1, 2), (0, 2), (0, 1))[ax_idx]
            coord[ax_idx] = round(min_pos, 2)
            coord[u_ax] = round(min_sec["centroid_u"], 2)
            coord[v_ax] = round(min_sec["centroid_v"], 2)
            bottlenecks.append(
                {
                    "axis": ax_name,
                    "location_mm": coord,
                    "neck_area_mm2": round(min_sec["area_mm2"], 2),
                    "median_area_mm2": round(med_area, 2),
                    "area_drop_pct": round((1.0 - area_ratio) * 100.0, 1),
                    "neck_i_min_mm4": round(min_sec["i_min_mm4"], 2),
                    "s_min_mm3": round(min_sec["s_min_mm3"], 2),
                    "span_u_mm": round(min_sec["span_u_mm"], 2),
                    "span_v_mm": round(min_sec["span_v_mm"], 2),
                    "z_layer_peel_aligned": ax_name == "Z",
                }
            )

    # Pick overall governing critical section for shell/infill composite calculations
    if bottlenecks:
        gov = min(bottlenecks, key=lambda b: b["neck_i_min_mm4"])
        crit_b = max(gov["span_u_mm"], gov["span_v_mm"])
        crit_h = min(gov["span_u_mm"], gov["span_v_mm"])
        z_aligned = gov["z_layer_peel_aligned"]
    else:
        ext = [max(1.5, bmax[k] - bmin[k]) for k in range(3)]
        s_ext = sorted(ext)
        crit_h, crit_b = s_ext[0], s_ext[1]
        z_aligned = ext[2] >= max(ext[0], ext[1])

    e_active = mat["e_z_mpa"] if z_aligned else mat["e_xy_mpa"]
    ei_base, a_eff_base = compute_hollow_composite_ei(
        crit_b, crit_h, wall_loops, nozzle_mm, infill_pct / 100.0, e_active
    )

    notes: list[str] = []
    if object_type == "cosmetic":
        notes.append(
            f"{mat['display_name']} Z-bond strength is {mat['sigma_z_mpa']} MPa ({round(mat['sigma_z_mpa'] / mat['sigma_xy_mpa'] * 100)}% of XY); protect thin appendages and keep outer visible skins off steep overhangs."
        )
    elif object_type == "bracket":
        notes.append(
            "Bracket bending stresses peak at root transitions; orient continuous XY wall loops around the L-bend and add R >= 3 mm root fillets."
        )
    elif object_type == "snap-fit":
        notes.append(
            f"Snap-fit arm allowable strain is governed by {mat['display_name']} yield strain ({mat['yield_strain_pct']}%); never orient cantilever flex arms vertically across Z layers."
        )
    elif object_type == "enclosure":
        notes.append(
            "Enclosure panel stiffness scales with wall thickness cubed (t^3); add 4x gussets on screw bosses and use stepped lip/groove clamshell seams."
        )
    elif object_type == "articulated":
        notes.append(
            "Print-in-place joints require >= 0.35-0.45 mm radial XY/Z clearance and high torsional polar moment J on axles."
        )

    return {
        "principal_axes": principal_axes,
        "bottlenecks": bottlenecks,
        "material_props": mat,
        "critical_section": {
            "width_mm": round(crit_b, 2),
            "depth_mm": round(crit_h, 2),
            "z_layer_peel_aligned": z_aligned,
            "baseline_wall_loops": wall_loops,
            "baseline_infill_pct": infill_pct,
            "effective_ei_nmm2": round(ei_base, 1),
            "effective_area_mm2": round(a_eff_base, 2),
        },
        "object_type_notes": notes,
    }


# ---------------------------------------------------------------------------
# Candidate Orientation Ranking & Multi-Part Split-Plane Synthesis
# ---------------------------------------------------------------------------


def evaluate_candidate_orientations(part: PartMesh, material_key: str, nozzle_mm: float) -> list[dict[str, Any]]:
    """Test canonical candidate orientations on single-part models and rank them."""
    candidates = [
        ("As-is (0 deg)", [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]),
        ("+90 deg X (Front down)", [[1.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]]),
        ("-90 deg X (Back down)", [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]]),
        ("+90 deg Y (Right down)", [[0.0, 0.0, 1.0], [0.0, 1.0, 0.0], [-1.0, 0.0, 0.0]]),
        ("-90 deg Y (Left down)", [[0.0, 0.0, -1.0], [0.0, 1.0, 0.0], [1.0, 0.0, 0.0]]),
        ("180 deg X (Upside down)", [[1.0, 0.0, 0.0], [0.0, -1.0, 0.0], [0.0, 0.0, -1.0]]),
    ]
    thresh_key = str(MATERIALS[material_key]["support_threshold_deg"])
    scored: list[dict[str, Any]] = []
    for label, rot in candidates:
        cand_mesh = part.rotated_on_bed(rot)
        geo = analyze_part_geometry(cand_mesh, nozzle_mm)
        ov_area = geo["overhangs"]["area_by_bambu_threshold_deg_mm2"].get(thresh_key, 0.0)
        islands = len(geo["forensics"]["floating_islands"])
        stab = geo["stability"]["stability_ratio"]
        bed_a = geo["stability"]["bed_contact_area_mm2"]
        height = geo["stability"]["height_mm"]
        # Lower composite penalty = cleaner support-free stable print
        penalty = islands * 250.0 + ov_area * 1.2 + max(0.0, stab - 2.0) * 35.0 + height * 0.4 - bed_a * 0.05
        scored.append(
            {
                "orientation": label,
                "rotation_matrix_3x3": rot,
                "overhang_area_mm2": round(ov_area, 2),
                "floating_islands": islands,
                "bed_contact_area_mm2": round(bed_a, 2),
                "height_mm": round(height, 2),
                "stability_ratio": stab,
                "score_penalty": round(penalty, 2),
            }
        )
    scored.sort(key=lambda item: item["score_penalty"])
    for rank, item in enumerate(scored, start=1):
        item["rank"] = rank
    return scored


def propose_split_planes(parts: list[PartMesh], part_analyses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Synthesize concrete multi-part split planes and snap/pin joinery specifications."""
    if not parts:
        return []
    # Focus primary split proposal on the largest / highest-risk part
    best_idx = max(
        range(len(parts)),
        key=lambda i: (
            len(part_analyses[i]["forensics"]["floating_islands"]) * 500.0
            + part_analyses[i]["overhangs"]["area_by_bambu_threshold_deg_mm2"].get("30", 0.0)
            + part_analyses[i]["topology"]["volume_mm3"] * 0.001
        ),
    )
    pm = parts[best_idx]
    pa = part_analyses[best_idx]
    bmin, bmax = pm.bounds()
    z_span = bmax[2] - bmin[2]
    proposals: list[dict[str, Any]] = []

    if z_span >= 6.0:
        # Sample candidate horizontal beltline split heights (25%..75% of Z height)
        cand_zs = [bmin[2] + z_span * frac for frac in (0.30, 0.42, 0.50, 0.60, 0.72)]
        segs_list = _slice_mesh_segments_along_axis(pm, 2, cand_zs)
        best_z = bmin[2] + 0.5 * z_span
        best_area = 0.0
        for cz, segs in zip(cand_zs, segs_list):
            sp_res = _section_properties_from_segments(segs)
            if sp_res and sp_res["area_mm2"] > best_area:
                best_area = sp_res["area_mm2"]
                best_z = cz

        if best_area > 80.0:
            joinery_type = "Stepped Alignment Rim + 4x Cantilever Snap-Clips"
            joinery_spec = (
                "Add 1.8 mm tall x 1.2 mm wide stepped alignment lip (0.20 mm radial XY clearance) "
                "plus 2-4 internal cantilever snap-clips (1.6 mm thick x 6 mm long, 0.6 mm undercut) "
                "or 2x dia 4.0 mm hexagonal press/slip alignment pins (0.15 mm friction / 0.25 mm slip clearance)."
            )
        else:
            joinery_type = "Alignment Dowel Pins + Recessed Seam"
            joinery_spec = (
                "Add 2x dia 3.0 mm x 6.0 mm chamfered octagonal alignment pins printed horizontally in XY "
                "(0.15 mm interference press-fit) so upper and lower halves print flat on the cut face."
            )

        ov30 = pa["overhangs"]["area_by_bambu_threshold_deg_mm2"].get("30", 0.0)
        elim_pct = 82.0 if (ov30 > 5.0 or pa["forensics"]["floating_islands"]) else 55.0
        proposals.append(
            {
                "id": "split_horizontal_beltline",
                "part_name": pm.name,
                "axis": "Z",
                "position_mm": round(best_z, 2),
                "normal": [0.0, 0.0, 1.0],
                "label": f"Horizontal Beltline Split at Z = {best_z:.1f} mm ({pm.name})",
                "joinery_type": joinery_type,
                "joinery_spec": joinery_spec,
                "cut_area_mm2": round(max(best_area, 12.0), 1),
                "eliminated_overhang_pct": elim_pct,
            }
        )

    # Also propose vertical symmetry clamshell split along narrower horizontal span
    dx, dy = bmax[0] - bmin[0], bmax[1] - bmin[1]
    sym_axis_idx = 1 if dx >= dy else 0
    sym_axis_name = "Y" if sym_axis_idx == 1 else "X"
    mid_pos = 0.5 * (bmin[sym_axis_idx] + bmax[sym_axis_idx])
    sym_segs = _slice_mesh_segments_along_axis(pm, sym_axis_idx, [mid_pos])[0]
    sym_sec = _section_properties_from_segments(sym_segs)
    sym_area = sym_sec["area_mm2"] if sym_sec else max(15.0, max(dx, dy) * z_span * 0.25)
    sym_normal = [0.0, 1.0, 0.0] if sym_axis_idx == 1 else [1.0, 0.0, 0.0]
    proposals.append(
        {
            "id": f"split_clamshell_{sym_axis_name.lower()}",
            "part_name": pm.name,
            "axis": sym_axis_name,
            "position_mm": round(mid_pos, 2),
            "normal": sym_normal,
            "label": f"Longitudinal Clamshell Split at {sym_axis_name} = {mid_pos:.1f} mm ({pm.name})",
            "joinery_type": "Sliding Dovetail / Self-Centering Pin Seam",
            "joinery_spec": (
                "Split into left/right halves printed outer-skin-up or cut-face-down on the bed; "
                "join with 3x dia 3.2 mm printed octagonal pins (0.18 mm clearance) or a 15 deg dovetail key."
            ),
            "cut_area_mm2": round(sym_area, 1),
            "eliminated_overhang_pct": 90.0,
        }
    )
    return proposals


# ---------------------------------------------------------------------------
# Findings Synthesis & Quantified Recommendations (`%` Delta Table)
# ---------------------------------------------------------------------------


def synthesize_findings(
    part_reports: list[dict[str, Any]],
    slicer_report: dict[str, Any],
    clearances: list[dict[str, Any]],
    material_key: str,
    nozzle_mm: float,
    object_type: str,
) -> list[dict[str, Any]]:
    """Build ranked, location-anchored diagnostic findings across slicer, geometry, and statics."""
    findings: list[dict[str, Any]] = []
    mat = MATERIALS[material_key]
    thresh_deg = mat["support_threshold_deg"]

    def add_finding(
        severity: str,
        category: str,
        part_name: str,
        plate_id: int,
        title: str,
        detail: str,
        location_mm: list[float],
        metrics: dict[str, Any] | None = None,
    ) -> None:
        findings.append(
            {
                "id": f"F{len(findings) + 1}",
                "severity": severity,
                "category": category,
                "part_name": part_name,
                "plate_id": plate_id,
                "title": title,
                "detail": detail,
                "location_mm": [round(float(c), 2) for c in location_mm],
                "metrics": metrics or {},
            }
        )

    # 1. Slicer Pass 1 / Pass 2 warnings & rc=-101 collisions
    sd = slicer_report.get("support_delta") or {}
    if sd.get("collision_rc_101"):
        add_finding(
            "critical",
            "plate_collision",
            "Plate Layout",
            1,
            "Plate-spacing collision under Tree supports (Bambu rc=-101)",
            (
                "Enabling Tree (auto) supports caused support branches or brims to collide with adjacent "
                f"objects or plate boundaries ({sd.get('pass2_error_string') or 'rc=-101'}). "
                "Increase inter-object spacing to >= 15 mm or move crowded parts onto a second plate."
            ),
            [128.0, 128.0, 0.0],
            {"return_code": sd.get("pass2_return_code", -101)},
        )

    pass1 = slicer_report.get("pass1") or {}
    for w in pass1.get("warnings", []):
        add_finding(
            "critical" if "floating" in w["message"].lower() else "high",
            "slicer_warning",
            f"Plate {w['plate_id']}",
            int(w["plate_id"]),
            f"Bambu Studio warning on Plate {w['plate_id']}",
            w["message"],
            [128.0, 128.0, 5.0],
            {"plate_id": w["plate_id"]},
        )

    # 2. Per-part geometry & statics findings
    for pr in part_reports:
        pname = pr["name"]
        pid = pr["plate_id"]
        topo = pr["topology"]
        stab = pr["stability"]
        bmin, bmax = topo["bbox_min_mm"], topo["bbox_max_mm"]
        center_xy = [0.5 * (bmin[0] + bmax[0]), 0.5 * (bmin[1] + bmax[1])]

        if not topo["is_watertight"] or topo["non_manifold_edges"] > 0:
            add_finding(
                "high",
                "non_manifold",
                pname,
                pid,
                f"Non-manifold or open mesh in {pname}",
                (
                    f"Detected {topo['non_manifold_edges']} non-manifold edges and "
                    f"{topo['boundary_edges']} open boundary edges; repair before boolean cuts."
                ),
                [center_xy[0], center_xy[1], 0.5 * (bmin[2] + bmax[2])],
                {"non_manifold_edges": topo["non_manifold_edges"], "boundary_edges": topo["boundary_edges"]},
            )

        if stab["z_min_offset_mm"] > 0.15:
            add_finding(
                "critical",
                "levitating_part",
                pname,
                pid,
                f"{pname} sits {stab['z_min_offset_mm']:.2f} mm above Z=0 build plate",
                "First layer has zero bed contact unless dropped onto the build plate or supported.",
                [center_xy[0], center_xy[1], stab["z_min_offset_mm"]],
                {"z_min_offset_mm": stab["z_min_offset_mm"]},
            )

        for isl in pr["forensics"]["floating_islands"][:6]:
            add_finding(
                "critical",
                "floating_island",
                pname,
                pid,
                f"Mid-air floating island at Z = {isl['z_mm']:.2f} mm ({pname})",
                (
                    f"Unsupported {isl['peak_area_mm2']:.1f} mm^2 region initiates in mid-air at "
                    f"({isl['x_mm']:.1f}, {isl['y_mm']:.1f}, {isl['z_mm']:.2f} mm) with zero overlap "
                    "on the previous 0.2 mm layer."
                ),
                [isl["x_mm"], isl["y_mm"], isl["z_mm"]],
                isl,
            )

        for cant in sorted(
            pr["forensics"]["cantilever_jumps"], key=lambda c: c["peak_area_mm2"], reverse=True
        )[:5]:
            if cant["peak_area_mm2"] >= 2.5:
                add_finding(
                    "high" if cant["peak_area_mm2"] >= 15.0 else "medium",
                    "cantilever",
                    pname,
                    pid,
                    f"Steep cantilever / roof overhang jump at Z = {cant['z_mm']:.2f} mm ({pname})",
                    (
                        f"{cant['peak_area_mm2']:.1f} mm^2 unsupported step protrudes > 0.6 mm over "
                        f"{cant['layer_count']} layer(s); risk of filament sagging or curling in {mat['display_name']}."
                    ),
                    [cant["x_mm"], cant["y_mm"], cant["z_mm"]],
                    cant,
                )

        ov_area = pr["overhangs"]["area_by_bambu_threshold_deg_mm2"].get(str(thresh_deg), 0.0)
        if ov_area >= 12.0:
            add_finding(
                "high" if (material_key == "silk-pla" or ov_area >= 80.0) else "medium",
                "overhang",
                pname,
                pid,
                f"{ov_area:.1f} mm^2 overhang shallower than {thresh_deg} deg from horizontal ({pname})",
                (
                    f"Exceeds {mat['display_name']} support-free overhang threshold ({thresh_deg} deg from horizontal / "
                    f">{90 - thresh_deg} deg from vertical)."
                ),
                [center_xy[0], center_xy[1], bmin[2] + 0.45 * (bmax[2] - bmin[2])],
                {"overhang_area_mm2": ov_area, "threshold_deg": thresh_deg},
            )

        for sl in pr["forensics"]["narrow_slots"][:3]:
            add_finding(
                "medium",
                "narrow_slot",
                pname,
                pid,
                f"Narrow horizontal crevice ({sl['max_protrusion_mm']:.1f} mm tall) at Z = {sl['z_mm']:.2f} mm",
                (
                    "Horizontal slot < 2.0 mm tall risks trapping unremovable fused supports if global supports "
                    "are enabled; keep 'On build plate only' or chamfer ceiling at 45 deg."
                ),
                [sl["x_mm"], sl["y_mm"], sl["z_mm"]],
                sl,
            )

        for tw in pr["forensics"]["thin_walls"][:3]:
            add_finding(
                "medium",
                "thin_wall",
                pname,
                pid,
                f"Thin wall / feature (< {2.0 * nozzle_mm:.2f} mm) near Z = {tw['z_mm']:.2f} mm ({pname})",
                (
                    f"Feature thinner than 2x {nozzle_mm:.2f} mm nozzle ({tw['peak_area_mm2']:.1f} mm^2); "
                    "enable Arachne wall generator or thicken CAD geometry to >= 1.2 mm."
                ),
                [tw["x_mm"], tw["y_mm"], tw["z_mm"]],
                tw,
            )

        if stab["brim_recommended"]:
            add_finding(
                "high" if stab["stability_ratio"] > 5.0 else "medium",
                "stability",
                pname,
                pid,
                f"Tall / narrow bed-detachment risk (stability ratio {stab['stability_ratio']:.1f}) on {pname}",
                (
                    f"Height {stab['height_mm']:.1f} mm over {stab['bed_contact_area_mm2']:.1f} mm^2 bed footprint "
                    f"(h / sqrt(A) = {stab['stability_ratio']:.2f} > 3.0); add a 6-8 mm outer brim or lay flat."
                ),
                [center_xy[0], center_xy[1], bmin[2] + 0.5],
                stab,
            )

        for bn in pr["statics"]["bottlenecks"][:3]:
            add_finding(
                "high" if bn["z_layer_peel_aligned"] or object_type in ("bracket", "snap-fit") else "medium",
                "structural_neck",
                pname,
                pid,
                f"Structural bottleneck ({bn['area_drop_pct']:.0f}% area drop) along {bn['axis']} axis ({pname})",
                (
                    f"Cross-section narrows to {bn['neck_area_mm2']:.1f} mm^2 (I_min = {bn['neck_i_min_mm4']:.1f} mm^4) "
                    f"at ({bn['location_mm'][0]:.1f}, {bn['location_mm'][1]:.1f}, {bn['location_mm'][2]:.1f} mm)"
                    + ("; tensile stress acts directly across weak Z-layer bonds." if bn["z_layer_peel_aligned"] else ".")
                ),
                bn["location_mm"],
                bn,
            )

    # 3. Multi-part / print-in-place clearance findings
    for cl in clearances:
        min_c = cl["min_clearance_mm"]
        min_req = 0.35 if object_type == "articulated" else 0.20
        if min_c < min_req:
            add_finding(
                "high" if min_c < 0.15 else "medium",
                "clearance",
                f"{cl['part_a']} <-> {cl['part_b']}",
                cl["plate_id"],
                f"Tight clearance ({min_c:.2f} mm) between {cl['part_a']} and {cl['part_b']}",
                (
                    f"Measured minimum gap {min_c:.2f} mm is below recommended {min_req:.2f} mm "
                    + ("for print-in-place articulation (0.35-0.45 mm)." if object_type == "articulated" else "assembly clearance.")
                ),
                cl["location_mm"],
                cl,
            )

    sev_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    findings.sort(key=lambda f: sev_rank.get(f["severity"], 9))
    for i, f in enumerate(findings, start=1):
        f["id"] = f"F{i}"
    return findings


def generate_recommendations(
    part_reports: list[dict[str, Any]],
    slicer_report: dict[str, Any],
    findings: list[dict[str, Any]],
    orientations: list[dict[str, Any]],
    split_proposals: list[dict[str, Any]],
    material_key: str,
    nozzle_mm: float,
    object_type: str,
    support_policy: str,
) -> list[dict[str, Any]]:
    """Compute structured recommendations and quantified `%` deltas across all 5 categories."""
    mat = MATERIALS[material_key]
    recs: list[dict[str, Any]] = []

    # Baseline filament & print time estimates (from Bambu Pass 1 if available, else volumetric model)
    total_vol_mm3 = sum(pr["topology"]["volume_mm3"] for pr in part_reports)
    total_surf_mm2 = sum(pr["topology"]["surface_area_mm2"] for pr in part_reports)
    pass1 = slicer_report.get("pass1")
    sd = slicer_report.get("support_delta") or {}

    base_walls = int(pass1["wall_loops"]) if pass1 else 2
    base_infill_pct = float(pass1["sparse_infill_density_pct"]) if pass1 else 15.0
    base_has_supports = any(bool(pl.get("support_used")) for pl in (pass1 or {}).get("plates", []))

    raw_solid_g = (total_vol_mm3 / 1000.0) * mat["density_g_cm3"]
    # Outer + inner surfaces enclose the same thin wall, so use 0.5x surface factor
    shell_frac_base = min(0.88, (total_surf_mm2 * base_walls * nozzle_mm * 1.05 * 0.50) / max(total_vol_mm3, 1e-3))
    est_fill_base = shell_frac_base + (1.0 - shell_frac_base) * (base_infill_pct / 100.0)
    est_grams = max(0.2, raw_solid_g * est_fill_base)
    base_grams = max(0.2, float(pass1["total_grams"]) if (pass1 and pass1["total_grams"] > 0) else est_grams)
    solid_mass_g = max(base_grams, raw_solid_g)
    base_fill = min(0.98, base_grams / max(solid_mass_g, 1e-6))

    base_time_min = max(
        2.0,
        (float(pass1["total_time_s"]) / 60.0) if (pass1 and pass1["total_time_s"] > 0) else (base_grams * 2.6 + 5.0),
    )
    extra_sup_g = float(sd.get("extra_grams", 0.0))
    extra_sup_min = float(sd.get("extra_time_s", 0.0)) / 60.0

    # Governing critical section for composite mechanics deltas
    crit = part_reports[0]["statics"]["critical_section"] if part_reports else {
        "width_mm": 15.0,
        "depth_mm": 6.0,
        "z_layer_peel_aligned": True,
        "effective_ei_nmm2": 10000.0,
        "effective_area_mm2": 20.0,
    }
    cb, ch = float(crit["width_mm"]), float(crit["depth_mm"])
    e_base = mat["e_z_mpa"] if crit["z_layer_peel_aligned"] else mat["e_xy_mpa"]
    ei_2w, area_2w = compute_hollow_composite_ei(cb, ch, base_walls, nozzle_mm, base_infill_pct / 100.0, e_base)
    ei_4w, area_4w = compute_hollow_composite_ei(cb, ch, max(4, base_walls + 2), nozzle_mm, 0.25, e_base)

    rig_4w_pct = round(max(12.0, (ei_4w - ei_2w) / max(ei_2w, 1e-3) * 100.0), 1)
    zstr_4w_pct = round(max(15.0, (area_4w - area_2w) / max(area_2w, 1e-3) * 100.0), 1)
    new_walls = max(4, base_walls + 2)
    shell_frac_4w = min(0.96, (total_surf_mm2 * new_walls * nozzle_mm * 1.05 * 0.50) / max(total_vol_mm3, 1e-3))
    raw_fill_4w = shell_frac_4w + (1.0 - shell_frac_4w) * 0.25
    delta_fill = max(0.0, raw_fill_4w - max(base_fill, est_fill_base))
    est_g_4w = min(solid_mass_g * 0.98, max(base_grams, base_grams + solid_mass_g * delta_fill))
    fil_4w_g = round(max(0.0, min(max(0.0, solid_mass_g * 0.98 - base_grams), est_g_4w - base_grams)), 2)
    fil_4w_pct = round((fil_4w_g / max(base_grams, 1e-3)) * 100.0, 1)
    time_4w_pct = round(fil_4w_pct * 0.78, 1)
    time_4w_min = round(base_time_min * time_4w_pct / 100.0, 1)

    neck_ids = [f["id"] for f in findings if f["category"] in ("structural_neck", "thin_wall")]
    ov_ids = [f["id"] for f in findings if f["category"] in ("floating_island", "cantilever", "overhang", "slicer_warning")]
    stab_ids = [f["id"] for f in findings if f["category"] == "stability"]
    col_ids = [f["id"] for f in findings if f["category"] == "plate_collision"]

    # 1A. Slicer: 4 walls + 25% Gyroid infill
    recs.append(
        {
            "id": "rec_slicer_4walls_gyroid",
            "category": "slicer",
            "title": f"Increase Wall Loops ({base_walls} -> {new_walls}) + 25% Gyroid Infill",
            "action_summary": (
                f"Set `wall_loops = {new_walls}`, `sparse_infill_density = 25%`, `sparse_infill_pattern = gyroid`, "
                "and `wall_generator = arachne` in Bambu Studio process settings."
            ),
            "target_findings": neck_ids,
            "deltas": {
                "bending_rigidity_pct": rig_4w_pct,
                "z_layer_strength_pct": zstr_4w_pct,
                "flex_snap_safety_pct": -6.0 if object_type == "snap-fit" else 8.0,
                "support_waste_pct": 0.0,
                "support_waste_g": 0.0,
                "total_filament_pct": fil_4w_pct,
                "total_filament_g": fil_4w_g,
                "print_time_pct": time_4w_pct,
                "print_time_min": time_4w_min,
                "surface_quality": "Same",
            },
            "assumptions": (
                f"Hollow composite beam section ({cb:.1f} x {ch:.1f} mm) with {nozzle_mm * 1.05:.2f} mm perimeter line width."
            ),
            "agent_prompt": (
                f"Update slicer process settings to {new_walls} wall loops, 25% gyroid infill, and Arachne wall generation."
            ),
        }
    )

    # 1B. Slicer: Tree Slim support / AMS interface (when overhangs or islands exist)
    if ov_ids or extra_sup_g > 0.05:
        sup_g = round(extra_sup_g if extra_sup_g > 0.05 else max(0.8, base_grams * 0.09), 2)
        sup_min = round(extra_sup_min if extra_sup_min > 0.1 else max(3.5, sup_g * 2.4), 1)
        top_z = 0.0 if support_policy == "ams-interface" else mat["support_top_z_mm"]
        sup_label = (
            "AMS Zero-Clearance Dissolvable/Breakaway Support Interface"
            if support_policy == "ams-interface"
            else f"Tree Slim Supports (Build Plate Only, {mat['support_threshold_deg']} deg, Top Z {top_z:.2f} mm)"
        )
        recs.append(
            {
                "id": "rec_slicer_tree_supports",
                "category": "slicer",
                "title": f"Enable {sup_label}",
                "action_summary": (
                    f"Set `enable_support = 1`, `support_type = tree(auto)`, `support_style = tree_slim`, "
                    f"`support_on_build_plate_only = 1`, `support_threshold_angle = {mat['support_threshold_deg']}`, "
                    f"`support_top_z_distance = {top_z:.2f}`."
                ),
                "target_findings": ov_ids,
                "deltas": {
                    "bending_rigidity_pct": 0.0,
                    "z_layer_strength_pct": 0.0,
                    "flex_snap_safety_pct": 0.0,
                    "support_waste_pct": round(sup_g / max(base_grams * 0.1, 0.5) * 100.0, 1) if base_has_supports else 0.0,
                    "support_waste_g": sup_g,
                    "support_is_new": not base_has_supports,
                    "total_filament_pct": round(sup_g / base_grams * 100.0, 1),
                    "total_filament_g": sup_g,
                    "print_time_pct": round(sup_min / base_time_min * 100.0, 1),
                    "print_time_min": sup_min,
                    "surface_quality": "Better" if support_policy == "ams-interface" else "Worse",
                },
                "assumptions": (
                    "Measured from Bambu Pass 2 Tree(auto) probe."
                    if extra_sup_g > 0.05
                    else "Estimated from unsupported overhang area and material support threshold."
                ),
                "agent_prompt": (
                    f"Configure Bambu Studio Tree Slim supports on build plate only at {mat['support_threshold_deg']} deg threshold and {top_z:.2f} mm Top Z distance."
                ),
            }
        )

    # 1C. Slicer: Brim / Plate spacing when triggered
    if stab_ids or col_ids:
        title = (
            "Add 8 mm Outer Brim + >= 15 mm Inter-Object Plate Spacing"
            if (stab_ids and col_ids)
            else ("Increase Inter-Object Plate Spacing to >= 15 mm (Fixes rc=-101)" if col_ids else "Add 6-8 mm Outer-Only Brim")
        )
        recs.append(
            {
                "id": "rec_slicer_brim_spacing",
                "category": "slicer",
                "title": title,
                "action_summary": (
                    "Set `brim_type = outer_only`, `brim_width = 8`, `brim_object_gap = 0.1` on tall parts "
                    "and separate parts by >= 15 mm on the plate so tree supports and brims never collide."
                ),
                "target_findings": stab_ids + col_ids,
                "deltas": {
                    "bending_rigidity_pct": 0.0,
                    "z_layer_strength_pct": 0.0,
                    "flex_snap_safety_pct": 0.0,
                    "support_waste_pct": 0.0,
                    "support_waste_g": 0.0,
                    "total_filament_pct": round(0.4 / base_grams * 100.0, 1),
                    "total_filament_g": 0.4,
                    "print_time_pct": round(1.2 / base_time_min * 100.0, 1),
                    "print_time_min": 1.2,
                    "surface_quality": "Same",
                },
                "assumptions": "Single-layer outer brim widens effective base overturning moment arm.",
                "agent_prompt": "Enable an 8 mm outer-only brim on tall/narrow objects and ensure >= 15 mm spacing between parts on each plate.",
            }
        )

    # 2. Material Swap Recommendation
    alt_mat_key = "petg" if object_type in ("snap-fit", "enclosure", "articulated") else ("pla" if material_key == "silk-pla" else "petg")
    if material_key == "petg" and object_type == "bracket":
        alt_mat_key = "pa-cf"
    if alt_mat_key != material_key:
        alt = MATERIALS[alt_mat_key]
        e_alt = alt["e_z_mpa"] if crit["z_layer_peel_aligned"] else alt["e_xy_mpa"]
        rig_mat_pct = round((e_alt - e_base) / e_base * 100.0, 1)
        z_mat_pct = round((alt["sigma_z_mpa"] - mat["sigma_z_mpa"]) / mat["sigma_z_mpa"] * 100.0, 1)
        flex_mat_pct = round((alt["yield_strain_pct"] - mat["yield_strain_pct"]) / mat["yield_strain_pct"] * 100.0, 1)
        mass_mat_pct = round((alt["density_g_cm3"] - mat["density_g_cm3"]) / mat["density_g_cm3"] * 100.0, 1)
        recs.append(
            {
                "id": f"rec_material_{alt_mat_key}",
                "category": "material",
                "title": f"Swap Material: {mat['display_name']} -> {alt['display_name']}",
                "action_summary": (
                    f"Switch filament preset from {mat['display_name']} to {alt['display_name']} "
                    f"(Z-layer strength {mat['sigma_z_mpa']} -> {alt['sigma_z_mpa']} MPa, yield strain {mat['yield_strain_pct']}% -> {alt['yield_strain_pct']}%)."
                ),
                "target_findings": neck_ids + (ov_ids if material_key == "silk-pla" and alt_mat_key == "pla" else []),
                "deltas": {
                    "bending_rigidity_pct": rig_mat_pct,
                    "z_layer_strength_pct": z_mat_pct,
                    "flex_snap_safety_pct": flex_mat_pct,
                    "support_waste_pct": -20.0 if (material_key == "silk-pla" and alt_mat_key == "pla") else 0.0,
                    "support_waste_g": round(-0.2 * extra_sup_g, 2) if (material_key == "silk-pla" and alt_mat_key == "pla") else 0.0,
                    "total_filament_pct": mass_mat_pct,
                    "total_filament_g": round(base_grams * mass_mat_pct / 100.0, 1),
                    "print_time_pct": 8.0 if alt_mat_key in ("petg", "pa-cf") else -5.0,
                    "print_time_min": round(base_time_min * (0.08 if alt_mat_key in ("petg", "pa-cf") else -0.05), 1),
                    "surface_quality": "Better" if (material_key == "silk-pla" and alt_mat_key == "pla") else "Same",
                },
                "assumptions": f"Published anisotropic filament properties ({mat['display_name']} vs {alt['display_name']}).",
                "agent_prompt": f"Switch filament profile from {mat['display_name']} to {alt['display_name']} and adjust support threshold angle to {alt['support_threshold_deg']} deg.",
            }
        )

    # 3. Orientation Option (90 deg side laydown / optimal candidate orientation)
    best_orient = orientations[0] if orientations else None
    asis_orient = next((o for o in orientations if o["orientation"].startswith("As-is")), None)
    orient_rig_pct = round((mat["e_xy_mpa"] - mat["e_z_mpa"]) / mat["e_z_mpa"] * 100.0, 1)
    orient_z_pct = round((mat["sigma_xy_mpa"] - mat["sigma_z_mpa"]) / mat["sigma_z_mpa"] * 100.0, 1)
    orient_label = (
        best_orient["orientation"]
        if (best_orient and not best_orient["orientation"].startswith("As-is"))
        else "Rotate 90 deg onto Flat Side Face"
    )
    ov_delta_pct = -35.0
    if best_orient and asis_orient and asis_orient["overhang_area_mm2"] > 0.1:
        ov_delta_pct = round(
            (best_orient["overhang_area_mm2"] - asis_orient["overhang_area_mm2"])
            / asis_orient["overhang_area_mm2"]
            * 100.0,
            1,
        )
    recs.append(
        {
            "id": "rec_orient_90_side",
            "category": "orientation",
            "title": f"Re-orient Part: {orient_label}",
            "action_summary": (
                "Rotate part 90 deg so continuous XY perimeter loops align with the primary bending/tensile "
                "plane instead of loading weak Z-layer interfaces in peel."
            ),
            "target_findings": neck_ids + stab_ids,
            "deltas": {
                "bending_rigidity_pct": orient_rig_pct,
                "z_layer_strength_pct": orient_z_pct,
                "flex_snap_safety_pct": round(orient_z_pct * 0.65, 1),
                "support_waste_pct": ov_delta_pct,
                "support_waste_g": round(extra_sup_g * ov_delta_pct / 100.0, 2),
                "total_filament_pct": round(extra_sup_g * ov_delta_pct / 100.0 / base_grams * 100.0, 1),
                "total_filament_g": round(extra_sup_g * ov_delta_pct / 100.0, 2),
                "print_time_pct": -8.0 if stab_ids else -3.0,
                "print_time_min": round(base_time_min * (-0.08 if stab_ids else -0.03), 1),
                "surface_quality": "Same",
            },
            "assumptions": (
                f"Replaces Z-interlayer tension ({mat['sigma_z_mpa']} MPa, E_Z={mat['e_z_mpa']} MPa) with continuous XY filament strands ({mat['sigma_xy_mpa']} MPa, E_XY={mat['e_xy_mpa']} MPa)."
            ),
            "agent_prompt": f"Re-orient the model ({orient_label}) onto the build plate so continuous XY perimeters carry primary bending loads and lower Z height.",
        }
    )

    # 4A. CAD Modification: Root Fillet at Structural Neck (when neck detected or functional object)
    if neck_ids or object_type in ("bracket", "snap-fit", "enclosure", "cosmetic"):
        fillet_r = round(max(1.5, min(4.0, ch * 0.45)), 1)
        h_filleted = ch + 0.85 * fillet_r
        rig_fillet_pct = round(min(140.0, ((h_filleted / max(ch, 1.0)) ** 3 - 1.0) * 45.0), 1)
        zstr_fillet_pct = round(min(95.0, ((h_filleted / max(ch, 1.0)) ** 2 - 1.0) * 55.0 + 18.0), 1)
        neck_loc = next(
            (f["location_mm"] for f in findings if f["category"] == "structural_neck"),
            [0.0, 0.0, 0.0],
        )
        recs.append(
            {
                "id": "rec_cad_root_fillet",
                "category": "cad",
                "title": f"Add R = {fillet_r:.1f} mm Root Fillet / Gusset at Structural Neck",
                "action_summary": (
                    f"Blend sharp cross-section transition near ({neck_loc[0]:.1f}, {neck_loc[1]:.1f}, {neck_loc[2]:.1f} mm) "
                    f"with an R = {fillet_r:.1f} mm fillet (or 45 deg gusset rib) to eliminate notch stress concentration K_t."
                ),
                "target_findings": neck_ids,
                "deltas": {
                    "bending_rigidity_pct": rig_fillet_pct,
                    "z_layer_strength_pct": zstr_fillet_pct,
                    "flex_snap_safety_pct": 28.0,
                    "support_waste_pct": 0.0,
                    "support_waste_g": 0.0,
                    "total_filament_pct": 1.5,
                    "total_filament_g": round(max(0.2, base_grams * 0.015), 1),
                    "print_time_pct": 1.0,
                    "print_time_min": round(max(0.3, base_time_min * 0.01), 1),
                    "surface_quality": "Better",
                },
                "assumptions": f"Local section depth increases by ~{0.85 * fillet_r:.1f} mm and notch factor K_t drops from ~2.1 to ~1.25.",
                "agent_prompt": (
                    f"Modify the CAD script/mesh to add an R = {fillet_r:.1f} mm root fillet (or 45 deg gusset) at the structural bottleneck near ({neck_loc[0]:.1f}, {neck_loc[1]:.1f}, {neck_loc[2]:.1f} mm)."
                ),
            }
        )

    # 4B. CAD Modification: 45 deg Chamfers + Teardrop Holes + Vaulted Ceilings
    if ov_ids:
        isl_loc = next(
            (f["location_mm"] for f in findings if f["category"] in ("floating_island", "cantilever", "overhang")),
            [0.0, 0.0, 10.0],
        )
        recs.append(
            {
                "id": "rec_cad_chamfer_teardrop",
                "category": "cad",
                "title": "Add 45 deg Support-Free Chamfers, Teardrop Arches & Vaulted Ceilings",
                "action_summary": (
                    f"Add 45 deg underside bevels beneath floating bosses/cantilevers near ({isl_loc[0]:.1f}, {isl_loc[1]:.1f}, {isl_loc[2]:.1f} mm), "
                    "convert horizontal holes/wheel arches to 45 deg crown teardrops, and pitch flat interior roofs into 45 deg vaulted gables."
                ),
                "target_findings": ov_ids,
                "deltas": {
                    "bending_rigidity_pct": 12.0,
                    "z_layer_strength_pct": 10.0,
                    "flex_snap_safety_pct": 0.0,
                    "support_waste_pct": -90.0,
                    "support_waste_g": round(-0.9 * extra_sup_g, 2),
                    "total_filament_pct": round((-0.9 * extra_sup_g + 0.02 * base_grams) / base_grams * 100.0, 1),
                    "total_filament_g": round(-0.9 * extra_sup_g + 0.02 * base_grams, 2),
                    "print_time_pct": round(-0.85 * extra_sup_min / base_time_min * 100.0, 1) if extra_sup_min > 0 else -6.0,
                    "print_time_min": round(-0.85 * extra_sup_min if extra_sup_min > 0 else -0.06 * base_time_min, 1),
                    "surface_quality": "Better",
                },
                "assumptions": "Keeps all downward surfaces >= 45 deg from horizontal so perimeters overlap >= 50% without support scars.",
                "agent_prompt": (
                    f"Refactor the CAD geometry around ({isl_loc[0]:.1f}, {isl_loc[1]:.1f}, {isl_loc[2]:.1f} mm) to add 45 deg underside chamfers under floating bosses/ledges, convert horizontal openings to 45 deg crown teardrops, and vault flat interior ceilings."
                ),
            }
        )

    # 5. Multi-Part Splitting & Snap-Together Redesign Option
    if split_proposals:
        sp0 = split_proposals[0]
        recs.append(
            {
                "id": "rec_split_snap_together",
                "category": "split",
                "title": f"Split & Snap-Together: {sp0['label']}",
                "action_summary": f"{sp0['joinery_type']} — {sp0['joinery_spec']}",
                "target_findings": ov_ids + stab_ids,
                "deltas": {
                    "bending_rigidity_pct": -5.0,
                    "z_layer_strength_pct": 25.0,
                    "flex_snap_safety_pct": 15.0,
                    "support_waste_pct": -100.0,
                    "support_waste_g": round(-extra_sup_g, 2),
                    "total_filament_pct": round((-extra_sup_g + 0.04 * base_grams) / base_grams * 100.0, 1),
                    "total_filament_g": round(-extra_sup_g + 0.04 * base_grams, 2),
                    "print_time_pct": round((-extra_sup_min + 2.5) / base_time_min * 100.0, 1),
                    "print_time_min": round(-extra_sup_min + 2.5, 1),
                    "surface_quality": "Better",
                },
                "assumptions": (
                    f"Cuts {sp0['cut_area_mm2']:.0f} mm^2 plane so both halves print flat on the build plate with zero external supports."
                ),
                "agent_prompt": (
                    f"Split `{sp0['part_name']}` along {sp0['axis']} = {sp0['position_mm']} mm into two flat-bed printable parts with {sp0['joinery_type']}: {sp0['joinery_spec']}"
                ),
            }
        )

    return recs


# ---------------------------------------------------------------------------
# Full Model Audit Pipeline & Before/After Diffing
# ---------------------------------------------------------------------------


def audit_single_target(
    target: Path,
    role_prefix: str,
    material_key: str,
    nozzle_mm: float,
    object_type: str,
    support_policy: str,
    probe_supports: bool,
    try_orientations: bool,
    slicer_override: str | None = None,
) -> tuple[dict[str, Any], dict[str, PartMesh]]:
    """Run complete slicer + geometry + statics audit on one target."""
    parts, input_kind, container_info = load_target_models(target)
    project_settings = container_info.get("project_settings", {})

    slicer_report = run_bambu_two_pass_audit(
        target=target,
        input_kind=input_kind,
        parts=parts,
        project_settings=project_settings,
        material_key=material_key,
        nozzle_mm=nozzle_mm,
        support_policy=support_policy,
        probe_supports=probe_supports,
        slicer_override=slicer_override,
    )

    pass1 = slicer_report.get("pass1")
    wall_loops = int(pass1["wall_loops"]) if pass1 else int(project_settings.get("wall_loops", 2) or 2)
    raw_infill = str(project_settings.get("sparse_infill_density", "15")).rstrip("%")
    infill_pct = float(pass1["sparse_infill_density_pct"]) if pass1 else float(raw_infill or 15.0)

    part_reports: list[dict[str, Any]] = []
    mesh_map: dict[str, PartMesh] = {}

    for idx, pm in enumerate(parts):
        mesh_id = f"{role_prefix}_part_{idx}"
        mesh_map[mesh_id] = pm
        geo = analyze_part_geometry(pm, nozzle_mm)
        stat = analyze_part_statics(
            pm,
            material_key=material_key,
            nozzle_mm=nozzle_mm,
            object_type=object_type,
            wall_loops=wall_loops,
            infill_pct=infill_pct,
        )
        part_reports.append(
            {
                "part_id": f"part_{idx}",
                "name": pm.name,
                "plate_id": pm.plate_id,
                "plate_name": str(pm.metadata.get("plate_name") or f"Plate {pm.plate_id}"),
                "color": pm.color,
                "mesh_id": mesh_id,
                **geo,
                "statics": stat,
            }
        )

    clearances = compute_multi_part_clearances(parts)
    orientations = (
        evaluate_candidate_orientations(parts[0], material_key, nozzle_mm)
        if (try_orientations and len(parts) == 1)
        else []
    )
    split_proposals = propose_split_planes(parts, part_reports)
    findings = synthesize_findings(
        part_reports, slicer_report, clearances, material_key, nozzle_mm, object_type
    )
    recommendations = generate_recommendations(
        part_reports,
        slicer_report,
        findings,
        orientations,
        split_proposals,
        material_key,
        nozzle_mm,
        object_type,
        support_policy,
    )

    thresh_str = str(MATERIALS[material_key]["support_threshold_deg"])
    total_islands = sum(len(pr["forensics"]["floating_islands"]) for pr in part_reports)
    total_cantilevers = sum(len(pr["forensics"]["cantilever_jumps"]) for pr in part_reports)
    total_ov_area = round(
        sum(pr["overhangs"]["area_by_bambu_threshold_deg_mm2"].get(thresh_str, 0.0) for pr in part_reports),
        2,
    )
    bambu_warn_count = len((pass1 or {}).get("warnings", []))
    collision_rc = bool((slicer_report.get("support_delta") or {}).get("collision_rc_101", False))

    strict_reasons: list[str] = []
    if bambu_warn_count > 0:
        strict_reasons.append(f"{bambu_warn_count} Bambu Studio slicer warning(s)")
    if collision_rc:
        strict_reasons.append("Plate-spacing collision under supports (rc=-101)")
    if total_islands > 0:
        strict_reasons.append(f"{total_islands} mid-air floating island(s)")
    if total_ov_area > 10.0:
        strict_reasons.append(
            f"{total_ov_area:.1f} mm^2 overhang exceeding {thresh_str} deg horizontal threshold"
        )

    vol_mm3 = sum(pr["topology"]["volume_mm3"] for pr in part_reports)
    solid_mass_g = (vol_mm3 / 1000.0) * MATERIALS[material_key]["density_g_cm3"]
    est_g = round(solid_mass_g * 0.45, 2)
    filament_g = float(pass1["total_grams"]) if (pass1 and pass1["total_grams"] > 0) else max(0.2, est_g)
    solid_mass_g = max(filament_g, solid_mass_g)
    print_time_min = (
        round(float(pass1["total_time_s"]) / 60.0, 1)
        if (pass1 and pass1["total_time_s"] > 0)
        else round(filament_g * 2.5, 1)
    )
    min_ei = min(
        (pr["statics"]["critical_section"]["effective_ei_nmm2"] for pr in part_reports),
        default=0.0,
    )
    max_stab = max((pr["stability"]["stability_ratio"] for pr in part_reports), default=0.0)
    total_bed = round(sum(pr["stability"]["bed_contact_area_mm2"] for pr in part_reports), 2)

    target_data = {
        "label": target.name,
        "input_kind": input_kind,
        "summary": {
            "part_count": len(part_reports),
            "plate_count": len({pr["plate_id"] for pr in part_reports}),
            "floating_islands": total_islands,
            "cantilever_jumps": total_cantilevers,
            "overhang_area_threshold_mm2": total_ov_area,
            "bambu_warnings_count": bambu_warn_count,
            "filament_g": round(filament_g, 2),
            "solid_mass_g": round(solid_mass_g, 2),
            "extra_support_g": float((slicer_report.get("support_delta") or {}).get("extra_grams", 0.0)),
            "print_time_min": print_time_min,
            "bed_contact_area_mm2": total_bed,
            "max_stability_ratio": max_stab,
            "min_critical_ei_nmm2": round(min_ei, 1),
            "findings_count": len(findings),
        },
        "slicer": slicer_report,
        "parts": part_reports,
        "clearances": clearances,
        "orientations": orientations,
        "split_proposals": split_proposals,
        "findings": findings,
        "recommendations": recommendations,
        "strict_gate": {
            "passed": len(strict_reasons) == 0,
            "reasons": strict_reasons,
        },
    }
    return target_data, mesh_map


def compute_before_after_comparison(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Quantify Before vs After engineering deltas."""
    bs, as_ = before["summary"], after["summary"]

    def pct_change(old: float, new: float) -> float:
        if abs(old) < 1e-6:
            return 0.0 if abs(new) < 1e-6 else 100.0
        return round((new - old) / abs(old) * 100.0, 1)

    keys = (
        "floating_islands",
        "cantilever_jumps",
        "overhang_area_threshold_mm2",
        "bambu_warnings_count",
        "filament_g",
        "extra_support_g",
        "print_time_min",
        "bed_contact_area_mm2",
        "max_stability_ratio",
        "min_critical_ei_nmm2",
        "findings_count",
    )
    metrics_diff = {}
    for k in keys:
        old_v = float(bs.get(k, 0.0))
        new_v = float(as_.get(k, 0.0))
        metrics_diff[k] = {
            "before": round(old_v, 2),
            "after": round(new_v, 2),
            "delta": round(new_v - old_v, 2),
            "delta_pct": pct_change(old_v, new_v),
        }

    return {
        "before_label": before["label"],
        "after_label": after["label"],
        "strict_before": before["strict_gate"]["passed"],
        "strict_after": after["strict_gate"]["passed"],
        "metrics_diff": metrics_diff,
    }


def run_full_audit(
    target: Path,
    compare_target: Path | None = None,
    material_key: str = "pla",
    nozzle_mm: float = 0.4,
    object_type: str = "general",
    support_policy: str = "minimal",
    probe_supports: bool = False,
    try_orientations: bool = False,
    strict_support_free: bool = False,
    slicer_override: str | None = None,
) -> tuple[dict[str, Any], dict[str, PartMesh]]:
    """Top-level programmatic entry point returning `(report_dict, mesh_map)`."""
    baseline, meshes = audit_single_target(
        target=target,
        role_prefix="before",
        material_key=material_key,
        nozzle_mm=nozzle_mm,
        object_type=object_type,
        support_policy=support_policy,
        probe_supports=probe_supports,
        try_orientations=try_orientations,
        slicer_override=slicer_override,
    )

    after_data = None
    comparison = None
    if compare_target is not None:
        after_data, after_meshes = audit_single_target(
            target=compare_target,
            role_prefix="after",
            material_key=material_key,
            nozzle_mm=nozzle_mm,
            object_type=object_type,
            support_policy=support_policy,
            probe_supports=probe_supports,
            try_orientations=try_orientations,
            slicer_override=slicer_override,
        )
        meshes.update(after_meshes)
        comparison = compute_before_after_comparison(baseline, after_data)

    meshes_manifest = {
        mid: {
            "filename": f"{mid}.stl",
            "name": pm.name,
            "role": "after" if mid.startswith("after_") else "before",
            "color": pm.color,
            "plate_id": pm.plate_id,
        }
        for mid, pm in meshes.items()
    }

    report = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "compare" if compare_target is not None else "single",
        "parameters": {
            "material": material_key,
            "material_display": MATERIALS[material_key]["display_name"],
            "nozzle_mm": nozzle_mm,
            "object_type": object_type,
            "support_policy": support_policy,
            "probe_supports": probe_supports,
            "try_orientations": try_orientations,
            "strict_support_free": strict_support_free,
        },
        "baseline": baseline,
        "after": after_data,
        "comparison": comparison,
        "meshes": meshes_manifest,
    }
    return report, meshes


# ---------------------------------------------------------------------------
# Output Writers: Report Directory, Standalone HTML, and Markdown Summary
# ---------------------------------------------------------------------------


def write_report_bundle(out_dir: Path, report: dict[str, Any], meshes: dict[str, PartMesh]) -> Path:
    """Write `audit.json` and `meshes/*.stl` for `serve_report.py`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    meshes_dir = out_dir / "meshes"
    meshes_dir.mkdir(exist_ok=True)
    for mid, pm in meshes.items():
        (meshes_dir / f"{mid}.stl").write_bytes(pm.to_binary_stl_bytes())
    audit_path = out_dir / "audit.json"
    audit_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return audit_path


def export_standalone_html(html_path: Path, report: dict[str, Any], meshes: dict[str, PartMesh]) -> Path:
    """Bundle viewer HTML + CSS + vendored Three.js + base64 STL meshes into one offline .html file."""
    viewer_dir = Path(__file__).resolve().parent.parent / "viewer"
    index_html = (viewer_dir / "index.html").read_text(encoding="utf-8")
    styles_css = (viewer_dir / "styles.css").read_text(encoding="utf-8")
    app_js = (viewer_dir / "app.js").read_text(encoding="utf-8")
    three_js = (viewer_dir / "vendor" / "three-bundle.min.js").read_text(encoding="utf-8")

    b64_meshes = {
        mid: base64.b64encode(pm.to_binary_stl_bytes()).decode("ascii")
        for mid, pm in meshes.items()
    }
    bootstrap_payload = {
        "standalone": True,
        "report": report,
        "meshes_base64": b64_meshes,
    }
    # Escape closing script tags inside JSON
    safe_json = json.dumps(bootstrap_payload).replace("</", "<\\/")

    inline_head = (
        f"<style>\n{styles_css}\n</style>\n"
        f"<script>\nwindow.__PRINT_AUDIT_BOOTSTRAP__ = {safe_json};\n</script>"
    )
    inline_scripts = (
        f"<script>\n{three_js}\n</script>\n"
        f"<script>\n{app_js}\n</script>"
    )

    rendered = index_html.replace("<!-- PRINT_AUDIT_HEAD_INJECT -->", inline_head)
    rendered = rendered.replace('<link rel="stylesheet" href="/styles.css">', "")
    rendered = rendered.replace('<script src="/vendor/three-bundle.min.js"></script>', "")
    rendered = rendered.replace('<script src="/app.js"></script>', inline_scripts)

    html_path.parent.mkdir(parents=True, exist_ok=True)
    html_path.write_text(rendered, encoding="utf-8")
    return html_path


def format_markdown_summary(report: dict[str, Any]) -> str:
    """Format a concise, scannable Markdown engineering audit summary."""
    params = report["parameters"]
    base = report["baseline"]
    bs = base["summary"]
    lines: list[str] = [
        f"# 3D Printability & Statics Audit: `{base['label']}`",
        "",
        (
            f"- **Material:** {params['material_display']} (`{params['material']}`) | "
            f"**Nozzle:** {params['nozzle_mm']:.2f} mm | "
            f"**Object Type:** `{params['object_type']}` | "
            f"**Support Policy:** `{params['support_policy']}`"
        ),
        (
            f"- **Parts:** {bs['part_count']} across {bs['plate_count']} plate(s) | "
            f"**Est. Filament:** {bs['filament_g']:.1f} g | "
            f"**Est. Time:** {bs['print_time_min']:.1f} min | "
            f"**Support-Free Gate:** {'PASS' if base['strict_gate']['passed'] else 'FAIL (' + '; '.join(base['strict_gate']['reasons']) + ')'}"
        ),
    ]

    slicer = base["slicer"]
    if slicer["slicer_available"]:
        sd = slicer.get("support_delta")
        extra_txt = (
            f" | **Pass 2 Tree Supports:** +{sd['extra_grams']:.2f} g, +{sd['extra_time_s'] / 60.0:.1f} min"
            + (" **[COLLISION rc=-101!]**" if sd["collision_rc_101"] else "")
            if sd
            else ""
        )
        lines.append(
            f"- **Slicer ({slicer['slicer_binary']}):** {bs['bambu_warnings_count']} Pass-1 warning(s){extra_txt}"
        )
    else:
        lines.append("- **Slicer:** Not installed (completed full geometry + statics analysis)")

    if report["comparison"] is not None:
        comp = report["comparison"]
        md = comp["metrics_diff"]
        lines.extend(
            [
                "",
                f"## Before vs After Comparison (`{comp['before_label']}` -> `{comp['after_label']}`)",
                "",
                "| Metric | Before | After | Delta |",
                "|---|---:|---:|---:|",
            ]
        )
        for label, key in (
            ("Floating Islands", "floating_islands"),
            ("Cantilever Jumps", "cantilever_jumps"),
            ("Overhang Area (mm^2)", "overhang_area_threshold_mm2"),
            ("Bambu Warnings", "bambu_warnings_count"),
            ("Extra Support (g)", "extra_support_g"),
            ("Filament (g)", "filament_g"),
            ("Print Time (min)", "print_time_min"),
            ("Critical Rigidity EI (N*mm^2)", "min_critical_ei_nmm2"),
        ):
            row = md[key]
            lines.append(
                f"| {label} | {row['before']} | {row['after']} | {row['delta']:+} ({row['delta_pct']:+}%) |"
            )

    active = report["after"] if report["after"] is not None else base
    lines.extend(["", "## Ranked Diagnostic Findings", ""])
    if not active["findings"]:
        lines.append("- None — clean support-free geometry and uniform structural sections.")
    else:
        for f in active["findings"]:
            loc = f["location_mm"]
            lines.append(
                f"- **{f['id']} [{f['severity'].upper()}] {f['title']}** "
                f"@ `({loc[0]:.1f}, {loc[1]:.1f}, {loc[2]:.1f}) mm` — {f['detail']}"
            )

    if active["orientations"]:
        lines.extend(
            [
                "",
                "## Candidate Orientation Ranking",
                "",
                "| Rank | Orientation | Overhang (mm^2) | Floating Islands | Bed Area (mm^2) | Stability Ratio |",
                "|---:|---|---:|---:|---:|---:|",
            ]
        )
        for o in active["orientations"]:
            lines.append(
                f"| {o['rank']} | {o['orientation']} | {o['overhang_area_mm2']:.1f} | "
                f"{o['floating_islands']} | {o['bed_contact_area_mm2']:.1f} | {o['stability_ratio']:.2f} |"
            )

    lines.extend(
        [
            "",
            "## Recommendations & Expected `%` Delta Table",
            "",
            "| Category | Option | Bending Rigidity | Z-Layer Strength | Snap Safety | Support Waste | Total Filament | Print Time | Surface |",
            "|---|---|---:|---:|---:|---:|---:|---:|---|",
        ]
    )
    for r in active["recommendations"]:
        d = r["deltas"]
        sup_cell = (
            f"New ({d['support_waste_g']:+.2f}g)"
            if d.get("support_is_new")
            else f"{d['support_waste_pct']:+.0f}% ({d['support_waste_g']:+.1f}g)"
        )
        lines.append(
            f"| `{r['category']}` | **{r['title']}** | "
            f"{d['bending_rigidity_pct']:+.1f}% | {d['z_layer_strength_pct']:+.1f}% | "
            f"{d['flex_snap_safety_pct']:+.1f}% | {sup_cell} | "
            f"{d['total_filament_pct']:+.1f}% ({d['total_filament_g']:+.1f}g) | "
            f"{d['print_time_pct']:+.1f}% ({d['print_time_min']:+.1f}m) | {d['surface_quality']} |"
        )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Audit 3D models (.3mf/.stl/.obj) for FDM printability, Bambu Studio warnings, and anisotropic statics."
    )
    parser.add_argument("target", help="Path to .3mf, .stl, .obj, or directory of .stl files")
    parser.add_argument("--compare", dest="compare_path", help="Modified model path for Before/After diff mode")
    parser.add_argument(
        "--material",
        choices=tuple(MATERIALS.keys()),
        default="pla",
        help="Target filament material (default: pla)",
    )
    parser.add_argument("--nozzle", type=float, default=0.4, help="Nozzle diameter in mm (default: 0.4)")
    parser.add_argument(
        "--object-type",
        choices=("general", "cosmetic", "bracket", "snap-fit", "enclosure", "articulated"),
        default="general",
        help="Functional class driving statics and DFM rules (default: general)",
    )
    parser.add_argument(
        "--support-policy",
        choices=("none", "minimal", "ams-interface"),
        default="minimal",
        help="Acceptable support strategy (default: minimal)",
    )
    parser.add_argument(
        "--probe-supports",
        action="store_true",
        help="Run Pass 2 Bambu Studio re-slice with Tree (auto) supports to measure waste and collisions",
    )
    parser.add_argument(
        "--try-orientations",
        action="store_true",
        help="Rank canonical build-plate orientations on single-part models",
    )
    parser.add_argument(
        "--strict-support-free",
        action="store_true",
        help="Exit non-zero (code 2) if any Bambu warning, floating island, or excessive overhang is detected",
    )
    parser.add_argument("--slicer-path", help="Explicit Bambu Studio / OrcaSlicer binary path (or 'none')")
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout")
    parser.add_argument("--out-dir", help="Write audit.json + STL mesh bundle into this directory")
    parser.add_argument("--export-html", help="Write self-contained offline 3D HTML report to this file")
    parser.add_argument("--serve", action="store_true", help="Launch local interactive 3D viewer on 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port for --serve (default: 8765)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    target = Path(args.target)
    compare = Path(args.compare_path) if args.compare_path else None

    report, meshes = run_full_audit(
        target=target,
        compare_target=compare,
        material_key=args.material,
        nozzle_mm=args.nozzle,
        object_type=args.object_type,
        support_policy=args.support_policy,
        probe_supports=args.probe_supports,
        try_orientations=args.try_orientations,
        strict_support_free=args.strict_support_free,
        slicer_override=args.slicer_path,
    )

    bundle_dir: Path | None = Path(args.out_dir) if args.out_dir else None
    if bundle_dir is not None:
        write_report_bundle(bundle_dir, report, meshes)

    if args.export_html:
        export_standalone_html(Path(args.export_html), report, meshes)

    if args.json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(format_markdown_summary(report))

    if args.serve:
        import importlib.util

        serve_script = Path(__file__).resolve().parent / "serve_report.py"
        spec = importlib.util.spec_from_file_location("serve_report", serve_script)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load viewer server from {serve_script}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if bundle_dir is not None:
            mod.serve_directory(bundle_dir, host="127.0.0.1", port=args.port)
        else:
            with tempfile.TemporaryDirectory(prefix="print-audit-serve-") as tmp_serve:
                tmp_path = Path(tmp_serve)
                write_report_bundle(tmp_path, report, meshes)
                mod.serve_directory(tmp_path, host="127.0.0.1", port=args.port)

    active = report["after"] if report["after"] is not None else report["baseline"]
    if args.strict_support_free and not active["strict_gate"]["passed"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
