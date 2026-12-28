# Gemini Code Assist Review Style Guide

This repository (`brightopsai-plugins-official`) is a **public** Claude Code plugin marketplace shipping Markdown skill definitions (`SKILL.md` + `references/`), stdlib-only Python 3.12+ tooling and libraries, macOS/Linux Bash scripts, git hooks, and a React 19 + TypeScript + Vite dashboard (`marketplace-scout`).

Authoritative project docs live in [`CLAUDE.md`](../CLAUDE.md), [`CONTRIBUTING.md`](../CONTRIBUTING.md), and [`SECURITY.md`](../SECURITY.md). Enforce their contracts without duplicating linter noise.

## 1. Review Signal & What to Skip

- **Prioritize:** security & secret-handling boundaries, filesystem/symlink/TOCTOU safety, shell portability (`bash 3.2` on macOS + Linux), marketplace/manifest consistency, cache & version-pin invariants, error handling (fail-closed behavior), and sandboxed test coverage.
- **Skip formatting and lint nitpicks** already enforced in CI (`.github/workflows/ci.yml`):
  - ShellCheck (`shellcheck -x -P SCRIPTDIR` on tracked `*.sh` and `*.bash`).
  - ESLint 9, `typescript-eslint`, and `tsc -b` (`plugins/marketplace-scout/skills/marketplace-scout/assets/dashboard/`).
  - `claude plugin validate . --strict` and `python3 scripts/check-marketplace.py`.
  - Only flag lint/validation issues when a new script or path escapes CI discovery (for example, an unlinted shell helper or untracked file extension).

## 2. Security, Public-Repo Hygiene & Secret Boundaries (Critical)

- **No infrastructure identifiers or maintainer paths (`.gitleaks.toml`):**
  - Flag any literal maintainer home directory path, local workspace directory name, tailnet ID/hostname (`ts.net` domains) or Tailscale CGNAT address (`100.64/10`), home LAN IP (`192.168.1.x`), or bare AWS account ID in code, docs, or tests.
  - Require placeholders (`<workspace>`, `<project-root>`, `<tailnet-host>`, `<lan-host>`, `<aws-account-id>`). Real product/company names in ADRs and design rationale are fine; infrastructure identifiers are not.
- **Fake example credentials & `.gitleaks.toml` discipline:**
  - Example secrets must look unmistakably fake (e.g., `sk_test_REPLACE_ME`), never realistically shaped.
  - Flag any broad path allowlist added to `.gitleaks.toml` (only narrow rule-scoped `[rules.allowlist]` entries are acceptable). Because `.gitleaks.toml` allowlists `tests/fixtures/`, scrutinize new or edited files under `tests/fixtures/` for realistic secrets or PII.
- **Zero-trust secret handling:**
  - Secrets must never be printed, logged, echoed in error messages, or written into a git work tree.
  - `1password` and `t3-code` workflows must resolve secrets via `op run` or `op://` references (`t3_op_env_sync.py` must report file and line numbers on parse errors, never line contents).
  - `adversarial-review` changes must preserve its upload gate (`SECURITY.md`): read-only temp snapshot + `sha256` -> `scan-secrets.sh` (failing closed on exit `1` or `2`) -> explicit user confirmation bound to `(sha256, signed-in account, project ID)` -> byte and destination re-verification immediately before upload/paste.
- **Untrusted external input:**
  - Code parsing CLI output, environment files, or external JSON (e.g., `.claude/hooks/install-plugins.sh`, `t3_op_env_sync.py`, `collect.py`) must enforce strict types/shapes, bounded sizes, timeouts on external commands, and safe failure modes (fail closed for security gates; warn-and-no-op for optional session startup hooks).

## 3. Marketplace, Plugin & `SKILL.md` Conventions

- **Skill vs. plugin placement:**
  - Workflow/procedure skills belong in `plugins/brightops-ai-skills/skills/<category>/<skill>/SKILL.md`.
  - A standalone plugin under `plugins/<name>/` is warranted **only** for heavy external dependencies (a CLI, browser automation, or an MCP server).
  - *Known ADR decision (`docs/adr/0001-plugin-consolidation-scope.md`):* `agent-teams` is slated for deprecation and removal, not consolidation into `brightops-ai-skills`.
- **Categorized skill registration:**
  - Claude Code auto-discovers only top-level `skills/<skill>/SKILL.md`. Every nested `skills/<category>/<skill>` path **must** be listed in `plugins/<name>/.claude-plugin/plugin.json` `skills` array, and every listed path must resolve to an existing `SKILL.md`.
- **Single version pin & release sync:**
  - `plugins/<name>/.claude-plugin/plugin.json` `version` is the sole version pin (the Claude plugin cache is version-keyed; edits without a version bump will not ship on `/plugin update`).
  - `.claude-plugin/marketplace.json` entries **must omit** `version`.
  - Any functional change under `plugins/<name>/` must bump `plugin.json` `version`, add an entry in `plugins/<name>/CHANGELOG.md`, and keep the root `README.md` plugin table version in sync (plus root `CHANGELOG.md` for marketplace-wide changes).
