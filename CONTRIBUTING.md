# Contributing

This file is the human checklist for changing this marketplace. The root
[README](README.md) is the user catalog (install, plugin table).
Vulnerability reporting is in [SECURITY.md](SECURITY.md).

## Skill vs plugin

Put BrightOps AI workflow skills in the existing `brightops-ai-skills`
plugin, not a new plugin each. One author-branded plugin holding many
skills is the pattern used by comparable collections, and it means a user
installs once.

Add the skill under a category subdirectory:

`plugins/brightops-ai-skills/skills/<category>/<skill>/SKILL.md`

A separate plugin is warranted only for a tool integration with heavy
external dependencies — a CLI, browser automation, an MCP server — not for
a skill that is mostly a procedure.

### Adding a plugin

1. Create `plugins/<name>/.claude-plugin/plugin.json` with name, version,
   description, and author (plus the Discover fields the marketplace check
   requires: `displayName`, `homepage`, `repository`, `license`, `keywords`).
2. Create `plugins/<name>/skills/<skill>/SKILL.md` with YAML frontmatter
   (`name` and `description` required).
3. Add optional `references/`, `scripts/`, `assets/` under the skill.
4. Add `plugins/<name>/README.md` with `## Overview`, `## Install`,
   `## Skills`, `## Prerequisites`, `## Data`, `## Update`, `## Uninstall`.
5. Register the plugin in `.claude-plugin/marketplace.json` (no `version`
   on the entry — `plugin.json` is the pin).
6. Add a row to the root README plugin table and a Plugin Details pointer
   at `plugins/<name>/README.md`.

## Skill conventions

- SKILL.md frontmatter `description` depends on how the skill is invoked:
  - Model-invocable (no `disable-model-invocation`): third person carrying trigger phrases — "This
    skill should be used when the user asks to..." The trigger list exists to drive model matching.
  - User-invoked (`disable-model-invocation: true`): a single short line. The model cannot invoke
    the skill, so the description is only a picker label and a trigger list is dead weight.
  - **Exception — a skill meant to run on a schedule must not set the flag.**
    `disable-model-invocation` also prevents a scheduled task from firing the skill (Claude Code
    v2.1.196+), so a scheduled routine would fire and do nothing, reporting no error. `dream` is
    the case in this repo: it is person-driven but omits the flag and carries a trigger-phrase
    description deliberately. Do not "correct" it to match the other skills.
  - **Exception — `blast-radius-audit`, `agent-ready`, `past-bug-checks` and `print-audit` are
    model-invocable and portable on purpose.**
    They are meant to be run by any agent, including spawned and delegated ones, and to work
    when their skill folders are copied or symlinked into another agent's skills directory.
    Their frontmatter therefore carries only Agent Skills standard fields (`name`, `description`,
    `compatibility`): no `disable-model-invocation`, `argument-hint` or other Claude
    Code-only keys, and their bodies name no Claude-specific tool or `${CLAUDE_*}`
    variable.
- SKILL.md body uses imperative form, not second person
- Keep SKILL.md under ~2,000 words; move detailed content to references/
- No duplication between SKILL.md body and reference files
- Never store user data inside a plugin directory; it is orphaned by the next
  version bump. Use `${CLAUDE_PLUGIN_DATA}`, which survives updates (but is
  removed when the plugin is uninstalled from all scopes)

## Categorised skills and the `skills` array

Default discovery only finds skills at the top level of `skills/`. A skill
in a category subdirectory must be listed in that plugin's
`plugins/<name>/.claude-plugin/plugin.json` `skills` array. An omitted
nested skill installs, validates, and loads with no error — and offers
nothing (verified 2026-09-05 on Claude Code 2.1.261; top-level skills stay
auto-discovered alongside the array). `scripts/check-marketplace.py` fails on
that omission.

List paths relative to the plugin root, for example:

```json
"skills": [
  "./skills/prompting/improve-prompt",
  "./skills/memory/dream"
]
```

Check the array against the directories in both directions: every nested
`SKILL.md` is listed, and every listed path has a `SKILL.md`.

## Version pin and changelog

`plugin.json` `version` is the sole pin. Bumping it is what `/plugin update`
reads. In the same change:

