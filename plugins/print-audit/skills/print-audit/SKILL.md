---
name: print-audit
description: Audits 3D print models (.3mf, .stl, .obj, or STL directories) for FDM printability, Bambu Studio slicer warnings, mid-air floating islands, overhangs, bed stability, and anisotropic structural statics, then ranks slicer, material, orientation, CAD, and snap-together split fixes with quantified expected % deltas and an offline interactive 3D viewer. This skill should be used when the user asks to audit or check a 3D model before printing, debug Bambu Studio or OrcaSlicer floating-region or collision warnings, eliminate or tune slicer supports, evaluate bracket or snap-fit rigidity and Z-layer delamination risk, split a part into flat-printable snap-together pieces, or verify before-and-after 3D CAD improvements.
compatibility: Needs python3 (3.11+); uv is recommended to run audit_print.py with PEP 723 dependencies (trimesh, shapely, numpy, scipy), with a stdlib fallback included. Bambu Studio CLI or OrcaSlicer is optional for live two-pass slicer probing.
---

# Print Audit

Audit `.3mf`, `.stl`, and `.obj` models before filament hits the build plate: catch mid-air floating islands, steep cantilevers, support-fusing crevices, bed-detachment instability, and weak Z-layer structural necks, then present quantified redesign options before modifying any geometry.

## Operating rules

1. **Measure first; edit CAD or `.3mf` files only after user approval.** Run `audit_print.py` and present the ranked findings and expected `%` delta table before changing source scripts, meshes, or slicer presets.
2. **Never commit host paths or ephemeral build outputs.** Write scratch bundles and HTML exports to a temporary directory unless the user names an output path inside their workspace.
3. **Verify every fix with `--compare`.** After applying approved slicer, orientation, split, or CAD changes, re-run `audit_print.py` comparing baseline against the revised model so every resolved island, warning, and rigidity gain is proved quantitatively.

## Workflow

### 1. Infer print intent

Determine four parameters from the user's request, filenames, or `.3mf` metadata, falling back to defaults without blocking when obvious:

- `--object-type`: `general` (default), `cosmetic` (display models, Silk PLA skins, delicate appendages), `bracket` (cantilever loads, root bending), `snap-fit` (flex arms governed by yield strain), `enclosure` (shells, bosses, clamshell seams), or `articulated` (print-in-place joints needing `>= 0.35-0.45 mm` clearance).
- `--material`: `pla` (default), `silk-pla`, `petg`, `tpu`, `abs`, `asa`, or `pa-cf`.
- `--nozzle`: nozzle diameter in mm (default `0.4`).
- `--support-policy`: `none` (strict support-free target), `minimal` (default — build-plate-only Tree Slim supports acceptable), or `ams-interface` (zero-clearance breakaway/dissolvable interface).

Done when the target path and all four intent flags are selected.

### 2. Run the two-pass slicer, geometry, and statics audit

Execute `audit_print.py` via `uv run` (`<skill-dir>` is the directory containing this `SKILL.md`):

```bash
uv run <skill-dir>/scripts/audit_print.py <target> \
  --material <material> \
  --nozzle <nozzle> \
  --object-type <object-type> \
  --support-policy <support-policy> \
  --probe-supports \
  --out-dir <report-dir>
```

Add `--try-orientations` when auditing a single-part `.stl` or `.obj` whose optimal build orientation is open. Add `--compare <after-path>` when evaluating a revised design against a baseline. Add `--strict-support-free` in automated gates that must exit non-zero on any Bambu warning, floating island, or threshold overhang. Fall back to `python3` if `uv` is unavailable.

Done when `<report-dir>/audit.json` and the stdout summary are produced.

### 3. Interpret slicer, geometry, and statics evidence

Consult `references/materials-and-statics.md` when interpreting Bambu Studio exit codes, material anisotropy ratios, or hollow-shell mechanics. Evaluate three evidence layers together:

- **Two-pass Bambu Studio CLI probe** (when `slicer_available: true`):
  - Pass 1 (as-is / supports off) surfaces `warning_message` entries (`has floating regions`, `has floating cantilever`), `outside` boundary violations, `Overhang wall` time, and `Bridge` time.
  - Pass 2 (`--probe-supports`) measures exact extra support grams (`+g`), extra time (`+s`), unreached overhangs, and **plate-spacing collisions (`rc == -101`)** where expanding tree branches hit neighboring parts.
