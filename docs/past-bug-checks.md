# What past bugs were caught by

In December 2026 every past bug of this repository was listed (283, from fix
commits, issues and review comments) and grouped by cause. For each large group
one check was added that would have caught it. A bug counts as caught only
when the check was seen failing on the code before the fix, or with the old bug
put back.

| | Bugs | Caught |
|---|---|---|
| Until November 2026, used to design the checks | 231 | 57 by the new checks, 3 by checks CI had already |
| December 2026, set aside and read only when the checks were finished | 52 | 1 |

The second row is the honest forecast. Most of December's bugs were wrong
geometry and strength results in a new plugin and faults in how two web pages
behave. No check here is about those.

## Causes and the check that covers them

All checks run in CI and in `verify.py gates`.

| Cause | Check | Run it alone |
|---|---|---|
| A value was printed as if it were a name | `test_blast_radius_leak_matrix.py`: every place a value can stand, crossed with every awkward spelling | `cd plugins/brightops-ai-skills && python3 -m unittest tests.test_blast_radius_leak_matrix` |
| A setting was found in a comment, a script or another block, or missed in another legal form | `test_blast_radius_structure_matrix.py`: each setting in every legal form and every look-alike place | the same with `tests.test_blast_radius_structure_matrix` |
| A script went on after a failed program, left half its work, followed a link out of its folder, or printed a folder name that forged a message | `scripts/tests/test_script_contract.py`: every shipped script with each program it calls missing or failing, in oddly named and linked folders | `python3 -m unittest discover -s scripts/tests -t scripts -p test_script_contract.py` |
| A skill told an agent to print a secret, hid a failed read, ran unpinned code, named a tool or skill it may not use, or was described wrongly | `scripts/tests/test_skill_text.py`: rules for the commands in Markdown, shellcheck included | the same with `-p test_skill_text.py` |
| The CSV sample, its description and its reader disagreed | `test_csv_schema.py` | `cd plugins/marketplace-scout && python3 -m unittest tests.test_csv_schema` |
| The dashboard kept rows it should drop, read an error page as data, or had controls without a name | `scripts/check-dashboard.mjs`: build, lint with warnings as errors, and small tests | `node scripts/check-dashboard.mjs` |
| An assertion in a bats file could not fail | shellcheck SC2314 and SC2315 on bats files | see the Shellcheck step in `ci.yml` |

A new shell script needs a row in `SCENARIOS` of `test_script_contract.py`, or
one in `NOT_COVERED` with the reason. A new file format in the collector needs a
row in `PLACES` of the leak matrix.

## Causes no check covers

| Cause | Why |
|---|---|
| When a skill asks, scans or sends (10 bugs) | The order of steps in prose. Only a review or an eval sees it. |
| What a terminal shows and when it is ready (8) | Each fault was a new screen of another program. The bats specs hold the known ones. |
| Which option combinations a script accepts (14) | Each is a decision, not a pattern. |
| Permission rules that match too much or too little (7) | `test_agent_settings.py` lists the known forms; the next form is unknown. |
| Test sandbox gaps (6) | `test_sandbox_guard.py` holds the known ones. |
| Facts in documentation (6) | Nothing to compare the sentence with. |
| Two writers at the same moment (4 of 5) | Needs a fault at an exact instant; a general test would be flaky. |
| Geometry, strength and slicer results (about 20) | Needs worked examples per formula, in the plugin's own tests. |
| Layout, focus and key handling in the web pages (about 15) | Needs a browser. `verify.py use` checks the known ones. |
