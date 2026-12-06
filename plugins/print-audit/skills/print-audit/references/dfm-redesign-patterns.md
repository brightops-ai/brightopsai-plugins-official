# FDM Redesign & Multi-Part Joinery Patterns

Concrete geometry recipes for eliminating supports, preventing Z-layer fractures, and decomposing complex 3D models into flat-printable snap-together assemblies. All tolerances assume a calibrated `0.4 mm` nozzle at `0.20 mm` layer height unless scaled for nozzle width.

---

## 1. Multi-Part Splitting & Self-Aligning Seams

Splitting one unprintable part into two or more bodies that each rest on a dead-flat cut face eliminates external support scars, lowers Z height, and lets each piece orient its XY perimeters along its own load axis.

### Horizontal Beltline Split
- **When to use:** Models with floating undersides, wheel arches, deep recessed bases, or spherical/organic lower halves (vehicles, enclosures, figurines, pods).
- **Cut placement:** Choose the widest horizontal contour (`Z = z_belt`) or immediately below an interior ceiling overhang. Flip the lower half `180 deg` so both upper and lower halves print cut-face-down on the bed.
- **Stepped alignment rim (lip & groove):**
  - Outer wall thickness required: `>= 3.0 mm`.
  - Lip height: `1.6 - 2.0 mm`; lip radial thickness: `1.2 mm` (>= 2 perimeter loops).
  - **Radial XY clearance:** `0.20 mm` per side (`0.40 mm` diametral) for effortless slip-alignment; `0.12 mm` per side for light friction hold.
  - **Axial Z clearance:** `0.20 mm` gap above the lip tip so the outer cosmetic seam closes tight before the internal lip bottoms out.
  - Lead-in chamfer: `0.5 mm x 45 deg` on the top edge of the male lip.

### Longitudinal Clamshell Split (`X` or `Y` Symmetry Plane)
- **When to use:** Long cantilevers, tubular ducts, handles, or brackets with overhangs on both top and bottom.
- **Orientation:** Print left and right shells cut-face-down on the bed so continuous XY perimeters run the full length of arches, hooks, and hinge loops.

---

## 2. Printed Joinery & Fastener-Free Connectors

### Cantilever Snap-Clips
- **Mechanics:** Maximum bending strain at the root of a constant-thickness rectangular cantilever snap beam of thickness $t$, length $L$, and deflection (undercut) $y$ is:
  $$\varepsilon_{\max} = 1.5 \frac{t \cdot y}{L^2} \le 0.7 \varepsilon_y$$
  Tapering thickness from $t$ at the root to $0.5 t$ at the hook tip lowers peak root strain by ~38% ($1.5 \to 0.93$).
- **Standard `0.4 mm` nozzle dimensions:**
  - **PETG (`yield_strain = 4.2%`):** `L = 7.0 mm`, `t = 1.6 mm`, width `b = 5.0 mm`, undercut `y = 0.75 mm` ($\varepsilon \approx 2.4\%$, repeatable multi-cycle snap).
  - **Basic PLA (`yield_strain = 2.2%`):** `L = 9.0 mm`, `t = 1.4 mm`, width `b = 5.0 mm`, undercut `y = 0.55 mm` ($\varepsilon \approx 1.4\%$, one-shot assembly).
  - **Silk PLA:** Avoid Z-oriented snap beams altogether; print separate horizontal XY clips (`PETG` or `Basic PLA`) that slot into pockets on both halves.
- **Orientation rule:** Always orient the snap arm's deflection plane in **XY** (printed flat on its side) so continuous perimeter filaments bend in tension rather than peeling Z layers apart.
- **Insertion & retention angles:** `25 - 30 deg` ramp for smooth push-in; `45 deg` return shoulder for removable covers or `80 - 90 deg` for permanent lock, with a `>= 1.5 mm` root fillet.

### Octagonal / D-Shaft Alignment & Press Pins
- **Why octagonal or flat-bottom D-shaft:** Circular pins printed horizontally sag at the crown and elephant-foot at the bed; printing an **octagonal** or **flat-sided D-pin** horizontally on the bed yields maximum XY shear strength (`+80%` to `+120%` vs vertical Z pins) and crisp dimensional accuracy.
- **Clearance table (nominal hole minus pin across flats):**
  - **Permanent press/interference fit:** `0.10 - 0.12 mm` (PLA), `0.08 - 0.10 mm` (PETG).
  - **Snug removable friction fit:** `0.15 - 0.18 mm`.
  - **Free slip / alignment dowel:** `0.22 - 0.28 mm`.
  - **Print-in-place rotating hinge / axle:** `0.35 - 0.45 mm` radial (`0.40 mm` Z gap with `45 deg` conical capture cones instead of flat horizontal washers).
