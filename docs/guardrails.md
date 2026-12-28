# Guardrails

`permissions.deny` in [`.claude/settings.json`](../.claude/settings.json) holds
tripwires for a Claude Code session opened here. A deny rule refuses a command
by its text, so it catches the usual spelling and nothing more. It is not a
security boundary, and other agents do not read the file. The second column
names the control that holds each rule when the tripwire is stepped around.

| Rule | What holds it | What the tripwire refuses | Do this instead |
|---|---|---|---|
| No push to `main` | A repository ruleset on `main` (with `pull_request` bypass reserved to the Repository Admin role for control-plane changes only): every change lands by pull request, all review threads must be resolved, and both `Packaging gates` and `Gemini review gate` (pinned to the dedicated private gate GitHub App, running from `main` via the `main`-locked `gemini-gate` environment) must pass first; nobody, administrators included, can push directly to `main`, force-push it or delete it. First-time contributors are held by GitHub's `first_time_contributors` workflow approval policy and Gemini reviews only when a maintainer comments `/gemini review` from their own account, once per head commit (`Gemini review gate` is red until then, and never asks itself because Gemini does not answer bot accounts); clean non-control-plane same-repo PRs turn mergeable automatically, while control-plane edits (`.github/**`, `.gemini/**`, gate scripts, hooks) fail the gate check so a Repository Admin must confirm merge deliberately (checked 2026-12-07) | `git push` and `git -C <dir> push` with `main` as its own word, first or after a remote; `git push` with `<src>:main`; `git push` with `refs/heads/main` as its own word, first or after a remote, or straight after a `:`; `git push` with `+refs/heads/main` as its own word; `git push` with `--all` or `--mirror` | `git push -u origin <branch>`, then `gh pr create` |
| No force push | The same ruleset refuses a force push to `main` and its deletion, for administrators too. Nothing holds other branches | `git push` with `--force` or `-f` as its own word | `git push --force-with-lease origin <branch>`, on your own branch only |
| No commit that skips the secret scan | The pre-commit hook scans what is staged. CI scans the files in the tree of every pull request and of `main`, not history: what a skipped hook let through is caught before merge only if it is still in the tree | `--no-verify` anywhere after `git commit` or `git -C <dir> commit`; `-n` as its own word after `git commit` | Fix what the hook flagged, then `git commit` |
| No agent started with a permission-bypass flag | Nothing else | `claude` with `dangerously-skip-permissions` or `bypassPermissions` in its arguments; `codex` with `--yolo` or `--dangerously-bypass-approvals-and-sandbox`; `gemini` with `yolo` anywhere (`--yolo`, `--approval-mode=yolo`) or `-y` as its own word | Start it in its default permission mode |
| No printing the environment or a token | Nothing else | `env` alone, `env -0`, `env --null`; `printenv` with or without a name; `gh auth token`; `gh auth status` with `--show-token` anywhere, or `-t` as its own word | `[ -n "${VAR:-}" ]` tests one variable; `gh auth status`; `env VAR=value command` still runs |
| No reading files that hold real environment values | Nothing else | Read, Edit, Write and `cat`-style commands, at any depth, on `.env`, `.env.local`, `.env.*.local`, `.env.development`, `.env.production`, `.env.staging`, `.env.test`, `.env.dev`, `.env.prod` | Keep key names with fake values in `.env.example`, `.env.sample` or `.env.template`, which stay readable and writable |
| No send, share or delete through a connector | Nothing else | Under any account suffix (observed 2026-11-22): Gmail send, reply, forward, trash, delete draft, delete label; Slack send and schedule message; Google Drive share, trash, request access; Google Calendar create, update, delete, respond | Use the draft tool, or hand the text to the user |

Known misses, none of them matched:

- Any of the above inside `bash -c` or `sh -c`, from a script, or by another
  agent. A command run by path (`/usr/bin/git push origin main`) was refused
  when tried on Claude Code 2.1.330, but the permissions documentation says
  such a command is not matched, so do not count on it.
- Pushes: a bare `git push` from a local `main`; `+main`; `git -c <key>=<value>
  push`; `git -C <dir> push` with a refspec, `--all`, `--mirror` or a force
  flag.
- Short flags joined to others: `git push -fu`, `git commit -nm`,
  `gh auth status -at`. Also `git -C <dir> commit -n`.
- Environment: `env -u NAME`, `export -p`, `set`, and any program that reads
  its own environment.
- Environment files under other names (`.env.qa`, `.envrc`), and any program
  that opens the file itself.
- Connectors other than the four named; Slack canvases and reactions.

Known false positives: a commit message that contains `--no-verify`, or `-n`
as its own word, is refused; write the message to a file and use
`git commit -F <file>`. A ref whose name contains `--all` or `--mirror` cannot
be pushed by that name. `git push main <branch>` is refused when `main` is a
remote or a directory named `main`, not a branch.

`scripts/tests/test_agent_settings.py` holds every form above as a command:
what is refused, what must stay runnable, the known misses and the known
false positives. Each was also put to the real matcher (Claude Code 2.1.330).

The SessionStart hook runs for a new session only (the `startup` matcher), not
on resume, `/clear` or compaction. The registered command finds it through
`CLAUDE_PROJECT_DIR`; when that is unset, in the directory the session
started in; failing that, at the root of the checkout around that directory.
The starting directory comes before the checkout root on purpose: Claude Code
reads `.claude/settings.json` from the directory a session starts in, so the
settings that registered the command are the ones beside that hook.

It installs `mattpocock-skills` only when `claude plugin list --json` succeeds,
is a well-formed listing, and shows no install that applies to this project.
The listing is untrusted input, read by a Python program inside the hook
file: strict JSON (no `NaN`, no duplicate keys, bounded size and nesting), and
in every row each field the CLI is known to emit must have its shape when it
is there; fields the hook does not know are left alone. If the listing fails,
does not answer within 20 seconds, or any row is malformed, the hook warns
and installs nothing. It never updates an installed copy and prints the installed version
to stderr. A plugin it installs loads in the next session, or after
`/reload-plugins`.

The plugin cannot be pinned: `claude plugin install` takes no version
(Claude Code 2.1.330), and a commit `ref` is refused for a reserved
marketplace name such as `claude-plugins-official`. That marketplace
auto-updates by default, so `.claude/settings.json` sets `"autoUpdate": false`
on its entry. That holds for sessions that read this file after the folder is
trusted. A session in another project on the same machine can still update the
shared on-disk copy, and this repo then loads the new version; the version line
on stderr is how that shows. Update on purpose with
`claude plugin update mattpocock-skills@claude-plugins-official`.

[`.github/CODEOWNERS`](../.github/CODEOWNERS) names the reviewer for every path.
A code-owner review is required only if branch protection asks for it, which
is a repository setting that is off today (checked 2026-11-22).
