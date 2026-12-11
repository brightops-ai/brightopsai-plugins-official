"""Contract and unit tests for the Gemini Code Assist review & approval gate."""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import gemini_gate as gate

ROOT = Path(__file__).resolve().parents[2]
TRIGGER_WORKFLOW = ROOT / ".github" / "workflows" / "gemini-review-trigger.yml"
GATE_WORKFLOW = ROOT / ".github" / "workflows" / "gemini-gate.yml"
GEMINI_CONFIG = ROOT / ".gemini" / "config.yaml"

GATE_APP_BOT_ID = 999000111
SPOOF_HUMAN_USER_ID = 200291788  # Real GitHub `User` with login `gemini-code-assist`
HEAD_SHA = "a" * 40
OLD_SHA = "b" * 40
BASE_SHA = "c" * 40

CLEAN_GEMINI_BODY = (
    "## Code Review\n\n"
    "This pull request updates plugin skill helpers. "
    "I have no feedback to provide as there are no review comments."
)


def _make_ctx(**overrides: Any) -> gate.PullRequestContext:
    defaults: dict[str, Any] = {
        "number": 42,
        "state": "open",
        "draft": False,
        "head_sha": HEAD_SHA,
        "base_sha": BASE_SHA,
        "head_repo_full_name": "brightops-ai/brightopsai-plugins-official",
        "base_repo_full_name": "brightops-ai/brightopsai-plugins-official",
        "author_login": "danielcbright",
        "author_permission": "admin",
        "author_type": "User",
        "author_association": "OWNER",
        "author_has_prior_merged_pr": True,
        "review_requested_for_head": True,
        "review_request_age_seconds": 60,
        "files": (
            gate.ChangedFile(
                filename="plugins/t3-code/README.md",
                status="modified",
                changes=4,
                has_patch=True,
            ),
        ),
        "files_truncated": False,
        "reviews": (
            gate.ReviewRecord(
                review_id=1001,
                user_id=gate.GEMINI_BOT_ID,
                user_type="Bot",
                state="COMMENTED",
                commit_id=HEAD_SHA,
                body=CLEAN_GEMINI_BODY,
                submitted_at="2026-12-06T21:00:00Z",
            ),
        ),
        "gemini_threads": (),
        "threads_truncated": False,
    }
    defaults.update(overrides)
    return gate.PullRequestContext(**defaults)


class TestWorkflowSecurityContracts(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(TRIGGER_WORKFLOW.is_file(), "missing gemini-review-trigger.yml")
        self.assertTrue(GATE_WORKFLOW.is_file(), "missing gemini-gate.yml")
        self.trigger_text = TRIGGER_WORKFLOW.read_text(encoding="utf-8")
        self.gate_text = GATE_WORKFLOW.read_text(encoding="utf-8")

    def test_trigger_workflow_is_unprivileged_and_checks_out_nothing(self) -> None:
        self.assertIn("\npermissions: {}\n", self.trigger_text)
        self.assertNotIn("actions/checkout", self.trigger_text)
        self.assertNotIn("secrets.", self.trigger_text)
        self.assertIn("176961590", self.trigger_text)
        self.assertIn("github.event.review.user.type == 'Bot'", self.trigger_text)

    def test_no_pr_branch_workflow_requests_write_permissions(self) -> None:
        workflows_dir = ROOT / ".github" / "workflows"
        for wf in sorted(workflows_dir.glob("*.yml")):
            text = wf.read_text(encoding="utf-8")
            if re.search(r"^\s*pull_request(?:_review)?\s*:", text, re.MULTILINE):
                self.assertNotIn(
                    "write",
                    re.findall(r"^\s*[a-z-]+:\s*(write)\s*$", text, re.MULTILINE),
                    f"{wf.name} triggers on PR branch code and must not grant write permissions",
                )

    def test_no_expression_interpolation_in_run_steps(self) -> None:
        for wf in (TRIGGER_WORKFLOW, GATE_WORKFLOW):
            text = wf.read_text(encoding="utf-8")
            for line in text.splitlines():
                if re.match(r"^\s*run\s*:", line):
                    self.assertNotIn(
                        "${{",
                        line,
                        f"{wf.name} interpolates an Actions expression inside `run:`",
                    )

    def test_gate_workflow_runs_only_from_default_branch_triggers_and_pins_shas(self) -> None:
        self.assertNotRegex(self.gate_text, r"^\s*pull_request(?:_review|_target)?\s*:", re.MULTILINE)
        self.assertIn("workflow_run:", self.gate_text)
        self.assertIn("environment: gemini-gate", self.gate_text)
        self.assertIn("persist-credentials: false", self.gate_text)

        uses_refs = re.findall(r"^\s*-?\s*uses:\s*([^\s#]+)", self.gate_text, re.MULTILINE)
        self.assertGreaterEqual(len(uses_refs), 1)
        for ref in uses_refs:
            self.assertRegex(
                ref,
                r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}\Z",
                f"unpinned GitHub Action reference in gemini-gate.yml: {ref}",
            )

    def test_gemini_config_disables_unfiltered_pull_request_opened_webhook(self) -> None:
        cfg = GEMINI_CONFIG.read_text(encoding="utf-8")
        self.assertRegex(cfg, r"code_review:\s*false")
        self.assertRegex(cfg, r"summary:\s*false")