- Add an entry to `plugins/<name>/CHANGELOG.md`.
- A marketplace-level change (added or removed plugin, install command,
  shared tooling) also gets an entry in the root `CHANGELOG.md`.

Do not put `version` on the marketplace entry. The root README plugin table
is a checked mirror of `plugin.json`; a stale marketplace copy is silent
pin drift, not a second source of truth.

## Reloading and the version-keyed cache

After editing an installed checkout, run `/reload-plugins` in Claude Code.

The plugin cache is version-keyed under
`~/.claude/plugins/cache/brightopsai-plugins-official/<name>/<version>/`.
Edits to files without a version bump are never picked up. After bumping
`plugin.json`, remove the old version directory with the eviction script.
Preview first, then run it for real:

```bash
scripts/evict-plugin-cache.sh --dry-run <name> <old-version>
scripts/evict-plugin-cache.sh <name> <old-version>
```

The script refuses an empty or malformed plugin name or version and any
target that does not resolve to that one directory inside the marketplace
cache of the config directory. A `plugins`, `cache`, marketplace, plugin or
version directory that is a symlink is refused; each is tested directly. On a
case-insensitive filesystem the capitalization of those names is not compared,
so a cache created as `Plugins/Cache` is still the cache. The dry run prints
the path and how many entries are beneath it. It honours `CLAUDE_CONFIG_DIR`.
Do not hand-write an `rm -rf` on the cache instead.

If a change still does not appear, look in that cache tree before debugging
the manifest.

## Secret-scanning hook

This repository is public. Git does not clone hooks. Once per clone, from
the repository root:

```bash
./scripts/install-hooks.sh
```

That points `core.hooksPath` at `.githooks/` so the gitleaks scan runs on
`git commit` (`pre-commit`) and on merge commits (`pre-merge-commit`). The
script is safe to re-run: when the hooks are already active it writes
nothing. Its rule:

- **It asks git what is in effect:** every `core.hooksPath` value, in order,
  with its scope and the file it comes from, as git evaluates it in that
  worktree (includes and their conditions included). The last one wins.
- **It writes** `core.hooksPath=.githooks` to the repository config
  (`.git/config`) when nothing sets the key, or when `--force` was given and
  the winner is written in `.git/config` itself or comes from the global or
  system config. It may add the owner's exec bit to the hook files.
- **It refuses, before changing anything,** when `core.hooksPath` is already
  set to something else, an empty value included, and `--force` was not
  given; when `--force` was given but the winner comes from a worktree's own
  config, the command line, the environment or a file `.git/config` includes;
  when git is too old to say where the winner comes from (before 2.26); when
  a hook file is missing; in a bare repository; and when `.git/config` is a
  symlink.
- **The write is a swap under git's config lock.** The new file replaces
  `.git/config` only if `.git/config` is still, byte for byte, what the
  script read. If the hooks are then not active, the same swap puts the old
  bytes back, only if the file is still what the script wrote. File modes
  are changed last and put back the same way.
- **Exit 0 means active; any other exit means as it was,** with one exception
  the script cannot prevent and always reports: if another process changed
  `.git/config` or took its lock after the write and before the undo, the
  file is left alone, and the message says what was left and the command
  that removes it.

It reports the hooks as active only when both hook files exist and are
executable and the hooks directory git itself reports
(`git rev-parse --git-path hooks`) is `.githooks`. It ignores `GIT_CONFIG`,
which only `git config` reads and which would otherwise let it report a
directory git does not use. It needs `cp`, `mv`, `rm` and `cmp` beside git.

The hooks fail closed: if `gitleaks` is not on `PATH` they block the commit
and print how to install it (`brew install gitleaks` on macOS; on Linux the
pinned release CI uses, verified by checksum). A scan that cannot complete
(for example a missing or malformed `.gitleaks.toml`) also blocks, and is
reported as a failed scan, not as a finding. A human who accepts the risk
can set `ALLOW_UNSCANNED_PUBLIC_COMMIT=1` for one commit; it applies only
when the scanner is missing and never overrides a finding or a failed scan.
Agents must not set it, and nobody should reach for `--no-verify`.

