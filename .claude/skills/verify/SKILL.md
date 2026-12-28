---
name: verify
description: Proves that a change to this plugin marketplace really works - runs every CI gate locally, installs all plugins in a throwaway Claude Code, uses the programs and web pages they ship, and saves screenshots to look at. This skill should be used before calling a change in this repository done, before opening or updating a pull request, and when asked to verify, test or check a plugin, skill, script, dashboard or viewer here.
---

# Verify the marketplace

Two commands, both on a throwaway copy of the working tree, uncommitted files included. Run them from
the repository root on macOS. They cost no model tokens.

```bash
python3 .claude/skills/verify/verify.py gates   # what CI runs, about 75 s
python3 .claude/skills/verify/verify.py use     # the installed plugins in use, about 60 s
```

Each prints one line per check and ends with `PASS: nothing new is wrong` (exit 0) or `FAIL:` and the
names (exit 1). Logs and screenshots go to `.playwright-cli/verify/`, which git ignores. The first run
on a machine also downloads packages, to `verify-marketplace-downloads` in the temp folder, and takes a
few minutes. Give both a 10-minute limit.

Needed on `PATH`: `claude`, `git`, `gitleaks`, `node`, `npm`, `uv`, `playwright-cli`. A missing one is
named, exit 2.

## Safety

This repository is public, and the machine is a person's own. The script enforces the following with a
macOS sandbox around every process except the browser. Keep to it in anything run by hand as well.

- Never touch the real Claude configuration. Every `claude` command gets a throwaway
  `CLAUDE_CONFIG_DIR` and `HOME`. `use` compares fingerprints of the real plugins, marketplaces and
  settings before and after, ignoring only a marketplace's `lastUpdated`, which any session rewrites, and names
  the entry that changed without its contents. Another session can change them too: if that check fails,
  find out who did before going on. The names are private: keep them out of the pull request.
- Never read real transcripts or memory. `dream`, `improve-memory` and `session-analysis` read them by
  default, so give them invented ones.
- Never use a plugin on a real service or app: no `op`, no Facebook Marketplace, no notifications, no
  restart of T3 Code, no slicer app, no scheduled task, no session launched by `spawn-session`.
- Checks get no key from the caller's environment, cannot read the home folder and reach only this
  machine. Only the download of packages has network, and it runs no code of this repository.
- The script itself is not sandboxed. It follows a path that a program printed only through
  `run.inside()`, which refuses anything outside the throwaway folder. Keep to that in new checks.
- Do not run `docker`. Give `tmux` its own socket (`tmux -L <name>`), never the default server.
- Stop only processes this run started. The script records them and does so itself, also after a
  failure or Ctrl-C.
- Quote no home-directory path, private name, e-mail or token in a commit, pull request or issue.
  Never bypass the gitleaks hooks or set `ALLOW_UNSCANNED_PUBLIC_COMMIT`.

## What to run

| Changed | Run |
|---|---|
| Documentation outside a skill | `gates` |
| `SKILL.md`, `references/`, `plugin.json`, `marketplace.json`, README | `gates`, `use` |
| A script or library in a plugin, or `scripts/` | `gates`, `use`, and the changed path by hand (below) |
| marketplace-scout `assets/dashboard/`, print-audit `viewer/` | `gates`, `use`, and look at the screenshots |
| The prompt of `improve-prompt` | `gates`, `use`, and offer an eval (below) |
| `ci.yml` or this skill | both, and see "Keep it honest" |

When in doubt, run both. They may run at the same time: 2 to 4 minutes in all, longer when the machine is busy.

## 1. `gates`

Reads the steps out of `.github/workflows/ci.yml` and runs each one as written, several at once, each in
its own copy. A step added to CI is therefore run here too. A step it cannot run fails instead of being
skipped. Expected: ten steps `ok`, with about 990 tests, 7 of them skipped.

Different from CI, on purpose: bats runs six specs at a time; the gitleaks on `PATH` is used rather than
a downloaded Linux one; macOS has bash 3.2, so `mapfile` is supplied. That bash also ignores a
failing `[[ ]]` in the middle of a bats test, so such a failure shows only in CI. The versions in use are printed
next to CI's. When a step passes here and fails in CI, compare those first.

## 2. `use`