class TestGlobAndIgnorePatterns(unittest.TestCase):
    def test_loads_repo_gemini_ignore_patterns(self) -> None:
        patterns = gate.load_gemini_ignore_patterns(GEMINI_CONFIG)
        self.assertIn("**/package-lock.json", patterns)
        self.assertIn("**/node_modules/**", patterns)
        self.assertIn("**/*.py[cod]", patterns)

    def test_glob_matching_covers_nested_and_root_paths(self) -> None:
        patterns = gate.load_gemini_ignore_patterns(GEMINI_CONFIG)
        self.assertTrue(gate.matches_any_glob("package-lock.json", patterns))
        self.assertTrue(
            gate.matches_any_glob(
                "plugins/marketplace-scout/skills/marketplace-scout/assets/dashboard/package-lock.json",
                patterns,
            )
        )
        self.assertTrue(gate.matches_any_glob("scripts/__pycache__/x.pyc", patterns))
        self.assertFalse(gate.matches_any_glob("scripts/check-marketplace.py", patterns))

    def test_control_plane_patterns_cover_security_boundaries(self) -> None:
        for protected in (
            ".github/workflows/ci.yml",
            ".github/CODEOWNERS",
            ".gemini/config.yaml",
            ".gemini/styleguide.md",
            ".claude/settings.json",
            ".claude/hooks/install-plugins.sh",
            ".claude-plugin/marketplace.json",
            ".githooks/pre-commit",
            ".gitleaks.toml",
            "scripts/gemini_gate.py",
            "scripts/install-hooks.sh",
            "scripts/test-support/sandbox_guard.py",
            "scripts/tests/test_agent_settings.py",
            "scripts/tests/test_gemini_gate.py",
            "plugins/brightops-ai-skills/hooks/run.sh",
        ):
            self.assertTrue(
                gate.matches_any_glob(protected, gate.CONTROL_PLANE_PATTERNS),
                f"expected control-plane pattern to match {protected}",
            )