A new Claude Code session opened in the clone runs the same script, from
the SessionStart hook `.claude/hooks/install-plugins.sh` (registered for
the `startup` source, so not on resume, `/clear` or compaction). That hook
also installs the `mattpocock-skills` plugin, only when
`claude plugin list --json` shows it is missing. The listing is read as
untrusted input by a Python program inside the hook file; if it fails, does
not answer within 20 seconds, is not strict JSON, or has a row that is not
shaped like the CLI's output, the hook warns and installs nothing. It never updates an installed copy and prints
the installed version to stderr. A plugin it installs loads in the next
session, or after `/reload-plugins`. The plugin cannot be pinned, so
`.claude/settings.json` turns off auto-update for its marketplace; what
that does and does not prevent is in [docs/guardrails.md](docs/guardrails.md).
Update on purpose with
`claude plugin update mattpocock-skills@claude-plugins-official`.

Assume a commit made by `git rebase`, `git cherry-pick` or `git revert` was not
scanned locally. Git runs `pre-commit` for only some of them. With git 2.56.1
it runs for `git cherry-pick --continue` and `git revert --continue` after a
conflict, for a commit an interactive rebase stops to `reword`, and for a
merge a `--rebase-merges` rebase re-creates with `merge -c`. It does not run
for a clean cherry-pick or revert, for a rebase's picks, `squash` and
`fixup`, for `git rebase --continue`, or for `merge -C`.

CI (`.github/workflows/ci.yml`) does not make up for a commit the hook did
not see. It runs `gitleaks detect --no-git`, which scans the files in the
tree it checks out, not history: the tree of each pull request and of `main`
after a push. It catches a value that is still in those files, and does not
catch one that a commit added and a later commit removed. Identifier and credential rules are in
[`.gitleaks.toml`](.gitleaks.toml) and [SECURITY.md](SECURITY.md).
Never write a literal maintainer home or workspace path; use
`<workspace>`, `<project-root>`. Example credentials must look fake
(`sk_test_REPLACE_ME`).

## Tests

The test harness refuses to run outside a temp directory. The rule "never
write into the real `~/.claude` or the real plugin data directory" is held by
the sandbox guard in `scripts/test-support/`, not by each test remembering an
override.

### The sandbox guard

Every bats file loads `sandbox-guard.bash` as the first line of `setup()`
(and of `setup_file()` when it has one), and every Python tests package
installs `sandbox_guard.py` from its `__init__.py`, so the guard runs before
any test. Importing any `tests` package therefore changes the whole process:
it rewrites `os.environ` and wraps `unittest.TestCase.run`. The guard:

- replaces `HOME` with a fresh directory under the temp directory;
- gives `CLAUDE_CONFIG_DIR`, `CLAUDE_PLUGIN_DATA`, `SPAWN_SESSIONS_DIR`,
  `SPAWN_PROJECTS_DIR` and `SPAWN_CONFIG_FILE` a default beside it when they
  are unset, so a test that forgets one lands in the sandbox;
- refuses to run when one of them is exported and is not a clean absolute
  path that resolves under a temp directory, or is no longer set and under
  one when a test starts:

```
WARNING: CLAUDE_PLUGIN_DATA is unset; this test would WRITE into the real plugin data directory. Refusing.
```

- refuses a `CLAUDE_CODE_PROJECT_DIR_NAME` that is a path (a slash, a
  backslash, `..` or `.`) and leaves a plain or unset one alone: the dream
  library joins that name onto the config directory as written.

"Clean" means no control character and no relative or `~` form: a value is
taken as written, never expanded. "A temp directory" is `TMPDIR` (which must
exist), `/tmp`, and on macOS the per-user directory `mktemp -d` uses. A
`TMPDIR` elsewhere under the home directory is fine. One that contains the
home directory, or is or is inside `~/.claude`, is refused, because a path
under it proves nothing.

The safe command is the documented one below, run with none of those
variables exported. If a shell exports one (a non-default
`CLAUDE_CONFIG_DIR`, for example), unset it for the run:

```bash
env -u CLAUDE_CONFIG_DIR -u CLAUDE_PLUGIN_DATA <the test command>
```

