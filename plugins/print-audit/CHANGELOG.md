# Changelog

All notable changes to this plugin are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-12-06

### Added

- Initial `0.1.0` release of `print-audit` with the cross-harness `print-audit`
  skill:
  - `scripts/audit_print.py`: PEP 723 CLI engine supporting `.3mf`, `.stl`,
    `.obj`, and STL directories, two-pass Bambu Studio / OrcaSlicer headless
    probing (`result.json`, `slice_info.config`, `rc=-101` plate collision
    detection), `0.2 mm` Z-slice floating-island and cantilever forensics,
    narrow-slot and thin-wall checks, candidate orientation ranking, multi-part
    split-plane proposals, FDM anisotropic statics + expected `%` delta tables,
    `--compare` Before/After diffs, and `--export-html` offline reports.
  - `viewer/` + `scripts/serve_report.py`: 100% offline Three.js r160 3D
    engineering workbench (`OrbitControls` + `STLLoader`) with overhang
    heatmaps, clickable `(x, y, z)` fly-to pins, synced Before/After viewports,
    ghost overlay mode, interactive exploded split-plane preview, and "What-If"
    fix plan export (`selected_fixes.json`).
  - `references/dfm-redesign-patterns.md` and
    `references/materials-and-statics.md`.