class TestEvaluatePr(unittest.TestCase):
    def setUp(self) -> None:
        self.ignore = gate.load_gemini_ignore_patterns(GEMINI_CONFIG)

    def test_clean_review_approves_and_passes_check(self) -> None:
        decision = gate.evaluate_pr(
            _make_ctx(),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.check_status, "completed")
        self.assertEqual(decision.conclusion, "success")
        self.assertEqual(decision.review_action, "approve")
        self.assertIsNotNone(decision.approval_body)
        self.assertFalse(decision.request_gemini_review)

    def test_idempotent_when_already_approved_on_same_sha(self) -> None:
        existing_approval = gate.ReviewRecord(
            review_id=2002,
            user_id=GATE_APP_BOT_ID,
            user_type="Bot",
            state="APPROVED",
            commit_id=HEAD_SHA,
            body=gate.APPROVAL_MARKER,
            submitted_at="2026-12-06T21:01:00Z",
        )
        ctx = _make_ctx(reviews=_make_ctx().reviews + (existing_approval,))
        decision = gate.evaluate_pr(
            ctx,
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.conclusion, "success")
        self.assertEqual(decision.review_action, "noop")

    def test_first_time_contributor_never_triggers_gemini_and_blocks_merge(self) -> None:
        ctx = _make_ctx(
            author_login="newcomer",
            author_permission="none",
            author_association="FIRST_TIME_CONTRIBUTOR",
            author_has_prior_merged_pr=False,
            head_repo_full_name="newcomer/brightopsai-plugins-official",
            reviews=(),
            review_requested_for_head=False,
        )
        decision = gate.evaluate_pr(
            ctx,
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.check_status, "completed")
        self.assertEqual(decision.conclusion, "failure")
        self.assertFalse(decision.request_gemini_review)
        self.assertIn("First-time contributor", decision.title)

    def test_returning_contributor_with_prior_merged_pr_triggers_gemini_once_then_waits_for_maintainer(self) -> None:
        unreviewed_ctx = _make_ctx(
            author_login="returning-dev",
            author_permission="none",
            author_association="CONTRIBUTOR",
            author_has_prior_merged_pr=True,
            head_repo_full_name="returning-dev/brightopsai-plugins-official",
            reviews=(),
            review_requested_for_head=False,
        )
        first_dec = gate.evaluate_pr(
            unreviewed_ctx,
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(first_dec.check_status, "in_progress")
        self.assertIsNone(first_dec.conclusion)
        self.assertTrue(first_dec.request_gemini_review)

        pending_ctx = _make_ctx(
            author_login="returning-dev",
            author_permission="none",
            author_association="CONTRIBUTOR",
            author_has_prior_merged_pr=True,
            head_repo_full_name="returning-dev/brightopsai-plugins-official",
            reviews=(),
            review_requested_for_head=True,
            review_request_age_seconds=120,
        )
        second_dec = gate.evaluate_pr(
            pending_ctx,
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(second_dec.check_status, "in_progress")
        self.assertFalse(second_dec.request_gemini_review)

        reviewed_ctx = _make_ctx(
            author_login="returning-dev",
            author_permission="none",
            author_association="CONTRIBUTOR",
            author_has_prior_merged_pr=True,
            head_repo_full_name="returning-dev/brightopsai-plugins-official",
        )
        final_dec = gate.evaluate_pr(
            reviewed_ctx,
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(final_dec.check_status, "completed")
        self.assertEqual(final_dec.conclusion, "failure")
        self.assertEqual(final_dec.review_action, "noop")
        self.assertIn("maintainer merge required", final_dec.title)

    def test_rejects_human_user_spoofing_gemini_login(self) -> None:
        spoof_review = gate.ReviewRecord(
            review_id=3001,
            user_id=SPOOF_HUMAN_USER_ID,
            user_type="User",
            state="COMMENTED",
            commit_id=HEAD_SHA,
            body=CLEAN_GEMINI_BODY,
            submitted_at="2026-12-06T21:05:00Z",
        )
        stale_approval = gate.ReviewRecord(
            review_id=3002,
            user_id=GATE_APP_BOT_ID,
            user_type="Bot",
            state="APPROVED",
            commit_id=OLD_SHA,
            body=gate.APPROVAL_MARKER,
            submitted_at="2026-12-06T20:00:00Z",
        )
        decision = gate.evaluate_pr(
            _make_ctx(
                reviews=(spoof_review, stale_approval),
                review_requested_for_head=True,
                review_request_age_seconds=1200,
            ),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.check_status, "completed")
        self.assertEqual(decision.conclusion, "failure")
        self.assertEqual(decision.review_action, "dismiss")
        self.assertEqual(decision.dismiss_review_ids, (3002,))

    def test_unreviewed_new_commit_requests_gemini_review_and_stays_in_progress(self) -> None:
        old_review = gate.ReviewRecord(
            review_id=1001,
            user_id=gate.GEMINI_BOT_ID,
            user_type="Bot",
            state="COMMENTED",
            commit_id=OLD_SHA,
            body=CLEAN_GEMINI_BODY,
            submitted_at="2026-12-06T20:00:00Z",
        )
        decision = gate.evaluate_pr(
            _make_ctx(reviews=(old_review,), review_requested_for_head=False),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.check_status, "in_progress")
        self.assertTrue(decision.request_gemini_review)

    def test_rejects_error_or_quota_banner_in_gemini_body(self) -> None:
        bad_review = gate.ReviewRecord(
            review_id=1001,
            user_id=gate.GEMINI_BOT_ID,
            user_type="Bot",
            state="COMMENTED",
            commit_id=HEAD_SHA,
            body="## Code Review\n\nGemini is unable to review this pull request due to rate limit.",
            submitted_at="2026-12-06T21:00:00Z",
        )
        decision = gate.evaluate_pr(
            _make_ctx(reviews=(bad_review,)),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.conclusion, "failure")
        self.assertEqual(decision.review_action, "noop")

    def test_unresolved_thread_withholds_approve_while_letting_ruleset_own_thread_gate(self) -> None:
        unresolved = gate.GeminiThread(
            thread_id="PRRT_1",
            is_resolved=False,
            is_outdated=True,
            path="plugins/t3-code/README.md",
        )
        decision = gate.evaluate_pr(
            _make_ctx(gemini_threads=(unresolved,)),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.conclusion, "success")
        self.assertEqual(decision.review_action, "noop")
        self.assertIn("unresolved thread", decision.title)

    def test_resolved_thread_allows_approve(self) -> None:
        resolved = gate.GeminiThread(
            thread_id="PRRT_1",
            is_resolved=True,
            is_outdated=False,
            path="plugins/t3-code/README.md",
        )
        decision = gate.evaluate_pr(
            _make_ctx(gemini_threads=(resolved,)),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.conclusion, "success")
        self.assertEqual(decision.review_action, "approve")

    def test_control_plane_touch_or_rename_blocks_unprivileged_merge(self) -> None:
        renamed_from_control_plane = gate.ChangedFile(
            filename="docs/old-workflow-copy.txt",
            previous_filename=".github/workflows/ci.yml",
            status="renamed",
            changes=2,
            has_patch=True,
        )
        decision = gate.evaluate_pr(
            _make_ctx(files=(renamed_from_control_plane,)),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.conclusion, "failure")
        self.assertEqual(decision.review_action, "noop")

    def test_mixed_control_plane_and_reviewable_triggers_gemini_review_first(self) -> None:
        files = (
            gate.ChangedFile(".gemini/styleguide.md", "modified", 5, True),
            gate.ChangedFile("plugins/t3-code/README.md", "modified", 3, True),
        )
        decision = gate.evaluate_pr(
            _make_ctx(files=files, reviews=(), review_requested_for_head=False),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.check_status, "in_progress")
        self.assertTrue(decision.request_gemini_review)

    def test_only_ignored_non_control_plane_files_returns_neutral_and_withholds_approve(self) -> None:
        lockfile = gate.ChangedFile(
            filename="plugins/marketplace-scout/skills/marketplace-scout/assets/dashboard/package-lock.json",
            status="modified",
            changes=120,
            has_patch=True,
        )
        decision = gate.evaluate_pr(
            _make_ctx(files=(lockfile,), reviews=()),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.conclusion, "neutral")
        self.assertEqual(decision.review_action, "noop")

    def test_binary_or_patchless_file_blocks_unprivileged_merge(self) -> None:
        binary_file = gate.ChangedFile(
            filename="plugins/t3-code/assets/diagram.png",
            status="added",
            changes=1,
            has_patch=False,
        )
        decision = gate.evaluate_pr(
            _make_ctx(files=(binary_file,)),
            gate_app_bot_id=GATE_APP_BOT_ID,
            gemini_ignore_patterns=self.ignore,
        )
        self.assertEqual(decision.conclusion, "failure")
        self.assertEqual(decision.review_action, "noop")

    def test_draft_and_truncated_diffs_do_not_approve(self) -> None:
        draft_dec = gate.evaluate_pr(_make_ctx(draft=True), gate_app_bot_id=GATE_APP_BOT_ID)
        self.assertEqual(draft_dec.conclusion, "failure")
        self.assertFalse(draft_dec.request_gemini_review)

        trunc_dec = gate.evaluate_pr(_make_ctx(files_truncated=True), gate_app_bot_id=GATE_APP_BOT_ID)
        self.assertEqual(trunc_dec.conclusion, "failure")


class FakeGitHubClient(gate.GitHubClient):
    def __init__(self, responses: dict[str, Any]) -> None:
        super().__init__("fake-token")
        self._responses = responses

    def request(self, method: str, path_or_url: str, body: dict[str, Any] | None = None) -> Any:
        key = f"{method} {path_or_url}"
        if key not in self._responses:
            raise AssertionError(f"unexpected API call: {key}")
        return self._responses[key]


class TestEventResolutionAndJwt(unittest.TestCase):
    def test_issue_comment_ignores_plain_issues_and_unprivileged_commenters(self) -> None:
        gh = FakeGitHubClient(
            {
                "GET /repos/brightops-ai/repo/collaborators/outsider/permission": {"permission": "read"},
                "GET /repos/brightops-ai/repo/collaborators/danielcbright/permission": {"permission": "admin"},
            }
        )
        self.assertEqual(
            gate.resolve_target_pr_numbers(
                gh,
                "brightops-ai/repo",
                "issue_comment",
                {"issue": {"number": 10}, "comment": {"body": "/gemini-gate", "user": {"login": "danielcbright", "type": "User"}}},
            ),
            [],
        )
        self.assertEqual(
            gate.resolve_target_pr_numbers(
                gh,
                "brightops-ai/repo",
                "issue_comment",
                {
                    "issue": {"number": 10, "pull_request": {}},
                    "comment": {"body": "/gemini-gate", "user": {"login": "outsider", "type": "User"}},
                },
            ),
            [],
        )
        self.assertEqual(
            gate.resolve_target_pr_numbers(
                gh,
                "brightops-ai/repo",
                "issue_comment",
                {
                    "issue": {"number": 10, "pull_request": {}},
                    "comment": {"body": "/gemini-gate", "user": {"login": "danielcbright", "type": "User"}},
                },
            ),
            [10],
        )

    def test_parse_iso_timestamp_normalizes_naive_datetimes_to_utc(self) -> None:
        parsed = gate._parse_iso_timestamp("2026-12-07T18:00:00")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.tzinfo, gate.dt.timezone.utc)

    def test_has_prior_merged_pr_handles_null_graphql_data(self) -> None:
        class NullGraphQLClient:
            def graphql(self, _query: str, _variables: dict[str, object]) -> None:
                return None

        self.assertFalse(
            gate.has_prior_merged_pr(
                NullGraphQLClient(),  # type: ignore[arg-type]
                "brightops-ai/repo",
                "returning-dev",
                "CONTRIBUTOR",
            )
        )

    @unittest.skipUnless(shutil.which("openssl"), "openssl binary required")
    def test_mint_app_jwt_signs_valid_rs256_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp) / "priv.pem"
            pub = Path(tmp) / "pub.pem"
            subprocess.run(
                ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(priv)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["openssl", "rsa", "-in", str(priv), "-pubout", "-out", str(pub)],
                check=True,
                capture_output=True,
            )
            token = gate.mint_app_jwt("123456", priv.read_text(encoding="utf-8"))
            parts = token.split(".")
            self.assertEqual(len(parts), 3)
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "==="))
            self.assertEqual(claims["iss"], "123456")

            sig = base64.urlsafe_b64decode(parts[2] + "===")
            sig_file = Path(tmp) / "sig.bin"
            sig_file.write_bytes(sig)
            verify = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(sig_file)],
                input=f"{parts[0]}.{parts[1]}".encode("ascii"),
                capture_output=True,
                check=False,
            )
            self.assertEqual(verify.returncode, 0, verify.stderr.decode("utf-8", errors="replace"))


if __name__ == "__main__":
    unittest.main()