A value that already resolves under the temp directory is kept, which is how
CI passes its own `CLAUDE_CONFIG_DIR`.

When adding tests:

- A new bats file starts `setup()` with
  `load '../../../scripts/test-support/sandbox-guard'` (adjust the `../` to
  reach the repository root). A `setup_file()` starts with the same line.
- A new Python test directory copies `__init__.py` from an existing one and
  fixes the `parents[N]` depth.
- A script that reads a new path variable gets that variable added to both
  guard files.

`scripts/tests/test_sandbox_guard.py` fails when a bats file or a Python
test directory does not load the guard, and runs each suite against a decoy
path to prove it refuses.

What the guard does not catch:

- A test that hands a child process its own environment (`env=` in Python,
  a `NAME=value command` prefix in bats). That value is not checked.
- A bats spec that points a guarded variable at a real path after the guard
  loaded. `claude_sandbox_assert` re-runs the check.
- A Python test that points a guarded variable at a real path and restores it
  before returning. The check runs before each test, not during one.
- A Python test file run by path (`python3 tests/test_x.py`), which skips the
  package `__init__.py`. Run it through `unittest discover` or as a module.
- `CLAUDE_PLUGIN_ROOT`, which the scripts only read from.
- Anything the code under test reads without going through one of these
  variables. `lib/dream/claude_env.py` reads the repository's own
  `.claude/settings.json` and `.claude/settings.local.json` and the
  managed-policy settings file; an environment guard cannot redirect those.

### dream (Python unittest, stdlib only)

```bash
cd plugins/brightops-ai-skills/lib && python3 -m unittest discover -s dream/tests -t .
```

### spawn-session (bats)

`--unit` is the pure specs: no multiplexer binary required. The full run
drives a private tmux server and needs `tmux`, `bats`, and `shellcheck`.
`tests/run.sh` also shellchecks the plugin's shell files.

```bash
plugins/brightops-ai-skills/tests/run.sh --unit
plugins/brightops-ai-skills/tests/run.sh
```

### blast-radius-audit and past-bug-checks scripts (Python unittest, stdlib only)

The tests of `past_bugs.py` build throwaway repositories with invented fixes.
The rest is about the collector. It builds a throwaway repository and a
throwaway home directory with planted hazards, then asserts the leads and that no planted secret reaches the
output. It never reads the real home directory. It also asserts the split
between the two parts: every lead belongs to one, the parts add up to the
whole, and a one-part run touches nothing that belongs to the other. Both
need `git`.

```bash
cd plugins/brightops-ai-skills && python3 -m unittest discover -s tests -t .
```

### print-audit (Python unittest, stdlib + optional geometry stack)

Tests the 3D geometry, Bambu Studio CLI integration helpers, statics engine,
and loopback viewer security checks in temporary directories. Runs with
stdlib-only `python3` (the CI gate) and optionally with `trimesh`/`shapely`/
`numpy`/`scipy` via `uv run`:

```bash
# Standard library only (CI gate)
cd plugins/print-audit && python3 -m unittest discover -s tests -t .

# With optional geometry stack via uv
cd plugins/print-audit && uv run python3 -m unittest discover -s tests -t .
```

### Repository tooling (`scripts/tests`)

When touching `scripts/check-marketplace.py` or its fixtures,
`scripts/gemini_gate.py`, `.gemini/`, the hooks in `.githooks/`,
`scripts/install-hooks.sh`, `scripts/evict-plugin-cache.sh`,
`scripts/test-support/`, `.gitignore`, `.claude/settings.json`,
`.claude/hooks/install-plugins.sh`, or `.github/workflows/`. Also when
adding a bats file or a Python test directory anywhere in the repository:
the sandbox guard specs check that it loads the guard, and run the bats
half only when `bats` is on `PATH`. The hook and installer specs work in a
throwaway repository and the eviction specs run in a temp
`CLAUDE_CONFIG_DIR`:

```bash
python3 -m unittest discover -s scripts/tests -t scripts
```

`test_script_contract.py` and `test_skill_text.py` need `shellcheck` and take
about a minute. A new shell script needs a row in the first one's `SCENARIOS`,
or one in `NOT_COVERED` with the reason.