- **0.2 mm Z-slice geometry forensics**:
  - Pinpoints exact `(x, y, z)` initiation coordinates of **floating islands** (zero overlap with buffered previous layer) and **cantilever jumps** (`> 0.6 mm` single-layer step).
  - Flags **narrow horizontal slots (`< 2.0 mm` tall)** where supports weld shut, **thin walls (`< 2 x nozzle`)**, **bed stability ratio** (`h / sqrt(bed_area) > 3.0`), and tight multi-part clearances.
- **FDM anisotropic statics**:
  - Cross-section sweeps (`A`, `I_min`, `S_min`, `J`) along `X`, `Y`, and `Z` locate **structural bottlenecks** (sharp neck drops) and flag whether tensile bending peel aligns across weak Z-layer interfaces (`sigma_Z << sigma_XY`).

Done when every critical and high finding is mapped to its root geometric or slicer cause and exact `(x, y, z)` coordinate.

### 4. Present ranked options, `%` deltas, and 3D visual inspection

Consult `references/dfm-redesign-patterns.md` before proposing CAD edits or multi-part splits so joinery dimensions and clearances are concrete. Present a structured report covering:

1. **Executive Printability Verdict** — pass/fail status, filament grams, print time, Pass 2 support waste, and top 3 risks with `(x, y, z)` coordinates.
2. **Quantified Recommendations & Expected `%` Delta Table** — group actionable options across:
   - **Slicer-only** (wall loops, Gyroid infill, Arachne, Tree Slim threshold + Top Z distance, outer brim, `>= 15 mm` plate spacing)
   - **Material swap** (e.g., Silk PLA -> Basic PLA or PETG for snap/interlayer toughness)
   - **Orientation** (aligning load planes with continuous XY perimeters)
   - **CAD geometry tweaks** (`45 deg` underside chamfers, root fillets at necks, `45 deg` crown teardrops, vaulted ceilings, sacrificial bridge membranes)
   - **Multi-part split & snap-together** (beltline or clamshell cut plane + stepped alignment rim, cantilever snap-clips, octagonal press/slip pins, or dovetails)
   Include expected `%` deltas for **Bending Rigidity**, **Z-Layer Strength**, **Snap Safety**, **Support Waste**, **Total Filament**, **Print Time**, and **Surface Quality**, along with key assumptions.
3. **Interactive 3D Workbench** — when visual inspection, camera fly-to pins, split-plane exploded preview, or interactive "What-If" fix selection helps the user decide:
   - Export a standalone offline HTML file: `--export-html <output.html>`
   - Or launch the localhost viewer: `python3 <skill-dir>/scripts/serve_report.py <report-dir> --port 8765` (writes user-chosen fixes to `<report-dir>/selected_fixes.json`).

Stop and ask which fixes (or saved `selected_fixes.json` plan) to apply.

### 5. Apply approved fixes and verify Before vs After

Implement only the user-approved slicer, orientation, CAD, or split changes. Then re-run in comparison mode:

```bash
uv run <skill-dir>/scripts/audit_print.py <before-path> \
  --compare <after-path> \
  --material <material> \
  --object-type <object-type> \
  --probe-supports \
  --export-html <diff-report.html>
```

Confirm zero regressions in floating islands, Bambu warnings, plate collisions, stability ratio, and critical section rigidity, and report the verified Before vs After delta table.

## References

- `references/dfm-redesign-patterns.md` — concrete FDM joinery and support-elimination catalog (beltline/clamshell splits, cantilever snap-clips, stepped rims, press/slip pin tolerances, dovetails, teardrops, `45 deg` chamfers, vaulted roofs, sacrificial bridges, breakaway fins). Read in step 4 and step 5.
- `references/materials-and-statics.md` — anisotropic mechanical properties (`PLA`, `Silk PLA`, `PETG`, `TPU`, `ABS`, `ASA`, `PA-CF`), composite perimeter-shell vs infill beam mechanics, and Bambu Studio CLI exit codes and warning semantics. Read in step 3.
- `scripts/audit_print.py` & `scripts/serve_report.py` — execute via CLI; do not load into context unless modifying the plugin itself.