- **Minimum pin proportions:** Diameter `>= 3.2 mm` (`>= 4.0 mm` preferred), engagement depth `1.5x - 2.0x` diameter per side, `0.6 mm x 45 deg` tip chamfers, and an air-relief groove along press-fit blind holes.

### Sliding Dovetail Keys
- **Profile:** `15 - 20 deg` dovetail flank angle (`60 - 75 deg` from horizontal easily prints support-free in both vertical and horizontal orientations), neck width `>= 4.0 mm`, depth `2.5 - 3.5 mm`.
- **Clearance:** `0.20 mm` offset on both flanks and `0.25 mm` on the bottom face; add `R >= 0.6 mm` corner relief fillets at inner sharp corners to prevent seam/corner bulge binding.

### Drop-In Color & Functional Inserts
- **When to use:** Multi-color badges, lightbars, wheel aero discs, contrasting trim, or TPU grip pads without hundreds of AMS filament purge swaps.
- **Pocket clearance:** `0.18 - 0.22 mm` per side in XY, `0.15 mm` depth recess, plus a `0.4 mm` first-layer elephant-foot chamfer around both the pocket rim and insert base.

---

## 3. Support-Free Single-Body CAD Modifications

### `45 deg` Underside Support-Free Chamfers & Corbels
- Replace `90 deg` horizontal step-outs, floating hinge bosses, and wall-mounted plinths with a `45 deg` (up to `50 deg` for Basic PLA, `<= 40 deg` for Silk PLA) bevel leading seamlessly back into the main body wall.
- Zero support waste, zero removal scars, and doubles as a structural compression gusset.

### `45 deg` Crown Teardrop Holes & Wheel Arches
- Horizontal circular holes `> 6 mm` in diameter flatten or droop at the top `30 deg` arc (`< 30 deg` from horizontal).
- Crown the top of horizontal bores and wheel openings with a tangent `45 deg` rooftop apex (`R / cos(45 deg) = 1.414 R` center-to-apex height). A shaft still registers cleanly against the true `270 deg` lower cylindrical arc.

### Vaulted / Gabled Interior Ceilings
- Large hollow cavities (vehicle cabins, enclosures) with flat horizontal roofs (`0 deg` from horizontal) either bridge poorly over long spans (`> 25 mm`) or trap internal supports.
- Pitch the interior ceiling upward at `40 - 45 deg` from the side walls into a pointed Gothic arch or stepped corbel ceiling; the exterior top surface stays completely unchanged.

### Sacrificial Single-Layer Bridge Membranes (`0.20 mm`)
- Counterbored screw holes printed upside-down (wide counterbore below, narrow shaft bore above) create a mid-air circular ring overhang that droops into space.
- Either bridge in **two stages** (bridge the counterbore into a rectangular slot width `= d_shaft`, then next layer cross-bridge `90 deg` into a square, then resume the circle), OR place a solid `0.20 mm` (`1 x layer_height`) sacrificial diaphragm across the counterbore ceiling that punches out cleanly with the screw or a hex key.

### Root Fillets & Rib Gussets at Structural Necks
- Sharp `90 deg` step-downs concentrate bending stress ($K_t \approx 2.0 - 2.5$) right on a single Z-layer seam.
- Add `R = 2.0 - 4.0 mm` fillets (or `2.0 mm` thick `45 deg` triangular gusset ribs) across every bracket root, screw standoff, and mirror/door stalk. On undersides facing the bed, use a **`45 deg` chamfer transitioning into a vertical tangent fillet** ("chamfer-fillet") so the root reinforcement itself never creates a low-angle overhang (`< 25 deg` from horizontal) right at the bed.

### Breakaway Stability Fins for Tall Narrow Parts
- When `stability_ratio = height / sqrt(bed_area) > 4.0` (e.g., vertical doors, blades, thin panels) and an `8 mm` brim alone still wobbles near the top:
- Add `0.8 mm` thick triangular buttress fins alongside the narrow axis, separated from the part wall by a `0.15 mm` score groove (or `0.8 mm` perforated tabs every `12 mm` in Z) so they snap off cleanly with a hobby blade after printing.
