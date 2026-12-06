#!/usr/bin/env python3
"""Trusted evaluator for the Gemini Code Assist PR review gate.

Runs exclusively from `main` inside `.github/workflows/gemini-gate.yml` using
credentials from the `main`-locked `gemini-gate` GitHub Environment. It:

1. Mints a short-lived GitHub App installation token (`openssl` RS256, stdlib
   only, no third-party packages or unpinned Actions).
2. Resolves the target pull request from `$GITHUB_EVENT_PATH` without trusting
   workflow artifacts or branch code.
3. Verifies that Google's `gemini-code-assist[bot]` (`type == "Bot"`,
   `id == 176961590` — never matched on login string alone, because a human
   GitHub account named `gemini-code-assist` exists) reviewed the exact current
   `head.sha` cleanly.
4. Refuses automatic `APPROVE` (and reports a `neutral` check run so human
   admin confirmation is required without deadlocking the `main` ruleset) when
   a PR modifies control-plane paths, paths hidden from Gemini's diff view
   (`.github/**`, `.gemini/**`, `ignore_patterns`), or binary/oversized files.
5. Posts the `Gemini review gate` Check Run under this GitHub App's own
   `integration_id` and submits or dismisses its `APPROVE` review bound to
   `commit_id = head.sha`.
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

CHECK_RUN_NAME = "Gemini review gate"
APPROVAL_MARKER = "<!-- brightops-gemini-gate:approved -->"

# Repository control-plane and security-boundary paths. Any PR touching one of
# these (as `filename` or `previous_filename` on rename) never receives an
# automatic `APPROVE`.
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

# Substrings in a Gemini review body that indicate a failed/skipped/capped run
# rather than a completed code review.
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


@dataclasses.dataclass(frozen=True)
class GateDecision:
    conclusion: str  # "success" | "neutral" | "failure"
    title: str
    summary: str
    review_action: str  # "approve" | "dismiss" | "noop"
    approval_body: str | None = None
    dismiss_review_ids: tuple[int, ...] = ()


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
    """Verify the review body is a genuine Gemini Code Assist review, not an error banner."""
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
    """Pure decision function for Check Run conclusion and `APPROVE` / `DISMISS`."""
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

    def _withhold(conclusion: str, title: str, summary: str) -> GateDecision:
        return GateDecision(
            conclusion=conclusion,
            title=title,
            summary=summary,
            review_action="dismiss" if active_gate_approvals else "noop",
            dismiss_review_ids=active_gate_approvals,
        )

    # 1. Trust boundary: same-repo branches authored by write/admin collaborators only.
    if (
        not ctx.head_repo_full_name
        or ctx.head_repo_full_name != ctx.base_repo_full_name
        or ctx.author_permission not in ("admin", "write")
    ):
        return _withhold(
            "neutral",
            f"External or non-writer PR ({sha8}) — human review required",
            (
                "Automatic Gemini approval is restricted to same-repository branches "
                "authored by maintainers with write/admin access. A human maintainer "
                "must review and approve this pull request."
            ),
        )

    # 2. Draft PRs wait until ready for review.
    if ctx.draft:
        return _withhold(
            "failure",
            f"Draft pull request ({sha8})",
            "Mark the pull request ready for review and comment `/gemini review`.",
        )

    # 3. Fail closed on empty or truncated diffs.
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

    # 4. Classify every touched path (both new path and previous path on renames).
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

    # 5. Whenever reviewable text files exist, require a valid Gemini review on head_sha.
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
            return _withhold(
                "failure",
                f"Awaiting Gemini Code Assist review on {sha8}",
                (
                    f"No completed `gemini-code-assist[bot]` (ID `{GEMINI_BOT_ID}`) review "
                    f"was found for head commit `{ctx.head_sha}`.\n\n"
                    "- On a newly opened PR, wait ~30 seconds for the automatic review.\n"
                    "- After pushing new commits, comment `/gemini review` on the PR."
                ),
            )

        latest_review = gemini_reviews_on_head[-1]
        ok_body, reason = is_valid_gemini_review_body(latest_review.body)
        if not ok_body:
            return _withhold(
                "failure",
                f"Gemini review did not complete cleanly on {sha8}",
                f"{reason}\n\nRe-run `/gemini review` on the pull request.",
            )

    # 6. Check unresolved Gemini review threads across the PR (including outdated ones).
    unresolved = [t for t in ctx.gemini_threads if not t.is_resolved]

    # 7. Control-plane, binary/oversized, or 100%-ignored diffs never get auto-APPROVE.
    #    Returning `neutral` (once any reviewable files have been reviewed by Gemini)
    #    avoids deadlocking the zero-bypass `main` ruleset while withholding `APPROVE`
    #    so classic branch protection requires deliberate human confirmation.
    if control_plane_hits or unreviewed_binary_or_large or not reviewable_files:
        reasons: list[str] = []
        if control_plane_hits:
            formatted = ", ".join(f"`{p}`" for p in control_plane_hits[:15])
            reasons.append(f"- **Control-plane / security-boundary files modified:** {formatted}")
        if unreviewed_binary_or_large:
            formatted = ", ".join(f"`{p}`" for p in unreviewed_binary_or_large[:15])
            reasons.append(f"- **Binary or patchless files not inspectable as text:** {formatted}")
        if not reviewable_files:
            reasons.append(
                "- **No Gemini-reviewable files in diff:** every modified path is excluded "
                "from Gemini Code Assist's diff view (`.github/workflows/**`, `.gemini/**`, "
                "or `.gemini/config.yaml` `ignore_patterns`)."
            )
        if unresolved:
            reasons.append(
                f"- **Unresolved Gemini threads:** {len(unresolved)} (the `main` ruleset "
                "blocks merge until every review conversation is resolved)."
            )
        return _withhold(
            "neutral",
            f"Human review required on {sha8} (auto-approval withheld)",
            (
                "Automatic `APPROVE` was withheld because this pull request modifies paths "
                "outside automated review authority:\n\n"
                + "\n".join(reasons)
                + "\n\nReview these changes manually before merging."
            ),
        )

    # 8. Normal reviewable PR with a clean Gemini review on head_sha.
    #    If Gemini posted inline threads, Ruleset `required_review_thread_resolution`
    #    blocks merging natively until every thread is resolved; we withhold `APPROVE`
    #    until 0 unresolved threads remain.
    if unresolved:
        paths = ", ".join(f"`{t.path}`" for t in unresolved[:10])
        return _withhold(
            "success",
            f"Gemini reviewed {sha8} ({len(unresolved)} unresolved thread(s))",
            (
                f"`gemini-code-assist[bot]` reviewed `{ctx.head_sha}` and left "
                f"**{len(unresolved)}** unresolved inline thread(s) ({paths}).\n\n"
                "- The `main` ruleset blocks merging until all review threads are resolved.\n"
                "- Fix the findings and run `/gemini review`, or resolve false-positive "
                "threads and comment `/gemini-gate` if you want an automatic `APPROVE`."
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
                "User-Agent": "brightops-gemini-gate/1.0",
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


def mint_installation_client(app_id: str, private_key_pem: str, repo_full_name: str) -> tuple[GitHubClient, int]:
    """Exchange App JWT for a repo-scoped installation token and resolve the App's Bot user ID."""
    owner, repo = repo_full_name.split("/", 1)
    app_jwt = mint_app_jwt(app_id, private_key_pem)
    jwt_client = GitHubClient(app_jwt)
    app_info = jwt_client.request("GET", "/app")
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
    return client, int(bot_user["id"])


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