- **Persistent state location:**
  - Never write user or runtime data inside a plugin directory (version bumps orphan it). Always use `${CLAUDE_PLUGIN_DATA}`.
- **`SKILL.md` authoring rules & intentional exceptions:**
  - Body uses imperative form, stays under ~2,000 words, and avoids duplicating content placed in `references/`.
  - Frontmatter `description` matches invocation mode: third-person trigger phrases when model-invocable; single short picker line when `disable-model-invocation: true`.
  - **Do NOT flag `dream` (`plugins/brightops-ai-skills/skills/memory/dream/SKILL.md`):** it intentionally omits `disable-model-invocation` and keeps trigger phrases because setting that flag breaks scheduled runs in Claude Code v2.1.196+.
  - **Enforce the portability of `blast-radius-audit` (`plugins/brightops-ai-skills/skills/safety/`), `agent-ready` and `past-bug-checks` (`plugins/brightops-ai-skills/skills/quality/`):** each `SKILL.md` intentionally uses only standard Agent Skills frontmatter (`name`, `description`, `compatibility`) and avoids Claude-only frontmatter keys, tool names, or `${CLAUDE_*}` variables so its folder works across agents. Flag regressions that introduce Claude-specific coupling.

## 4. Shell, Python & Dashboard Implementation Idioms

- **Bash portability & defensive filesystem mutations:**
  - Shell scripts outside Linux-only CI steps must run cleanly on both **macOS Bash 3.2** and Linux. Flag Bash 4+ features (`declare -A`, `mapfile`/`readarray`, `${var,,}`, `|&`, `&>>`) and non-portable GNU-only flags (`mv -T`, `sed -i` without backup arg, `readlink -f` where macOS 12- compatibility matters unless verified) without a portable fallback (`realpath` / `python3`, `sha256sum` / `shasum -a 256`).
  - Destructive or mutating scripts (`evict-plugin-cache.sh`, `ensure-dashboard.sh`, `install-hooks.sh`) must validate slug/SemVer/path shapes strictly, refuse symlinks on managed path segments (`[[ -L ... ]]`), stage builds/writes in sibling `mktemp -d` directories on the same filesystem, preserve compare-and-swap / lock rollback guarantees, and treat any non-empty `DRY_RUN != 0` as dry-run.
- **Python 3.12+ (stdlib-only):**
  - Python packages and scripts in this repo have **zero third-party runtime/test dependencies**. Flag third-party imports unless explicitly justified by a packaging change.
  - Specify `encoding="utf-8"` on file I/O, bound directory walks (`SKIP_DIRS`), and avoid leaking real environment state across process boundaries.
- **`marketplace-scout` dashboard (`assets/dashboard/`):**
  - Dependencies install via `npm ci --ignore-scripts`. If `package.json` or `package-lock.json` changes:
    1. Root manifest and lockfile dependencies must match, resolving only from `https://registry.npmjs.org/` with `sha512-` integrity hashes.
    2. `zod` and its declared caret floor must stay `>= 4.6.6` as a single deduplicated copy (`GHSA-mrhx-c7xc-m3w5`).
    3. **Append** (never delete or overwrite historical entries) the new `sha256` digest to `SHIPPED_PACKAGE_JSON` / `SHIPPED_PACKAGE_LOCK` in `ensure-dashboard.sh`, and ensure scaffolds from earlier releases still build (`tsc -b && vite build`).

## 5. Test Coverage & Mandatory Sandbox Guard

- **Temp-directory sandbox guard (`scripts/test-support/`):**
  - Every test suite must load the sandbox guard so tests refuse to run if `HOME`, `CLAUDE_CONFIG_DIR`, `CLAUDE_PLUGIN_DATA`, or `SPAWN_*` resolve outside a temp directory.
  - Every `.bats` file must start `setup()` (and `setup_file()`, if present) with `load '.../scripts/test-support/sandbox-guard'`.
  - Every Python `tests/` directory must install `sandbox_guard.py` from `__init__.py` with the exact `parents[N]` depth, and tests must be invoked via `python3 -m unittest discover` (running `python3 path/to/test_x.py` bypasses `__init__.py`).
  - Flag tests that pass unvalidated child environments (`subprocess.run(..., env=...)` or `VAR=/real/path cmd`) that bypass the guard, or scripts introducing new user-data path environment variables without registering them in **both** `sandbox_guard.py` and `sandbox-guard.bash`.
- **Regression & contract tests:**
  - Expect unit/bats tests alongside logic, parser, hook, or security fixes.
  - Changes to `.claude/settings.json` `permissions.deny` tripwires must update `scripts/tests/test_agent_settings.py`.
  - New or renamed cases under `plugins/brightops-ai-skills/evals/cases/` must keep `evals/README.md` synchronized (`evals/check-index.sh`).
