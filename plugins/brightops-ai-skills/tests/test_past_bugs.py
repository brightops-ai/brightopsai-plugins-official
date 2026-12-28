"""Unit tests for the script of the past-bug-checks skill.

Expected values are worked out from the invented repository each test builds.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "skills/quality/past-bug-checks/scripts/past_bugs.py"
DAY = 86400
START = 1767225600  # 2026-01-01T00:00:00Z


class Case(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo = self.root / "repo"
        self.ledger = self.root / "ledger.jsonl"
        self.days = 0

    def git(self, *args: str, cwd: Path | None = None, **env: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(cwd or self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            capture_output=True, text=True, env={**os.environ, **env}, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def init(self, *messages: str, branch: str = "main") -> None:
        self.repo.mkdir()
        self.git("init", "-q", "-b", branch)
        for message in messages:
            self.commit(message)

    def commit(self, message: str, when: int | None = None) -> None:
        date = f"{START + self.days * DAY if when is None else when} +0000"
        self.days += 1
        self.git("commit", "-q", "--allow-empty", "-m", message, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)

    def run_script(self, *args: object, code: int = 0) -> str:
        done = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        return done.stdout + done.stderr

    def list(self, *args: object, code: int = 0) -> str:
        return self.run_script("list", "--repo", self.repo, "--out", self.ledger, *args, code=code)

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").split("\n") if line]


class TestList(Case):
    def test_newest_fifth_is_set_aside_without_a_title(self) -> None:
        self.init(*(f"fix: secret title {n}" for n in range(10)))
        text = self.list()
        head, *rows = self.rows()
        self.assertEqual(head, {"cutoff": "2026-01-09T00:00:00Z", "listed": {"design": 8, "set aside": 2}})
        self.assertEqual([r["group"] for r in rows], ["design"] * 8 + ["set aside"] * 2)
        self.assertEqual([r.get("title") for r in rows[-3:]], ["fix: secret title 7", None, None])
        self.assertNotIn("secret title", text)
        self.assertNotIn("secret title 8", self.ledger.read_text(encoding="utf-8"))
        self.assertIn("Cut-off: 2026-01-09T00:00:00Z", text)

    def test_the_printed_commit_does_not_have_the_set_aside_fixes(self) -> None:
        self.init(*(f"fix: n{n}" for n in range(5)))
        commit = next(line for line in self.list().split("\n") if "git worktree add" in line).split()[-1]
        self.assertEqual(self.git("log", "--format=%s", commit).split("\n")[:-1], [f"fix: n{n}" for n in (3, 2, 1, 0)])

    def test_a_set_aside_fix_inside_the_copy_is_said(self) -> None:
        self.init()
        for day in (1, 2, 3, 90, 4, 5):
            self.commit(f"fix: day {day}", when=START + day * DAY)
        text = self.list()
        self.assertIn("this copy has 1 set-aside fix(es) in it", text)
        self.assertNotIn("day 90", text)

    def test_dates_in_order_give_no_warning(self) -> None:
        self.init(*(f"fix: n{n}" for n in range(50)))
        self.assertNotIn("Warning", self.list())

    def test_same_second_stays_on_one_side(self) -> None:
        self.init("fix: a", "fix: b")
        for name in "cdefgh":
            self.commit(f"fix: {name}", when=START + 9 * DAY)
        self.list()
        self.assertEqual(self.rows()[0]["listed"], {"design": 2, "set aside": 6})

    def test_what_counts_as_a_likely_fix(self) -> None:
        self.init(
            "fix: one", "Hotfix two", "Revert \"three\"", "bugfix four", "Crash in five", "regression six",
            "Tidy seven\n\nFixes #7", "add fixtures", "debug output", "prefix names", "Add ten\n\nCloses #10",
        )  # fmt: skip
        self.list("--match", "ninth")
        titles = [r["title"] for r in self.rows()[1:] if r["group"] == "design"]
        self.assertEqual(titles, ["fix: one", "Hotfix two", 'Revert "three"', "bugfix four", "Crash in five", "regression six"])
        self.assertEqual(self.rows()[0]["listed"], {"design": 6, "set aside": 1})

    def test_other_languages_need_match(self) -> None:
        self.init("修复 登录", "Fehler behoben", "新功能")
        self.assertIn("--match", self.list(code=2))
        self.assertFalse(self.ledger.exists())
        self.list("--match", "修复|behoben")
        self.assertEqual(self.rows()[1]["title"], "修复 登录")
        self.assertEqual(len(self.rows()), 3)

    def test_a_bad_match_is_refused(self) -> None:
        self.init("fix: a")
        self.assertIn("not a valid regular expression", self.list("--match", "(", code=2))

    def test_titles_cannot_forge_lines(self) -> None:
        self.init("fix: a\x1b[2J\u2028{\"id\": \"forged\"}\u202e\x85b", "fix: c", "fix: d")
        self.list()
        self.assertEqual(self.rows()[1]["title"], 'fix: a [2J {"id": "forged"} b')
        self.assertEqual(len(self.ledger.read_text(encoding="utf-8").splitlines()), 4)

    def test_merges_are_not_bugs_and_the_branch_name_does_not_matter(self) -> None:
        self.init("start", branch="trunk")
        self.git("checkout", "-q", "-b", "side")
        self.commit("fix: on the side")
        self.git("checkout", "-q", "trunk")
        self.git("merge", "-q", "--no-ff", "-m", "Merge fix branch", "side")
        self.assertIn("- 1 merge commits", self.list())
        self.assertEqual(len(self.rows()), 2)

    def test_shallow_clone_is_said(self) -> None:
        self.init("fix: a", "fix: b", "fix: c")
        self.git("clone", "-q", "--depth", "2", self.repo.as_uri(), str(self.root / "shallow"), cwd=self.root)
        self.assertNotIn("shallow", self.list())
        self.repo, self.ledger = self.root / "shallow", self.root / "second.jsonl"
        self.assertIn("this is a shallow clone", self.list())
        self.assertEqual(len(self.rows()), 3)

    def test_nothing_to_read(self) -> None:
        self.init()
        self.assertIn("no commits yet", self.list(code=2))
        self.commit("start")
        self.assertIn("none of 1 commits looks like a fix", self.list(code=2))
        self.assertIn("git:", self.run_script("list", "--repo", self.root, "--out", self.ledger, code=2))

    def test_one_fix_leaves_nothing_to_design_from(self) -> None:
        self.init("fix: a")
        self.assertIn("none is left to design from", self.list())

    def test_a_git_that_hangs_is_given_up(self) -> None:
        spec = importlib.util.spec_from_file_location("past_bugs", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        (self.root / "git").write_text("#!/bin/sh\nexec sleep 20\n", encoding="utf-8")
        (self.root / "git").chmod(0o755)
        module.GIT_SECONDS = 0.2
        with mock.patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"}):
            with self.assertRaisesRegex(module.Refused, "git log took over"):
                module.git(self.root, "log")

    def test_the_repository_is_not_changed(self) -> None:
        self.init("fix: a", "fix: b")
        inside = {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        self.list()
        self.assertEqual({p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}, inside)

    def test_where_the_ledger_may_go(self) -> None:
        self.init("fix: a", "fix: b")
        self.ledger.write_text("mine", encoding="utf-8")
        self.assertIn("exists already", self.list(code=2))
        self.assertEqual(self.ledger.read_text(encoding="utf-8"), "mine")
        link = self.root / "link"
        link.symlink_to(self.repo)
        for path in (self.repo / "l", link / "l", self.repo / ".git" / "l", self.root / "none" / "l"):
            with self.subTest(path=path):
                self.ledger = path
                self.list(code=2)
                self.assertFalse(path.exists())
        (self.repo / ".gitignore").write_text("*.jsonl\n", encoding="utf-8")
        self.ledger = self.repo / "l.jsonl"
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.root / "other")}):
            self.list()


class TestTally(Case):
    def setUp(self) -> None:
        super().setUp()
        self.init(*(f"fix: {n}" for n in range(20)))
        self.list()
        self.head, *self.filled = self.rows()
        for row in self.filled:
            row.update(cause="c", outcome="not caught")

    def tally(self, *args: str, code: int = 0) -> str:
        self.ledger.write_text("\n".join(json.dumps(row) for row in [self.head, *self.filled]), encoding="utf-8")
        return self.run_script("tally", self.ledger, *args, code=code)

    def test_two_groups_and_no_sum(self) -> None:
        for row in self.filled[:3] + self.filled[-1:]:
            row.update(outcome="caught", check="lint", proof="old code")
        self.filled[3].update(outcome="judged", check="lint")
        self.filled[4].update(outcome="left out", why="typo")
        lines = self.tally().split("\n")
        self.assertEqual(
            lines[:2],
            [
                "Bugs the checks were designed from: 3 of 15 caught and proven (20 %); 1 judged, not run; 11 not caught; 1 left out",
                "Bugs set aside, the forecast: 1 of 4 caught and proven (25 %); 0 judged, not run; 3 not caught; 0 left out",
            ],
        )
        self.assertIn("give the counts, not the percentage", lines[2])
        self.assertNotIn("4 of 19", "\n".join(lines))

    def test_small_shares_are_not_rounded_away(self) -> None:
        for n in range(200):
            self.filled.append({**self.filled[0], "id": f"issue {n}"})
        self.filled[0].update(outcome="caught", check="lint", proof="put back")
        self.assertIn("1 of 216 caught and proven (under 1 %)", self.tally())

    def test_refused_rows(self) -> None:
        good = dict(self.filled[0])
        for change, message in (
            ({"outcome": ""}, "not filled in"),
            ({"outcome": "Caught it"}, "not filled in"),
            ({"outcome": "caught", "proof": "old code"}, "caught without a check"),
            ({"outcome": "caught", "check": "lint"}, "caught without a proof"),
            ({"outcome": "caught", "check": "lint", "proof": "yes"}, "caught without a proof"),
            ({"outcome": "caught", "check": True, "proof": "old code"}, "caught without a check"),
            ({"outcome": "judged"}, "judged without a check"),
            ({"outcome": "left out"}, "left out without a why"),
            ({"cause": "\u200b"}, "no cause"),
            ({"date": "soon"}, "the date is missing"),
            ({"date": None}, "the date is missing"),
            ({"date": "2026-01-30"}, 'by its date the group is "set aside"'),
            ({"group": "set aside"}, 'by its date the group is "design"'),
            ({"id": ""}, "no id"),
            ({"id": self.filled[1]["id"]}, "listed twice"),
        ):
            with self.subTest(change=change):
                self.filled[0] = {**good, **change}
                text = self.tally(code=2)
                self.assertIn(message, text)
                self.assertNotIn("caught and proven", text)

    def test_deleting_a_listed_bug_is_refused(self) -> None:
        gone = self.filled.pop(0)
        self.assertIn('rows are gone from "design"', self.tally(code=2))
        self.filled.append({**gone, "id": "issue 5"})
        self.assertIn('rows are gone from "design"', self.tally(code=2))

    def test_counts_written_as_text_still_count(self) -> None:
        self.head["listed"] = {"design": "16", "set aside": "4"}
        self.assertIn("0 of 16", self.tally())
        self.filled.pop(0)
        self.assertIn('rows are gone from "design"', self.tally(code=2))

    def test_before_the_set_aside_bugs_are_scored(self) -> None:
        for row in self.filled[-4:]:
            row.update(cause="", outcome="")
        self.tally(code=2)
        text = self.tally("--design-only")
        self.assertIn("0 of 16", text)
        self.assertIn("there is no forecast yet", text)
        self.assertNotIn("Bugs set aside", text)

    def test_a_broken_ledger_is_refused(self) -> None:
        for text in ("", "[]", "{}", "not json", '{"cutoff": 5, "listed": {}}', "[" * 100000, '{"cutoff": "2026-01-01"}\n[]'):
            with self.subTest(text=text[:40]):
                self.ledger.write_text(text, encoding="utf-8")
                self.assertIn("past_bugs:", self.run_script("tally", self.ledger, code=2))
        self.assertIn("cannot read", self.run_script("tally", self.root / "none", code=2))
