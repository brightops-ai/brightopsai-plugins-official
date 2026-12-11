#!/usr/bin/env python3
"""Trusted evaluator for the Gemini Code Assist PR review & auto-approval gate.

Runs exclusively from the repository's default branch inside
`.github/workflows/gemini-gate.yml` using credentials from the default-branch-locked
`gemini-gate` GitHub Environment. It:

1. Mints a short-lived GitHub App installation token (`openssl` RS256, stdlib
   only, no third-party packages or unpinned Actions).
2. Resolves the target pull request from `$GITHUB_EVENT_PATH` without trusting
   workflow artifacts or branch code.
3. Enforces OpenTelemetry / CNCF-style first-time contributor gating:
   `.gemini/config.yaml` disables automatic `pull_request_opened` reviews, and
   this gate only auto-requests `/gemini review` (once per `head.sha`) when the
   PR author is a repository writer/admin or has already had at least one prior
   pull request merged into this repository. First-time PR creators require a
   human maintainer review first.
4. Verifies that Google's `gemini-code-assist[bot]` (`type == "Bot"`,
   `id == 176961590` — never matched on login string alone, because a human
   GitHub account named `gemini-code-assist` exists) reviewed the exact current
   `head.sha` cleanly.
5. Blocks automatic merge (`conclusion = "failure"`, requiring explicit
   Repository Admin ruleset bypass after human inspection) when a PR modifies
   control-plane paths (`.github/**`, `.gemini/**`, gate scripts, hooks),
   unignored binary/patchless files, or originates from an external fork.
6. Upserts (`PATCH` / `POST`) a single `Gemini review gate` Check Run per
   `head.sha` under this GitHub App's `integration_id` (transitioning cleanly
   from `in_progress` to `completed`) and submits or dismisses its `APPROVE`
   review bound to `commit_id = head.sha`.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# Official Google Cloud `gemini-code-assist[bot]` GitHub user ID and type.
# Never match on login alone: `https://github.com/gemini-code-assist` is a
# distinct human User account (id 200291788), and GraphQL strips `[bot]`.
GEMINI_BOT_ID = 176961590
GEMINI_BOT_TYPE = "Bot"
GITHUB_ACTIONS_BOT_ID = 41898282

CHECK_RUN_NAME = "Gemini review gate"
APPROVAL_MARKER = "<!-- brightops-gemini-gate:approved -->"
REVIEW_REQUEST_MARKER_PREFIX = "<!-- gemini-gate:review-requested:"
REVIEW_REQUEST_TIMEOUT_SECONDS = 900  # 15 minutes

# Tailor this tuple per repository to cover every workflow, agent config, hook,
# secret-scanner config, and gate script/test path. Do NOT add dependency
# lockfiles here (put lockfiles in `.gemini/config.yaml` `ignore_patterns`).
CONTROL_PLANE_PATTERNS: tuple[str, ...] = (
    ".github/**",
    ".gemini/**",
    ".claude/**",
    ".claude-plugin/**",
    ".githooks/**",
    ".gitleaks.toml",
    "scripts/gemini_gate.py",
    "scripts/install-hooks.sh",
    "scripts/test-support/**",
    "scripts/tests/test_agent_settings.py",
    "scripts/tests/test_ci_workflow.py",
    "scripts/tests/test_gemini_gate.py",
    "plugins/*/hooks/**",
)

# Paths Google's managed Gemini Code Assist backend strips before review even
# when absent from `.gemini/config.yaml` `ignore_patterns`.
GEMINI_BACKEND_EXCLUDED_PATTERNS: tuple[str, ...] = (
    ".github/workflows/**",
    ".gemini/**",
)

GEMINI_ERROR_INDICATORS: tuple[str, ...] = (
    "unable to generate",
    "unable to review",
    "rate limit",
    "quota exceeded",
    "pull request is too large",
    "diff is too large",
    "error occurred while",
    "failed to review",
    "try again later",
)

MAX_COMPARE_FILES = 300
API_BASE = "https://api.github.com"


def format_review_request_marker(head_sha: str) -> str:
    return f"{REVIEW_REQUEST_MARKER_PREFIX}{head_sha} -->"


@dataclasses.dataclass(frozen=True)
class ChangedFile:
    filename: str
    status: str
    changes: int
    has_patch: bool
    previous_filename: str | None = None


@dataclasses.dataclass(frozen=True)
class ReviewRecord:
    review_id: int
    user_id: int
    user_type: str
    state: str
    commit_id: str
    body: str
    submitted_at: str


@dataclasses.dataclass(frozen=True)
class GeminiThread:
    thread_id: str
    is_resolved: bool
    is_outdated: bool
    path: str


@dataclasses.dataclass(frozen=True)
class PullRequestContext:
    number: int
    state: str
    draft: bool
    head_sha: str
    base_sha: str
    head_repo_full_name: str
    base_repo_full_name: str
    author_login: str
    author_permission: str
    files: tuple[ChangedFile, ...]
    files_truncated: bool
    reviews: tuple[ReviewRecord, ...]
    gemini_threads: tuple[GeminiThread, ...]
    threads_truncated: bool
    author_type: str = "User"
    author_association: str = "OWNER"
    author_has_prior_merged_pr: bool = True
    review_requested_for_head: bool = False
    review_request_age_seconds: int | None = None


@dataclasses.dataclass(frozen=True)
class GateDecision:
    conclusion: str | None  # "success" | "neutral" | "failure" | None (when check_status != "completed")
    title: str
    summary: str
    review_action: str  # "approve" | "dismiss" | "noop"
    approval_body: str | None = None
    dismiss_review_ids: tuple[int, ...] = ()
    check_status: str = "completed"  # "completed" | "in_progress"
    request_gemini_review: bool = False


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a repository-relative POSIX glob (`**`, `*`, `?`, `[...]`) to a regex."""
    norm = pattern.strip().lstrip("/")
    i = 0
    n = len(norm)
    out: list[str] = [r"\A"]
    while i < n:
        if norm[i : i + 3] == "**/":
            out.append(r"(?:.+/)?")
            i += 3
        elif norm[i : i + 3] == "/**":
            out.append(r"/.*")
            i += 3
        elif norm[i : i + 2] == "**":
            out.append(r".*")
            i += 2
        elif norm[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif norm[i] == "?":
            out.append(r"[^/]")
            i += 1
        elif norm[i] == "[":
            end = norm.find("]", i + 1)
            if end == -1:
                out.append(re.escape("["))
                i += 1
            else:
                cls = norm[i + 1 : end]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append(f"[{cls}]")
                i = end + 1
        else:
            out.append(re.escape(norm[i]))
            i += 1
    out.append(r"\Z")
    return re.compile("".join(out))


def matches_any_glob(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    clean = path.strip().lstrip("/")
    return any(glob_to_regex(pat).match(clean) is not None for pat in patterns)


def load_gemini_ignore_patterns(config_path: Path) -> tuple[str, ...]:
    """Extract top-level `ignore_patterns` string items from `.gemini/config.yaml`."""
    if not config_path.is_file():
        return ()
    text = config_path.read_text(encoding="utf-8")
    in_block = False
    patterns: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            in_block = stripped.startswith("ignore_patterns:")
            continue
        if in_block and stripped.startswith("-"):
            item = stripped[1:].strip()
            if "#" in item and not (item.startswith('"') or item.startswith("'")):
                item = item.split("#", 1)[0].strip()
            if len(item) >= 2 and item[0] == item[-1] and item[0] in ('"', "'"):
                item = item[1:-1]
            if item:
                patterns.append(item)
    return tuple(patterns)


def is_valid_gemini_review_body(body: str) -> tuple[bool, str]:
    """Verify the review body is a completed Gemini Code Assist review, not an error banner."""
    stripped = body.strip()
    if not stripped.startswith("## Code Review"):
        return False, "Gemini review body did not begin with the expected `## Code Review` heading."
    lowered = stripped.lower()
    for indicator in GEMINI_ERROR_INDICATORS:
        if indicator in lowered:
            return False, f"Gemini review body matched error/skip indicator `{indicator}`."
    return True, ""


def evaluate_pr(
    ctx: PullRequestContext,
    *,
    gate_app_bot_id: int,
    gemini_ignore_patterns: tuple[str, ...] = (),
) -> GateDecision:
    """Pure decision function for Check Run status/conclusion, `/gemini review` trigger, and `APPROVE` / `DISMISS`."""
    sha8 = ctx.head_sha[:8]

    active_gate_approvals = tuple(
        r.review_id
        for r in ctx.reviews
        if r.user_type == "Bot"
        and r.user_id == gate_app_bot_id
        and r.state == "APPROVED"
    )
    current_sha_approved = any(
        r.user_type == "Bot"
        and r.user_id == gate_app_bot_id
        and r.state == "APPROVED"
        and r.commit_id == ctx.head_sha
        for r in ctx.reviews
    )

    def _withhold(
        conclusion: str | None,
        title: str,
        summary: str,
        *,
        check_status: str = "completed",
        request_gemini_review: bool = False,
    ) -> GateDecision:
        return GateDecision(
            conclusion=conclusion,
            title=title,
            summary=summary,
            review_action="dismiss" if active_gate_approvals else "noop",
            dismiss_review_ids=active_gate_approvals,
            check_status=check_status,
            request_gemini_review=request_gemini_review,
        )

    is_writer_or_admin = ctx.author_type == "User" and ctx.author_permission in ("admin", "write")
    is_same_repo = bool(ctx.head_repo_full_name) and ctx.head_repo_full_name == ctx.base_repo_full_name
    is_eligible_for_auto_gemini = ctx.author_type == "User" and (
        is_writer_or_admin or ctx.author_has_prior_merged_pr
    )

    # 1. Bot-authored PRs require explicit human maintainer review.
    if ctx.author_type != "User":
        return _withhold(
            "failure",
            f"Automated PR author ({sha8}) — human review required",
            (
                f"Pull request author `{ctx.author_login}` is a `{ctx.author_type}` account. "
                "Automated Gemini review and approval do not run automatically for bot-authored PRs. "
                "A maintainer can comment `/gemini review` or merge using admin bypass after review."
            ),
        )

    # 2. First-time contributor gate (OpenTelemetry / CNCF model):
    #    Authors without write access who have never had a PR merged in this repo
    #    must be reviewed by a human maintainer before Gemini runs.
    if not is_eligible_for_auto_gemini:
        return _withhold(
            "failure",
            f"First-time contributor ({sha8}) — human review required",
            (
                f"`@{ctx.author_login}` has not previously had a pull request merged into "
                f"`{ctx.base_repo_full_name}`.\n\n"
                "- Automated Gemini Code Assist reviews only trigger automatically for returning "
                "contributors with at least one prior merged PR (or repository maintainers).\n"
                "- A human maintainer must review this first contribution (and may manually comment "
                "`/gemini review` after inspecting the diff if desired)."
            ),
        )

    # 3. Draft PRs wait until ready for review before spending Gemini quota.
    if ctx.draft:
        return _withhold(
            "failure",
            f"Draft pull request ({sha8})",
            "Mark the pull request ready for review to trigger Gemini Code Assist.",
        )

    # 4. Fail closed on empty or truncated diffs.
    if ctx.files_truncated or len(ctx.files) >= MAX_COMPARE_FILES:
        return _withhold(
            "failure",
            f"Diff exceeds {MAX_COMPARE_FILES}-file inspection limit ({sha8})",
            (
                "The commit comparison reached the GitHub API file limit, so file-path "
                "safety checks cannot inspect the full diff."
            ),
        )
    if not ctx.files:
        return _withhold(
            "failure",
            f"No changed files in diff ({sha8})",
            "Pull request has no changed files relative to the base commit.",
        )
    if ctx.threads_truncated:
        return _withhold(
            "failure",
            f"Review thread list truncated ({sha8})",
            "Pull request exceeded the GraphQL review-thread pagination limit; failing closed.",
        )

    # 5. Classify every touched path (both new path and previous path on renames).
    control_plane_hits: list[str] = []
    unreviewed_binary_or_large: list[str] = []
    reviewable_files: list[str] = []
    ignored_patterns = GEMINI_BACKEND_EXCLUDED_PATTERNS + tuple(gemini_ignore_patterns)

    for f in ctx.files:
        candidates = [f.filename]
        if f.previous_filename:
            candidates.append(f.previous_filename)
        if any(matches_any_glob(p, CONTROL_PLANE_PATTERNS) for p in candidates):
            control_plane_hits.append(f.filename)
        is_ignored_by_gemini = matches_any_glob(f.filename, ignored_patterns)
        if not is_ignored_by_gemini:
            if f.changes > 0 and not f.has_patch:
                unreviewed_binary_or_large.append(f.filename)
            else:
                reviewable_files.append(f.filename)

    # 6. Whenever reviewable text files exist, require a completed Gemini review on head_sha.
    #    If none exists yet for this eligible author, automatically request `/gemini review`
    #    exactly once per `head_sha` and keep the check run `in_progress` while Gemini runs.
    if reviewable_files:
        gemini_reviews_on_head = [
            r
            for r in ctx.reviews
            if r.user_type == GEMINI_BOT_TYPE
            and r.user_id == GEMINI_BOT_ID
            and r.state == "COMMENTED"
            and r.commit_id == ctx.head_sha
        ]
        if not gemini_reviews_on_head:
            if not ctx.review_requested_for_head:
                return _withhold(
                    None,
                    f"Requesting Gemini Code Assist review on {sha8}",
                    (
                        f"Verified `@{ctx.author_login}` is eligible for automated review "
                        f"and requested `/gemini review` for head commit `{ctx.head_sha}`.\n\n"
                        "Waiting ~30–60 seconds for `gemini-code-assist[bot]` to publish its review."
                    ),
                    check_status="in_progress",
                    request_gemini_review=True,
                )
            if (
                ctx.review_request_age_seconds is not None
                and ctx.review_request_age_seconds >= REVIEW_REQUEST_TIMEOUT_SECONDS
            ):
                return _withhold(
                    "failure",
                    f"Gemini Code Assist review timed out on {sha8}",
                    (
                        f"`/gemini review` was requested for `{ctx.head_sha}` over "
                        f"{REVIEW_REQUEST_TIMEOUT_SECONDS // 60} minutes ago, but no completed "
                        f"`gemini-code-assist[bot]` (ID `{GEMINI_BOT_ID}`) review was found.\n\n"
                        "Comment `/gemini review` on the pull request to retry."
                    ),
                )
            return _withhold(
                None,
                f"Awaiting Gemini Code Assist review on {sha8}",
                (
                    f"`/gemini review` has already been requested for head commit `{ctx.head_sha}`.\n\n"
                    "Waiting for `gemini-code-assist[bot]` to finish reviewing."
                ),
                check_status="in_progress",
                request_gemini_review=False,
            )

        latest_review = gemini_reviews_on_head[-1]
        ok_body, reason = is_valid_gemini_review_body(latest_review.body)
        if not ok_body:
            return _withhold(
                "failure",
                f"Gemini review did not complete cleanly on {sha8}",
                f"{reason}\n\nRe-run `/gemini review` on the pull request.",
            )

    unresolved = [t for t in ctx.gemini_threads if not t.is_resolved]

    # 7. Returning external contributor / fork PR: Gemini reviewed it automatically,
    #    and merging still requires a human maintainer's sign-off.
    if not is_same_repo or not is_writer_or_admin:
        thread_note = (
            f"Gemini left **{len(unresolved)}** unresolved inline thread(s)."
            if unresolved
            else "Gemini completed its review with **0 unresolved threads**."
        )
        return _withhold(
            "failure",
            f"External contributor PR reviewed ({sha8}) — maintainer merge required",
            (
                f"Returning contributor `@{ctx.author_login}` passed the prior-merged-PR check "
                f"and `gemini-code-assist[bot]` reviewed `{ctx.head_sha}`. {thread_note}\n\n"
                "Because this PR comes from an external contributor or fork, automatic merge "
                "approval is withheld; a repository admin can merge after inspecting the changes."
            ),
        )

    # 8. Control-plane or unignored binary/oversized files: block unprivileged auto-merge
    #    (`failure`), allowing Repository Admins to merge deliberately via ruleset bypass.
    if control_plane_hits or unreviewed_binary_or_large:
        reasons: list[str] = []
        if control_plane_hits:
            formatted = ", ".join(f"`{p}`" for p in control_plane_hits[:15])
            reasons.append(f"- **Control-plane / security-boundary files modified:** {formatted}")
        if unreviewed_binary_or_large:
            formatted = ", ".join(f"`{p}`" for p in unreviewed_binary_or_large[:15])
            reasons.append(f"- **Binary or patchless files not inspectable as text:** {formatted}")
        if unresolved:
            reasons.append(
                f"- **Unresolved Gemini threads:** {len(unresolved)} (the default-branch ruleset "
                "blocks merge until every review conversation is resolved)."
            )
        return _withhold(
            "failure",
            f"Control-plane / binary diff on {sha8} — admin bypass required",
            (
                "Automatic approval was withheld because this pull request modifies paths "
                "outside automated review authority:\n\n"
                + "\n".join(reasons)
                + "\n\nRepository admins can merge after manual review using the GitHub UI "
                "ruleset bypass checkbox (or `gh pr merge --admin`)."
            ),
        )

    # 9. Lockfile / ignored-only non-control-plane diffs (e.g., package-lock.json only):
    #    return `neutral` so CI gates the change without deadlocking routine dependency bumps,
    #    while withholding automatic `APPROVE`.
    if not reviewable_files:
        return _withhold(
            "neutral",
            f"Only Gemini-ignored files modified on {sha8}",
            (
                "Every modified path in this pull request matches `.gemini/config.yaml` "
                "`ignore_patterns` (and no control-plane paths were touched). Automatic "
                "`APPROVE` was skipped."
            ),
        )

    # 10. Normal reviewable maintainer PR with a clean Gemini review on head_sha.
    if unresolved:
        paths = ", ".join(f"`{t.path}`" for t in unresolved[:10])
        return _withhold(
            "success",
            f"Gemini reviewed {sha8} ({len(unresolved)} unresolved thread(s))",
            (
                f"`gemini-code-assist[bot]` reviewed `{ctx.head_sha}` and left "
                f"**{len(unresolved)}** unresolved inline thread(s) ({paths}).\n\n"
                "- The default-branch ruleset blocks merging until all review threads are resolved.\n"
                "- Fix the findings (pushing a new commit automatically triggers a fresh Gemini review), "
                "or click **Resolve conversation** on false-positive threads to unlock merging immediately."
            ),
        )

    approval_note = (
        f"{APPROVAL_MARKER}\n"
        f"Approved automatically: `gemini-code-assist[bot]` (ID `{GEMINI_BOT_ID}`) "
        f"reviewed `{ctx.head_sha}` with 0 unresolved threads and no control-plane "
        "or unreviewed paths modified."
    )
    return GateDecision(
        conclusion="success",
        title=f"Clean Gemini review on {sha8} — approved",
        summary=(
            f"`gemini-code-assist[bot]` (ID `{GEMINI_BOT_ID}`) reviewed `{ctx.head_sha}` "
            f"across {len(reviewable_files)} reviewable file(s) with **0 unresolved threads**."
        ),
        review_action="noop" if current_sha_approved else "approve",
        approval_body=None if current_sha_approved else approval_note,
        check_status="completed",
        request_gemini_review=False,
    )


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def mint_app_jwt(app_id: str, private_key_pem: str) -> str:
    """Sign a 9-minute GitHub App RS256 JWT using preinstalled `openssl`."""
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(
        json.dumps(
            {"iat": now - 60, "exp": now + 540, "iss": str(app_id).strip()},
            separators=(",", ":"),
        ).encode()
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    with tempfile.TemporaryDirectory() as tmpdir:
        key_path = Path(tmpdir) / "app.pem"
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(private_key_pem.strip() + "\n")
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
            input=signing_input,
            capture_output=True,
            check=False,
        )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError("openssl failed to sign GitHub App JWT")
    return f"{header}.{payload}.{_b64url(proc.stdout)}"


class GitHubClient:
    def __init__(self, token: str) -> None:
        self._token = token

    def request(
        self,
        method: str,
        path_or_url: str,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = path_or_url if path_or_url.startswith("https://") else f"{API_BASE}{path_or_url}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "gemini-review-gate/2.0",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"GitHub API {method} {path_or_url} failed ({exc.code}): {detail}") from None

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        res = self.request("POST", "/graphql", {"query": query, "variables": variables})
        if res.get("errors"):
            raise RuntimeError(f"GitHub GraphQL error: {res['errors']}")
        return res["data"]


def mint_installation_client(app_id: str, private_key_pem: str, repo_full_name: str) -> tuple[GitHubClient, int, int]:
    """Exchange App JWT for a repo-scoped installation token and resolve `(numeric_app_id, bot_user_id)`."""
    owner, repo = repo_full_name.split("/", 1)
    app_jwt = mint_app_jwt(app_id, private_key_pem)
    jwt_client = GitHubClient(app_jwt)
    app_info = jwt_client.request("GET", "/app")
    numeric_app_id = int(app_info["id"])
    slug = app_info["slug"]
    inst = jwt_client.request("GET", f"/repos/{owner}/{repo}/installation")
    inst_id = inst["id"]
    tok = jwt_client.request(
        "POST",
        f"/app/installations/{inst_id}/access_tokens",
        {
            "repositories": [repo],
            "permissions": {
                "contents": "read",
                "pull_requests": "write",
                "checks": "write",
            },
        },
    )
    client = GitHubClient(tok["token"])
    bot_user = client.request("GET", f"/users/{urllib.parse.quote(slug + '[bot]')}")
    if bot_user.get("type") != "Bot" or not isinstance(bot_user.get("id"), int):
        raise RuntimeError(f"Could not resolve Bot user ID for {slug}[bot]")
    return client, numeric_app_id, int(bot_user["id"])


def resolve_target_pr_numbers(
    gh: GitHubClient,
    repo_full_name: str,
    event_name: str,
    event: dict[str, Any],
) -> list[int]:
    """Identify open pull request number(s) to evaluate from the GitHub event payload."""
    owner, repo = repo_full_name.split("/", 1)

    if event_name == "issue_comment":
        issue = event.get("issue") or {}
        if "pull_request" not in issue:
            return []
        comment = event.get("comment") or {}
        user = comment.get("user") or {}
        body = (comment.get("body") or "").strip()
        first_line = body.splitlines()[0].strip() if body else ""
        if first_line != "/gemini-gate":
            return []
        if user.get("type") != "User" or not user.get("login"):
            return []
        perm = gh.request(
            "GET",
            f"/repos/{owner}/{repo}/collaborators/{urllib.parse.quote(user['login'])}/permission",
        )
        if perm.get("permission") not in ("admin", "write"):
            return []
        return [int(issue["number"])]

    if event_name == "workflow_dispatch":
        inputs = event.get("inputs") or {}
        raw_num = str(inputs.get("pr_number") or "").strip()
        if not raw_num.isdigit():
            raise RuntimeError("workflow_dispatch requires a numeric `pr_number` input")
        return [int(raw_num)]

    if event_name == "workflow_run":
        wf_run = event.get("workflow_run") or {}
        if wf_run.get("conclusion") != "success":
            return []
        nums: list[int] = []
        for pr in wf_run.get("pull_requests") or []:
            if isinstance(pr, dict) and isinstance(pr.get("number"), int):
                nums.append(pr["number"])
        if nums:
            return sorted(set(nums))

        head_sha = wf_run.get("head_sha") or ""
        head_branch = wf_run.get("head_branch") or ""
        head_repo_full = ((wf_run.get("head_repository") or {}).get("full_name")) or ""
        open_prs = gh.request("GET", f"/repos/{owner}/{repo}/pulls?state=open&per_page=100")
        matched: list[int] = []
        for pr in open_prs:
            pr_head = pr.get("head") or {}
            pr_repo_full = ((pr_head.get("repo") or {}).get("full_name")) or ""
            if head_sha and pr_head.get("sha") == head_sha:
                matched.append(int(pr["number"]))
            elif head_sha and pr.get("merge_commit_sha") == head_sha:
                matched.append(int(pr["number"]))
            elif head_branch and pr_head.get("ref") == head_branch and pr_repo_full == head_repo_full:
                matched.append(int(pr["number"]))
        return sorted(set(matched))

    return []


_THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          isResolved
          isOutdated
          path
          comments(first: 1) {
            nodes {
              author {
                __typename
                ... on Bot {
                  databaseId
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

_PRIOR_MERGED_PR_QUERY = """
query($searchQuery: String!) {
  search(type: ISSUE, query: $searchQuery, first: 1) {
    issueCount
  }
}
"""


def _parse_iso_timestamp(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        return None


def has_prior_merged_pr(
    gh: GitHubClient,
    repo_full_name: str,
    author_login: str,
    author_association: str,
) -> bool:
    """Verify an external contributor has >= 1 previously merged PR in `repo_full_name`."""
    if not author_login or author_association in ("FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "NONE"):
        return False
    query = f"repo:{repo_full_name} is:pr is:merged author:{author_login}"
    data = gh.graphql(_PRIOR_MERGED_PR_QUERY, {"searchQuery": query})
    count = int((((data or {}).get("search") or {}).get("issueCount")) or 0)
    return count >= 1


def fetch_pr_context(
    gh: GitHubClient,
    repo_full_name: str,
    pr_number: int,
    *,
    gate_app_bot_id: int = 0,
) -> PullRequestContext:
    owner, repo = repo_full_name.split("/", 1)
    pr = gh.request("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}")
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    head_sha = str(head.get("sha") or "")
    base_sha = str(base.get("sha") or "")
    head_repo_full = str(((head.get("repo") or {}).get("full_name")) or "")
    base_repo_full = str(((base.get("repo") or {}).get("full_name")) or "")
    author = pr.get("user") or {}
    author_login = str(author.get("login") or "")
    author_type = str(author.get("type") or "User")
    author_association = str(pr.get("author_association") or "NONE")

    author_perm = "none"
    if author_login and author_type == "User":
        try:
            perm_data = gh.request(
                "GET",
                f"/repos/{owner}/{repo}/collaborators/{urllib.parse.quote(author_login)}/permission",
            )
            author_perm = str(perm_data.get("permission") or "none")
        except RuntimeError:
            author_perm = "none"

    if author_type != "User":
        prior_merged = False
    elif author_perm in ("admin", "write"):
        prior_merged = True
    else:
        prior_merged = has_prior_merged_pr(gh, repo_full_name, author_login, author_association)

    files: list[ChangedFile] = []
    files_truncated = False
    for page in range(1, 5):
        comp = gh.request(
            "GET",
            f"/repos/{owner}/{repo}/compare/{urllib.parse.quote(base_sha)}...{urllib.parse.quote(head_sha)}"
            f"?per_page=100&page={page}",
        )
        batch = comp.get("files") or []
        for item in batch:
            files.append(
                ChangedFile(
                    filename=str(item.get("filename") or ""),
                    status=str(item.get("status") or ""),
                    changes=int(item.get("changes") or 0),
                    has_patch="patch" in item and item["patch"] is not None,
                    previous_filename=item.get("previous_filename"),
                )
            )
        if len(batch) < 100:
            break
        if len(files) >= MAX_COMPARE_FILES:
            files_truncated = True
            break

    reviews: list[ReviewRecord] = []
    for page in range(1, 10):
        batch = gh.request(
            "GET",
            f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews?per_page=100&page={page}",
        )
        if not batch:
            break
        for r in batch:
            u = r.get("user") or {}
            if isinstance(u.get("id"), int):
                reviews.append(
                    ReviewRecord(
                        review_id=int(r["id"]),
                        user_id=int(u["id"]),
                        user_type=str(u.get("type") or ""),
                        state=str(r.get("state") or ""),
                        commit_id=str(r.get("commit_id") or ""),
                        body=str(r.get("body") or ""),
                        submitted_at=str(r.get("submitted_at") or ""),
                    )
                )
        if len(batch) < 100:
            break

    # Check whether `/gemini review` has already been auto-requested for `head_sha`.
    marker = format_review_request_marker(head_sha)
    trusted_requester_bot_ids = {GITHUB_ACTIONS_BOT_ID}
    if gate_app_bot_id:
        trusted_requester_bot_ids.add(gate_app_bot_id)
    review_requested = False
    request_age_seconds: int | None = None
    now_utc = dt.datetime.now(dt.timezone.utc)
    for page in range(1, 6):
        comments = gh.request(
            "GET",
            f"/repos/{owner}/{repo}/issues/{pr_number}/comments?per_page=100&page={page}",
        )
        if not comments:
            break
        for c in comments:
            cu = c.get("user") or {}
            body = str(c.get("body") or "")
            if (
                cu.get("type") == "Bot"
                and cu.get("id") in trusted_requester_bot_ids
                and marker in body
            ):
                review_requested = True
                ts = _parse_iso_timestamp(str(c.get("created_at") or ""))
                if ts is not None:
                    request_age_seconds = max(0, int((now_utc - ts).total_seconds()))
        if len(comments) < 100:
            break

    gemini_threads: list[GeminiThread] = []
    threads_truncated = False
    cursor: str | None = None
    for _ in range(10):
        data = gh.graphql(
            _THREADS_QUERY,
            {"owner": owner, "repo": repo, "number": pr_number, "cursor": cursor},
        )
        conn = ((data.get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
        for node in conn.get("nodes") or []:
            first_comments = (node.get("comments") or {}).get("nodes") or []
            if not first_comments:
                continue
            comment_author = first_comments[0].get("author") or {}
            if (
                comment_author.get("__typename") == GEMINI_BOT_TYPE
                and comment_author.get("databaseId") == GEMINI_BOT_ID
            ):
                gemini_threads.append(
                    GeminiThread(
                        thread_id=str(node.get("id") or ""),
                        is_resolved=bool(node.get("isResolved")),
                        is_outdated=bool(node.get("isOutdated")),
                        path=str(node.get("path") or ""),
                    )
                )
        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
    else:
        threads_truncated = True

    return PullRequestContext(
        number=pr_number,
        state=str(pr.get("state") or ""),
        draft=bool(pr.get("draft")),
        head_sha=head_sha,
        base_sha=base_sha,
        head_repo_full_name=head_repo_full,
        base_repo_full_name=base_repo_full,
        author_login=author_login,
        author_permission=author_perm,
        files=tuple(files),
        files_truncated=files_truncated,
        reviews=tuple(reviews),
        gemini_threads=tuple(gemini_threads),
        threads_truncated=threads_truncated,
        author_type=author_type,
        author_association=author_association,
        author_has_prior_merged_pr=prior_merged,
        review_requested_for_head=review_requested,
        review_request_age_seconds=request_age_seconds,
    )


def upsert_check_run(
    gh: GitHubClient,
    repo_full_name: str,
    *,
    gate_app_id: int,
    head_sha: str,
    decision: GateDecision,
) -> None:
    """Update an existing `Gemini review gate` Check Run on `head_sha` in-place, or create one."""
    owner, repo = repo_full_name.split("/", 1)
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload: dict[str, Any] = {
        "name": CHECK_RUN_NAME,
        "head_sha": head_sha,
        "status": decision.check_status,
        "output": {
            "title": decision.title[:255],
            "summary": decision.summary,
        },
    }
    if decision.check_status == "completed":
        payload["completed_at"] = now_iso
        payload["conclusion"] = decision.conclusion or "failure"

    existing_id: int | None = None
    if gate_app_id:
        listing = gh.request(
            "GET",
            f"/repos/{owner}/{repo}/commits/{urllib.parse.quote(head_sha)}/check-runs"
            f"?check_name={urllib.parse.quote(CHECK_RUN_NAME)}&per_page=20",
        )
        for cr in listing.get("check_runs") or []:
            app = cr.get("app") or {}
            if app.get("id") == gate_app_id and isinstance(cr.get("id"), int):
                existing_id = int(cr["id"])
                break

    if existing_id is not None:
        patch_body = dict(payload)
        patch_body.pop("head_sha", None)
        gh.request("PATCH", f"/repos/{owner}/{repo}/check-runs/{existing_id}", patch_body)
    else:
        gh.request("POST", f"/repos/{owner}/{repo}/check-runs", payload)


def apply_decision(
    gh: GitHubClient,
    repo_full_name: str,
    ctx: PullRequestContext,
    decision: GateDecision,
    *,
    gate_app_id: int = 0,
    comment_gh: GitHubClient | None = None,
) -> None:
    owner, repo = repo_full_name.split("/", 1)

    if decision.review_action == "dismiss":
        for review_id in decision.dismiss_review_ids:
            gh.request(
                "PUT",
                f"/repos/{owner}/{repo}/pulls/{ctx.number}/reviews/{review_id}/dismissals",
                {"message": f"Superseded on {ctx.head_sha[:8]}: {decision.title}"},
            )
    elif decision.review_action == "approve":
        fresh_pr = gh.request("GET", f"/repos/{owner}/{repo}/pulls/{ctx.number}")
        fresh_sha = str(((fresh_pr.get("head") or {}).get("sha")) or "")
        if fresh_pr.get("state") != "open" or fresh_pr.get("draft") or fresh_sha != ctx.head_sha:
            print(f"gemini-gate: PR #{ctx.number} moved from {ctx.head_sha} to {fresh_sha}; skipping approve")
            return
        gh.request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{ctx.number}/reviews",
            {
                "commit_id": ctx.head_sha,
                "event": "APPROVE",
                "body": decision.approval_body or APPROVAL_MARKER,
            },
        )

    if decision.request_gemini_review:
        fresh_pr = gh.request("GET", f"/repos/{owner}/{repo}/pulls/{ctx.number}")
        fresh_sha = str(((fresh_pr.get("head") or {}).get("sha")) or "")
        if fresh_pr.get("state") == "open" and not fresh_pr.get("draft") and fresh_sha == ctx.head_sha:
            poster = comment_gh or gh
            comment_body = f"/gemini review\n\n{format_review_request_marker(ctx.head_sha)}"
            try:
                poster.request(
                    "POST",
                    f"/repos/{owner}/{repo}/issues/{ctx.number}/comments",
                    {"body": comment_body},
                )
            except RuntimeError:
                if poster is not gh:
                    gh.request(
                        "POST",
                        f"/repos/{owner}/{repo}/issues/{ctx.number}/comments",
                        {"body": comment_body},
                    )
                else:
                    raise

    upsert_check_run(
        gh,
        repo_full_name,
        gate_app_id=gate_app_id,
        head_sha=ctx.head_sha,
        decision=decision,
    )


def main() -> int:
    repo_full_name = os.environ.get("GITHUB_REPOSITORY", "").strip()
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    app_id = os.environ.get("GEMINI_GATE_APP_ID", "").strip()
    private_key = os.environ.get("GEMINI_GATE_PRIVATE_KEY", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()

    if not repo_full_name or "/" not in repo_full_name:
        sys.exit("gemini-gate: GITHUB_REPOSITORY must be set to owner/repo")
    if not event_name or not event_path or not os.path.isfile(event_path):
        sys.exit("gemini-gate: GITHUB_EVENT_NAME and existing GITHUB_EVENT_PATH are required")
    if not app_id or not private_key:
        sys.exit("gemini-gate: GEMINI_GATE_APP_ID and GEMINI_GATE_PRIVATE_KEY are required")

    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    gh, numeric_app_id, gate_bot_id = mint_installation_client(app_id, private_key, repo_full_name)
    comment_gh = GitHubClient(github_token) if github_token else None
    pr_numbers = resolve_target_pr_numbers(gh, repo_full_name, event_name, event)
    if not pr_numbers:
        print(f"gemini-gate: no target open pull request for {event_name}; nothing to do.")
        return 0

    root = Path(__file__).resolve().parents[1]
    ignore_patterns = load_gemini_ignore_patterns(root / ".gemini" / "config.yaml")

    for num in pr_numbers:
        ctx = fetch_pr_context(gh, repo_full_name, num, gate_app_bot_id=gate_bot_id)
        if ctx.state != "open":
            print(f"gemini-gate: PR #{num} is {ctx.state}; skipping.")
            continue
        decision = evaluate_pr(
            ctx,
            gate_app_bot_id=gate_bot_id,
            gemini_ignore_patterns=ignore_patterns,
        )
        apply_decision(
            gh,
            repo_full_name,
            ctx,
            decision,
            gate_app_id=numeric_app_id,
            comment_gh=comment_gh,
        )
        print(
            f"gemini-gate: PR #{num} ({ctx.head_sha[:8]}) -> "
            f"status={decision.check_status}, check={decision.conclusion}, "
            f"trigger_gemini={decision.request_gemini_review}, review={decision.review_action}: {decision.title}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