| Line | What it proves |
|---|---|
| isolation | the sandbox really refuses the home folder, other temp files, apps and the network |
| download | the locked packages of the dashboard and print-audit arrive; the rest runs without network |
| install | the README's own commands install every plugin, with the version in its `plugin.json` |
| skills | Claude Code offers exactly the skills in the repo and delivers each one whole; files they name exist |
| secret scan, document snapshot | adversarial-review blocks a planted key and notices an edited document |
| dream | finds Claude Code's memory folder, digests invented sessions, repairs and restores a memory |
| blast-radius collector | reports planted hazards and prints no password |
| past bugs | sets the newest fix aside without its title, refuses an unfilled list, counts the two groups apart |
| spawn-session plan | dry run only: right command, trust read, unsafe calls refused |
| t3 reference sync, t3 restart | on an invented settings file; restart is a dry run with stand-in apps |
| cache eviction | refuses bad and linked targets, then deletes one version |
| print-audit | volume, overhang, floating island and neck match hand-worked values, with and without its packages |
| dashboard | scaffolds as the skill does, keeps a user's edit, builds, lints, serves |
| pages | the dashboard and the viewer used as a person would |

`skills` runs real Claude Code sessions against a stand-in for the API on this machine. It shows what
the model would receive, not what it would answer.

`pages` fails on a wrong value, a console error, a failed request, any request to the outside, a control
that is cut off or covered, text that cannot be told from its background, and a 3D view that does not
react. The dashboard's Google Fonts requests are expected: they are refused and counted.

## 3. Look at the screenshots

A visual fault can pass every check. Open the pictures of the page that changed:

| Files | Should show |
|---|---|
| `dashboard.png`, `-dark` | two profit cards, a strip of sums, filters left, cards in columns with a gap between them; one picture, else a box icon |
| `dashboard-table`, `-flips`, `-analytics` | aligned columns; grade bars of 1, 1, 2, 2, 1, 1 |
| `dashboard-table-focus` | a ring round the Price header, inside its cell |
| `dashboard-details` | a panel on the right over a blurred page |
| `dashboard-390*`, `dashboard-320*` | one column, nothing cut off except the scrolling tables and search tabs; `-list` shows cards |
| `dashboard-844-list` | a phone on its side: filters left, one column of cards |
| `viewer.png`, `viewer-file` | a blue table on one leg and a small block in mid-air with a red pin |
| `viewer-bottom` | red underside, cyan foot |
| `viewer-split` | upper part lifted off a translucent cut plane |
| `viewer-compare`, `-ghost` | the block in mid-air before, standing on the bed after; one view with red lines |
| `viewer-plan` | two fixes chosen, prompt box, green message |

For a visual change, compare with the base commit as well: `git worktree add --detach <temp folder>
origin/main`, run `use` there, open the same files side by side, and remove the worktree. If the base
does not have this skill, copy `.claude/skills/verify` into it.

## Trying something by hand

`verify.py use --keep` leaves the pages and the browser running and prints their addresses. Drive the
browser with the `playwright-cli` skill and the session name it prints, then run `verify.py stop`.

For a changed script, run the changed path with an input that would have failed before. Add the check to
`programs.py` if it is worth keeping, with an expected value worked out by hand. For a page, add it to
`pages.js`.

## Known failures

Lines starting with `known:` were there before and do not fail the run. The list is `KNOWN` in
`verify.py`, empty today. `GONE` means one was fixed: remove the entry in the same change and make the check strict.
Never add an entry for something your own change caused.

## Evals

`gates` checks only that every eval case is listed. The evals ask a real model, cost tokens and need the
person's own Claude login, which the throwaway configuration does not have. So they are not part of
either command, and copying a login into it is not allowed. When the wording of `improve-prompt`
changed, tell the person which cases matter and let them decide:

```bash
plugins/brightops-ai-skills/evals/run.sh <case>
```

## Not covered

- What a model does with a skill: whether it picks the right one and follows it.
- 1Password, Facebook Marketplace scraping, notifications, a real T3 Code restart, a real
  `spawn-session` launch, agent teams, the slicer behind print-audit.
- The bats specs tagged `live`, which need tmux. CI leaves them out too. With tmux installed, see
  CONTRIBUTING.md (Tests).
- Linux, Safari, Firefox, and a phone other than by screen size and touch.
- The viewer at phone width.
- Pull request rules on GitHub (`gemini-gate`), beyond their unit tests.

## Keep it honest

- After a change to this skill, plant a fault in a throwaway clone and see it caught. A check that has
  never failed proves nothing.
- `pages.js` knows sums that follow from the invented listings in `programs.py`. Change them together.
- `playwright-cli run-code` exits 0 even when the script throws. The verdict is the text it returns.
- Claude Code reads a marketplace added as a plain folder directly from that folder, not from its cache.
  `use` therefore installs through git, as users do.
- Never turn a check off, or widen its limits, to get a pass.

## Report

Say which commands ran and their last line, what was tried by hand, which screenshots were looked at and
what they showed, every `NEW` and `known:` line that touches the change, and what was not covered.
