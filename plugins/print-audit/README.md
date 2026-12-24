# print-audit

## Overview

Audit 3D print models (`.3mf`, `.stl`, `.obj`, or STL directories) for FDM
printability, Bambu Studio two-pass slicer warnings, mid-air floating islands,
overhangs, bed stability, and anisotropic structural statics. Generates ranked
slicer, material, orientation, CAD, and snap-together split recommendations with
quantified expected `%` deltas, plus a 100% offline Three.js interactive 3D
viewer (standalone `.html` export or localhost server with Before/After synced
viewports and exploded split-plane preview).

## Install

### Claude Code

Add this marketplace if it is not already configured, then install the plugin
inside Claude Code:

```
/plugin marketplace add brightops-ai/brightopsai-plugins-official
/plugin install print-audit@brightopsai-plugins-official
```

### Antigravity, Cursor, Codex, and other Agent Skills harnesses

The skill folder under `skills/print-audit/` follows the portable Agent Skills
standard with zero harness-specific variables. Symlink or copy it into your
agent's skills directory from a clone at `<workspace>/brightopsai-plugins-official`:

```bash
# Project-scoped (.agents/skills, .cursor/skills, or .claude/skills)
mkdir -p <project-root>/.agents/skills
ln -s <workspace>/brightopsai-plugins-official/plugins/print-audit/skills/print-audit \
  <project-root>/.agents/skills/print-audit
```

## Skills

| Invoke | What it does |
|--------|----------------|
| `/print-audit:print-audit` | Run two-pass Bambu Studio CLI probing, 0.2 mm Z-slice geometry forensics, and FDM anisotropic statics; present `%` delta fix tables, interactive 3D viewer reports, and `--compare` Before/After diffs. |

The skill is model-invocable across Claude Code and any Agent Skills-compatible
harness.

## Prerequisites

- `python3` (`3.11+`).
- [`uv`](https://docs.astral.sh/uv/) (recommended) so `uv run` resolves the
  PEP 723 inline dependencies (`trimesh`, `shapely`, `numpy`, `scipy`)
  automatically in an isolated cache; a standard-library geometry fallback is
  also built in.
- **Optional:** [Bambu Studio](https://bambulab.com/en/download/studio) (or
  OrcaSlicer) installed locally for live Pass 1 / Pass 2 headless slicing,
  filament/time prediction, and `rc=-101` support-collision detection. Without
  a slicer binary, `audit_print.py` sets `slicer_available: false` and runs full
  geometry and statics analysis cleanly.

## Data

This plugin does not write persistent state under `${CLAUDE_PLUGIN_DATA}`.
`audit_print.py` uses ephemeral system temporary directories for headless
slicer passes and writes report bundles (`audit.json`, `meshes/*.stl`,
`selected_fixes.json`) or standalone `.html` files only to paths explicitly
passed via `--out-dir` or `--export-html`.

## Update

`/plugin update` reads the version from this plugin's `plugin.json`. A file-only
edit with no version bump is not picked up — the plugin cache is version-keyed.
See [CHANGELOG.md](CHANGELOG.md).

## Uninstall

Uninstalling this plugin from every Claude Code scope removes
`${CLAUDE_PLUGIN_DATA}`, which holds nothing. If symlinked into another agent
harness (`.agents/skills/print-audit` or `.cursor/skills/print-audit`), remove
that symlink or copied folder and delete any exported report directories you no
longer need.