def fetch_pr_context(gh: GitHubClient, repo_full_name: str, pr_number: int) -> PullRequestContext:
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

    author_perm = "none"
    if author_login and author.get("type") == "User":
        try:
            perm_data = gh.request(
                "GET",
                f"/repos/{owner}/{repo}/collaborators/{urllib.parse.quote(author_login)}/permission",
            )
            author_perm = str(perm_data.get("permission") or "none")
        except RuntimeError:
            author_perm = "none"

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
    )


def apply_decision(
    gh: GitHubClient,
    repo_full_name: str,
    ctx: PullRequestContext,
    decision: GateDecision,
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
        # Re-verify PR state and exact head SHA immediately before approving (TOCTOU guard).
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

    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    gh.request(
        "POST",
        f"/repos/{owner}/{repo}/check-runs",
        {
            "name": CHECK_RUN_NAME,
            "head_sha": ctx.head_sha,
            "status": "completed",
            "completed_at": now_iso,
            "conclusion": decision.conclusion,
            "output": {
                "title": decision.title[:255],
                "summary": decision.summary,
            },
        },
    )


def main() -> int:
    repo_full_name = os.environ.get("GITHUB_REPOSITORY", "").strip()
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    app_id = os.environ.get("GEMINI_GATE_APP_ID", "").strip()
    private_key = os.environ.get("GEMINI_GATE_PRIVATE_KEY", "").strip()

    if not repo_full_name or "/" not in repo_full_name:
        sys.exit("gemini-gate: GITHUB_REPOSITORY must be set to owner/repo")
    if not event_name or not event_path or not os.path.isfile(event_path):
        sys.exit("gemini-gate: GITHUB_EVENT_NAME and existing GITHUB_EVENT_PATH are required")
    if not app_id or not private_key:
        sys.exit("gemini-gate: GEMINI_GATE_APP_ID and GEMINI_GATE_PRIVATE_KEY are required")

    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    gh, gate_bot_id = mint_installation_client(app_id, private_key, repo_full_name)
    pr_numbers = resolve_target_pr_numbers(gh, repo_full_name, event_name, event)
    if not pr_numbers:
        print(f"gemini-gate: no target open pull request for {event_name}; nothing to do.")
        return 0

    root = Path(__file__).resolve().parents[1]
    ignore_patterns = load_gemini_ignore_patterns(root / ".gemini" / "config.yaml")

    for num in pr_numbers:
        ctx = fetch_pr_context(gh, repo_full_name, num)
        if ctx.state != "open":
            print(f"gemini-gate: PR #{num} is {ctx.state}; skipping.")
            continue
        decision = evaluate_pr(
            ctx,
            gate_app_bot_id=gate_bot_id,
            gemini_ignore_patterns=ignore_patterns,
        )
        apply_decision(gh, repo_full_name, ctx, decision)
        print(
            f"gemini-gate: PR #{num} ({ctx.head_sha[:8]}) -> "
            f"check={decision.conclusion}, review={decision.review_action}: {decision.title}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