### marketplace-scout dashboard (Node 22 or later)

Builds, lints and tests the dashboard in a temporary copy, with the packages
its lockfile pins:

```bash
node scripts/check-dashboard.mjs
```

Which cause of past bugs each check covers:
[docs/past-bug-checks.md](docs/past-bug-checks.md).

### Evals (manual)

Behavioural evals for `improve-prompt` cost tokens and are not a CI or
pre-commit gate. Run them when changing that skill's `SKILL.md` or
`references/`:

```bash
plugins/brightops-ai-skills/evals/run.sh
```

When adding or renaming a case under `evals/cases/`, run
`plugins/brightops-ai-skills/evals/check-index.sh` so the table in
`evals/README.md` matches disk. CI runs that index check; it does not
run `evals/run.sh`.

## Packaging gates

The packaging gate is `.github/workflows/ci.yml`. It runs on pull
requests and pushes to `main`: plugin validate, the marketplace
consistency check, unit tests, shellcheck, the dashboard check, a gitleaks
tree scan, and eval index completeness. Behavioural evals (`evals/run.sh`) stay manual.

A repository ruleset makes `Packaging gates` and `Gemini review gate`
required on `main`, and requires every review conversation to be resolved.
A pull request cannot merge until both checks have passed on its head
commit and all review threads are resolved; nobody, administrators
included, can push to `main` directly, force-push it or delete it.
(`Gemini review gate` runs from `main` through
`.github/workflows/gemini-gate.yml` under a dedicated private GitHub App
locked to the `main`-only `gemini-gate` environment: `.gemini/config.yaml`
disables automatic `pull_request_opened` webhooks so first-time external
contributors require human review first under GitHub's
`first_time_contributors` policy. A maintainer comments `/gemini review`
from their own account once per head commit; the gate stays red until
Gemini has reviewed that commit, and never asks itself because Gemini does
not answer bot accounts. Clean non-control-plane
same-repo PRs pass automatically once all Gemini threads are resolved;
control-plane or unignored binary diffs fail the gate check so a
Repository Admin must confirm merge deliberately via ruleset bypass.)

Run the same commands locally from the repository root before opening a
pull request that touches a plugin manifest, the marketplace registry, the
README plugin table, a plugin `README.md`, or that adds a skill — and when
in doubt:

```bash
python3 scripts/check-marketplace.py
claude plugin validate . --strict
```

`claude plugin validate` needs no login; `CLAUDE_CONFIG_DIR` may be an
empty temp directory.

## Pull-request checklist

- [ ] Skill vs plugin: workflow skills landed in `brightops-ai-skills` under
      a category directory; a new plugin only for a heavy tool integration
- [ ] Every categorised skill path is in the plugin manifest `skills` array
- [ ] `plugin.json` version bumped (sole pin) and `plugins/<name>/CHANGELOG.md`
      updated in the same change; marketplace-level notes in the root
      `CHANGELOG.md`; no `version` on the marketplace entry
- [ ] Root README plugin table matches `plugin.json` versions; new plugins
      have a plugin `README.md` with the required headings
- [ ] `./scripts/install-hooks.sh` has been run in this clone
- [ ] `python3 scripts/check-marketplace.py` and
      `claude plugin validate . --strict` pass
- [ ] dream unittest and `plugins/brightops-ai-skills/tests/run.sh --unit`
      pass; full bats when the change needs the live tmux specs
- [ ] `blast-radius-audit` collector unittest passes when that skill's
      `scripts/` changed; any new output path is covered by the leak test.
      The same command covers the script of `past-bug-checks`
- [ ] `python3 -m unittest discover -s scripts/tests -t scripts` when the
      marketplace checker, a hook in `.githooks/`, a `scripts/*.sh` file,
      `.claude/settings.json` or `.claude/hooks/install-plugins.sh` changed
- [ ] `evals/run.sh` when `improve-prompt` changed (manual); eval index
      check when cases changed
- [ ] User data is not stored in the plugin tree (`${CLAUDE_PLUGIN_DATA}`
      instead); no maintainer home/workspace paths; example secrets are fake
