# Anisotropic FDM Materials, Composite Statics & Bambu CLI Reference

Reference properties and slicer semantics used by `audit_print.py` when computing structural bottlenecks, expected `%` deltas, and Bambu Studio two-pass diagnostics.

---

## 1. Anisotropic FDM Material Properties

Fused filament parts behave as orthotropic laminates: extruded polymer chains align along XY perimeters and bridges, whereas vertical Z strength relies on thermal inter-bead diffusion across partial contact necks.

| Material (`--material`) | $E_{XY}$ (MPa) | $E_Z$ (MPa) | $\sigma_{XY}$ (MPa) | $\sigma_Z$ (MPa) | $\sigma_Z / \sigma_{XY}$ | Yield Strain $\varepsilon_y$ (%) | Density ($\text{g/cm}^3$) | Support Threshold (from horiz.) | Top Z Dist. (mm) | Primary Tradeoff |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `pla` (Basic PLA) | 2850 | 2150 | 52 | 26 | 0.50 | 2.2 | 1.24 | `25 deg` | `0.20` | Stiff, crisp overhangs; brittle snap failure & ~55 C softening |
| `silk-pla` (Silk PLA) | 2100 | 1450 | 34 | 12 | **0.35** | 2.6 | 1.24 | `30 deg` | `0.22` | Elastomer-modified sheen causes die-swell overhang curl & very weak Z-layer peel |
| `petg` (PETG) | 2050 | 1550 | 46 | 28 | **0.61** | **4.2** | 1.27 | `30 deg` | `0.25` | Best general snap-fit & layer toughness; supports weld tightly if Top Z `< 0.25 mm` |
| `tpu` (TPU 95A) | 65 | 48 | 28 | 22 | **0.79** | **35.0** | 1.21 | `35 deg` | `0.28` | Flexible impact/hinge elastomer; stringy bridges & hard-to-peel supports |
| `abs` (ABS) | 2150 | 1550 | 41 | 21 | 0.51 | 3.5 | 1.05 | `25 deg` | `0.20` | ~95 C heat resistance; warps/delaminates without enclosed chamber + brim |
| `asa` (ASA) | 2100 | 1500 | 40 | 22 | 0.55 | 3.6 | 1.07 | `25 deg` | `0.20` | UV-stable outdoor brackets & enclosures; needs enclosed chamber + brim |
| `pa-cf` (PAHT/PA6-CF) | **5200** | 2300 | **88** | **34** | 0.39 | 1.9 | 1.25 | `25 deg` | `0.22` | Highest XY stiffness & heat rating; abrasive (hardened `>= 0.4 mm` nozzle) & moisture-sensitive |

> **Support angle convention:** Bambu Studio and OrcaSlicer measure `support_threshold_angle` **from the horizontal build plate** (`0 deg` = flat horizontal ceiling, `30 deg` = `60 deg` overhang from vertical, `90 deg` = vertical wall). Lower threshold numbers generate fewer supports; Silk PLA and PETG need a higher threshold (`30 deg`) than Basic PLA (`25 deg`) because molten perimeters curl upward on steep overhangs.

---

## 2. Shell vs. Infill Composite Mechanics

An FDM cross-section is a **sandwich/hollow-box beam**, not a solid continuum:

1. **Perimeter wall loops dominate bending & torsion ($I$ and $J$):**
   For a section of width $b$ and depth $h$ printed with $N$ wall loops of line width $w \approx 1.05 \times d_{\text{nozzle}}$ (`0.42 mm` for a `0.4 mm` nozzle), shell thickness is $t = N \cdot w$:
   $$(EI)_{\text{eff}} = E_{\text{shell}} (I_{\text{outer}} - I_{\text{inner}}) + E_{\text{core}}(f) \, I_{\text{inner}}$$
   where sparse infill core stiffness follows cellular scaling $E_{\text{core}}(f) \approx E_{\text{solid}} (0.35 f + 0.65 f^2)$.
   At `15%` infill ($f = 0.15$), the core contributes `< 7%` of solid modulus while sitting near the neutral axis where bending stress is lowest. Increasing **wall loops (`2 -> 4`)** places dense material at the extreme fibers ($y = \pm h/2$), typically boosting bending rigidity by **`+35%` to `+75%`** for a fraction of the mass and time of high infill.
2. **Infill pattern choice:**
   - `grid` / `triangles`: nozzle crosses over already-laid lines on the same layer, causing mechanical ticks that can knock over tall skinny parts (`stability_ratio > 3.5`).
   - `gyroid` / `crosshatch`: non-crossing isotropic 3D paths — eliminates nozzle-strike knock-overs and provides uniform shear transfer across Z layers.
3. **Orientation & Z-peel:**
   Rotating a bracket or clip `90 deg` onto its side replaces $\sigma_Z$ with $\sigma_{XY}$ along the tension flange:
   - Basic PLA: `+100%` tensile failure load ($26 \to 52\text{ MPa}$), `+33%` stiffness.
   - Silk PLA: **`+183%`** tensile failure load ($12 \to 34\text{ MPa}$), `+45%` stiffness.

---

## 3. Bambu Studio CLI Two-Pass Reference

### CLI Invocation & Preset Flattening
- Headless slice command:
  ```bash
  BambuStudio --datadir <tmp> --outputdir <out> --debug 2 \
    --load-settings "<machine.json>;<process.json>" \
    --slice 0 --export-3mf sliced.3mf <input.3mf>
  ```
- Raw `.stl` / `.obj` inputs require `--arrange 1 --ensure-on-bed --load-filaments <filament.json>`.
- Bambu Studio's bundled system profiles (`Resources/profiles/BBL/{machine,process,filament}/*.json`) use `"inherits": "<parent>"` and `"include": ["<mixin>", ...]`. Passing an unresolved child JSON directly to `--load-settings` fails or drops inherited machine limits; `audit_print.py` recursively flattens the full chain into standalone temporary JSON files.

### Output Artifacts & Error Codes
- **`result.json`** (written in `--outputdir`):
  - `return_code`: `0` on success.
  - **`return_code == -101`** (or conflict error string): **Fatal gcode/support path collision** — most commonly triggered in Pass 2 when `enable_support="1"` expands `tree(auto)` trunks or brims into neighboring objects or excluded bed zones (`bed_exclude_area`). Fix by spacing objects `>= 15 mm` apart or splitting crowded plates.
  - `sliced_plates[*].warning_message`: human-readable slicer diagnostics, notably:
    - `It seems object <name> has floating regions.` — disconnected mesh island or unsupported downward apex starting in mid-air.
    - `It seems object <name> has floating cantilever.` — steep unsupported overhang step / bridge with unanchored end.
  - `sliced_plates[*].feature_type_times`: per-feature print seconds (`Overhang wall`, `Bridge`, `Brim`, `Support`, `Support interface`, `Outer wall`, `Sparse infill`, `Flush`, `Travel`). High `Overhang wall` (`> 30 s`) in Silk PLA predicts curled glossy edges even when `warning_message` is empty.
- **`Metadata/slice_info.config`** (inside exported `sliced.3mf`):
  - Per `<plate>`: `prediction` (seconds), `weight` (grams), `outside="true|false"` (plate boundary overhang), `support_used="true|false"`, `<filament used_g="..." used_for_support="..."/>`, and `<warning msg="..."/>` elements.
