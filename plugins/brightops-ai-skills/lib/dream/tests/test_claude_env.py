"""Directory resolution must not guess, and must not fail quietly."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from dream import claude_env


class SlugifyTest(unittest.TestCase):
    def test_path_separators_become_dashes(self):
        self.assertEqual(
            claude_env.slugify("/home/person/work/projects/thing"),
            "-home-person-work-projects-thing",
        )

    def test_dots_become_dashes(self):
        self.assertEqual(
            claude_env.slugify("/home/person/.hidden/workspace"),
            "-home-person--hidden-workspace",
        )

    def test_underscores_become_dashes(self):
        self.assertEqual(claude_env.slugify("/a/b_c"), "-a-b-c")

    def test_existing_dashes_survive(self):
        self.assertEqual(claude_env.slugify("/a/my-repo"), "-a-my-repo")


class ConfigDirTest(unittest.TestCase):
    def test_defaults_under_home(self):
        env = {"HOME": "/home/person"}
        self.assertEqual(claude_env.config_dir(env), Path("/home/person/.claude"))

    def test_honours_explicit_override(self):
        env = {"HOME": "/home/person", "CLAUDE_CONFIG_DIR": "/elsewhere/cfg"}
        self.assertEqual(claude_env.config_dir(env), Path("/elsewhere/cfg"))


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.cfg = self.home / ".claude"
        self.repo = self.tmp / "repo"
        (self.repo / ".claude").mkdir(parents=True)
        self.cfg.mkdir(parents=True)
        self.env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.cfg)}

    def tearDown(self):
        self._tmp.cleanup()

    def _write_settings(self, path: Path, payload: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_default_layout_used_when_nothing_configured(self):
        found = claude_env.resolve(self.repo, self.env)
        expected = self.cfg / "projects" / claude_env.slugify(found.project_root) / "memory"
        self.assertEqual(found.memory_dir, expected)
        self.assertEqual(found.memory_source, "default layout")

    def test_auto_memory_directory_setting_wins_over_default(self):
        custom = self.tmp / "custom-memory"
        custom.mkdir()
        self._write_settings(
            self.cfg / "settings.json", {"autoMemoryDirectory": str(custom)}
        )
        found = claude_env.resolve(self.repo, self.env)
        self.assertEqual(found.memory_dir, custom)
        self.assertIn("autoMemoryDirectory", found.memory_source)
        self.assertTrue(found.memory_exists)

    def test_local_scope_beats_user_scope(self):
        self._write_settings(
            self.cfg / "settings.json", {"autoMemoryDirectory": str(self.tmp / "from-user")}
        )
        self._write_settings(
            self.repo / ".claude" / "settings.local.json",
            {"autoMemoryDirectory": str(self.tmp / "from-local")},
        )
        found = claude_env.resolve(self.repo, self.env)
        self.assertEqual(found.memory_dir, self.tmp / "from-local")
        self.assertIn("local", found.memory_source)

    def test_project_scope_beats_user_scope(self):
        self._write_settings(
            self.cfg / "settings.json", {"autoMemoryDirectory": str(self.tmp / "from-user")}
        )
        self._write_settings(
            self.repo / ".claude" / "settings.json",
            {"autoMemoryDirectory": str(self.tmp / "from-project")},
        )
        found = claude_env.resolve(self.repo, self.env)
        self.assertEqual(found.memory_dir, self.tmp / "from-project")

    def test_tilde_in_setting_expands_to_home(self):
        self._write_settings(
            self.cfg / "settings.json", {"autoMemoryDirectory": "~/somewhere/mem"}
        )
        found = claude_env.resolve(self.repo, self.env)
        self.assertEqual(found.memory_dir, self.home / "somewhere/mem")

    def test_malformed_settings_file_does_not_crash_resolution(self):
        (self.cfg / "settings.json").write_text("{not json", encoding="utf-8")
        found = claude_env.resolve(self.repo, self.env)
        self.assertEqual(found.memory_source, "default layout")

    def test_project_dir_name_override_is_honoured(self):
        env = dict(self.env, CLAUDE_CODE_PROJECT_DIR_NAME="shared-project")
        found = claude_env.resolve(self.repo, env)
        self.assertEqual(found.project_dir, self.cfg / "projects" / "shared-project")

    def test_missing_memory_directory_is_reported_not_assumed_empty(self):
        found = claude_env.resolve(self.repo, self.env)
        self.assertFalse(found.memory_exists)


class WorktreeTest(unittest.TestCase):
    """What Claude Code 2.1.354 does in each layout, observed in a throwaway home."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.cfg = self.tmp / "home" / ".claude"
        self.env = {"HOME": str(self.tmp / "home"), "CLAUDE_CONFIG_DIR": str(self.cfg)}
        self.main = self.tmp / "main"
        self.linked = self.tmp / "linked"
        self._git(self.tmp, "init", "-q", str(self.main))
        self._git(self.main, "commit", "-q", "--allow-empty", "-m", "first")
        self._git(self.main, "worktree", "add", "-q", "-b", "linked", str(self.linked))

    def _git(self, where: Path, *arguments: str):
        who = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
        subprocess.run(
            ["git", "-C", str(where), *who, "-c", "core.hooksPath=/dev/null", *arguments],
            check=True,
            capture_output=True,
        )

    def _memory(self, named_after: Path) -> Path:
        return self.cfg / "projects" / claude_env.slugify(named_after) / "memory"

    def _local_setting(self, checkout: Path, name: str) -> Path:
        path = checkout / ".claude" / "settings.local.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"autoMemoryDirectory": str(self.tmp / name)}), encoding="utf-8")
        return self.tmp / name

    def test_linked_worktree_shares_the_main_checkouts_memory(self):
        inside = self.linked / "sub"
        inside.mkdir()
        for start in (self.main, self.linked, inside):
            found = claude_env.resolve(start, self.env)
            self.assertEqual(found.memory_dir, self._memory(self.main), start)

    def test_linked_worktree_keeps_its_own_transcripts(self):
        found = claude_env.resolve(self.linked, self.env)
        own = self.cfg / "projects" / claude_env.slugify(self.linked)
        self.assertEqual((found.project_root, found.transcripts_dir), (self.linked, own))

    def test_worktree_of_a_bare_repository_uses_the_repository_directory(self):
        bare, linked = self.tmp / "bare.git", self.tmp / "from-bare"
        self._git(self.tmp, "clone", "-q", "--bare", str(self.main), str(bare))
        self._git(bare, "worktree", "add", "-q", "-b", "other", str(linked))
        self.assertEqual(claude_env.resolve(linked, self.env).memory_dir, self._memory(bare))

    def test_separate_git_dir_that_is_not_a_worktree_uses_the_checkout(self):
        checkout = self.tmp / "checkout"
        self._git(
            self.tmp, "clone", "-q", "--separate-git-dir", str(self.tmp / "elsewhere"),
            str(self.main), str(checkout),
        )
        self.assertEqual(claude_env.resolve(checkout, self.env).memory_dir, self._memory(checkout))

    def test_local_setting_of_the_main_checkout_wins_in_a_worktree(self):
        own = self._local_setting(self.linked, "from-linked")
        self.assertEqual(claude_env.resolve(self.linked, self.env).memory_dir, own)
        shared = self._local_setting(self.main, "from-main")
        self.assertEqual(claude_env.resolve(self.linked, self.env).memory_dir, shared)

    def test_project_dir_name_override_is_honoured_in_a_worktree(self):
        env = dict(self.env, CLAUDE_CODE_PROJECT_DIR_NAME="shared-project")
        found = claude_env.resolve(self.linked, env)
        self.assertEqual(found.memory_dir, self.cfg / "projects" / "shared-project" / "memory")


if __name__ == "__main__":
    unittest.main()
