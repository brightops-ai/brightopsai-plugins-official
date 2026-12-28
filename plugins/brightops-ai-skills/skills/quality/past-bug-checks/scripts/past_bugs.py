#!/usr/bin/env python3
"""List a repository's past bug fixes and count what new checks catch.

list   finds likely fix commits and writes a ledger, one JSON object per line. The newest
       fifth is set aside: id and date only, so nobody designs a check with it in mind.
tally  reads the filled-in ledger and prints the two groups apart.

Reads the repository, never changes it. Needs git; standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

FIX = re.compile(
    r"(?<![a-z])(?:(?:hot|bug)?-?fix(?:es|ed|ing|up)?|bugs?|revert(?:s|ed)?|regress(?:ion|ions|ed)?"
    r"|crash(?:es|ed|ing)?|broken|breaks?|unbreak|repair(?:s|ed)?|correct(?:s|ed)?|incorrect(?:ly)?"
    r"|wrong(?:ly)?|leak(?:s|ed|ing)?|deadlocks?|race condition|workaround)(?![a-z])",
    re.I,
)
FIX_IN_BODY = re.compile(r"^\s*fix(?:es|ed)?:?\s+(?:[\w./-]*#\d+|[0-9a-f]{7,}\b|https?://)", re.I | re.M)
OUTCOMES = ("caught", "judged", "not caught", "left out")
PROOFS = ("old code", "put back")
GROUPS = {"design": "Bugs the checks were designed from", "set aside": "Bugs set aside, the forecast"}
GIT_SECONDS = 300  # the log of a very large repository takes minutes
LAST_SECOND = 253402300799  # year 9999, the last one datetime can show


class Refused(Exception):
    pass


def clean(text: str) -> str:
    """One harmless line: no control, bidi or line-breaking character survives."""
    return " ".join("".join(" " if unicodedata.category(c)[0] == "C" or c in "\u2028\u2029" else c for c in text).split())


def git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=GIT_SECONDS, check=False,
        )  # fmt: skip
    except FileNotFoundError:
        raise Refused("git is not installed") from None
    except subprocess.TimeoutExpired:
        raise Refused(f"git {args[0]} took over {GIT_SECONDS} seconds; in a very large history use --since") from None
    if done.returncode:
        raise Refused("git: " + clean(done.stderr.decode("utf-8", "replace")))
    return done.stdout.decode("utf-8", "replace")


def iso(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def seconds(date: str) -> float:
    when = datetime.fromisoformat(re.sub(r"[zZ]$", "+00:00", date))
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def check_out(repo: Path, out: Path) -> Path:
    top = Path(git(repo, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    out = out.expanduser().absolute()
    out = out.parent.resolve() / out.name
    if os.path.lexists(out):
        raise Refused(f"{clean(str(out))} exists already; it may hold filled-in rows, so choose another name")
    if not out.parent.is_dir():
        raise Refused(f"the folder {clean(str(out.parent))} does not exist")
    if out.is_relative_to(top):
        try:
            git(top, "check-ignore", "-q", "--", str(out))
            ignored = ".git" not in out.relative_to(top).parts
        except Refused:
            ignored = False
        if not ignored:
            raise Refused("the ledger would be inside the repository; give a path outside it or one git ignores")
    return out


def list_bugs(args: argparse.Namespace) -> None:
    repo = Path(args.repo).expanduser()
    if git(repo, "rev-parse", "--is-inside-work-tree").strip() != "true":
        raise Refused("this is a bare repository; use a checkout of it")
    out = check_out(repo, Path(args.out))
    try:
        extra = re.compile(args.match, re.I) if args.match else None
    except re.error as error:
        raise Refused(f"--match is not a valid regular expression: {error}") from None
    try:
        git(repo, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    except Refused:
        raise Refused("the current branch has no commits yet") from None

    since = [f"--since={args.since}"] if args.since else []
    log = git(
        repo, "log", "-z", "--no-merges", "--no-show-signature", "--no-color", "--encoding=UTF-8",
        "--format=%H%n%ct%n%s%n%b", *since, "HEAD", "--",
    )  # fmt: skip
    commits = []
    for record in filter(None, log.split("\0")):
        commit, when, title, body = (record.split("\n", 3) + [""] * 3)[:4]
        when = min(max(int(when), 0), LAST_SECOND) if re.fullmatch(r"-?\d+", when) else 0
        likely = FIX.search(title) or FIX_IN_BODY.search(body) or (extra and extra.search(title + "\n" + body))
        commits.append((when, commit, clean(title)[:200], bool(likely)))
    found = sorted(c for c in commits if c[3])
    if not found:
        raise Refused(
            f"none of {len(commits)} commits looks like a fix. If the messages use other words or another "
            "language, add --match '<regular expression>'; --match . takes every commit"
        )

    # Everything from the cut-off second on is set aside, so a date alone decides the side.
    cutoff = found[-max(1, len(found) // 5)][0]
    rows = []
    for when, commit, title, _ in found:
        aside = when >= cutoff
        row = {"id": commit, "date": iso(when), "group": "set aside" if aside else "design"}
        row.update({} if aside else {"title": title})
        rows.append({**row, "cause": "", "outcome": "", "check": "", "proof": "", "why": ""})
    design = sum(row["group"] == "design" for row in rows)
    head = {"cutoff": iso(cutoff), "listed": {"design": design, "set aside": len(rows) - design}}
    with open(out, "x", encoding="utf-8", newline="\n") as ledger:
        for row in (head, *rows):
            ledger.write(json.dumps(row, ensure_ascii=False) + "\n")

    merges = int(git(repo, "rev-list", "--count", "--merges", *since, "HEAD", "--"))
    others = sum(when < cutoff and not likely for when, _, _, likely in commits)
    print(f"Likely fixes: {len(rows)} of {len(commits)} commits. Ledger: {clean(str(out))}")
    print(f"To design checks from: {design}. Set aside, without titles: {len(rows) - design}.")
    print(f"Cut-off: {iso(cutoff)}. A bug fixed at or after this moment is set aside, wherever it was found.")
    before = git(repo, "rev-list", "-1", f"--before={iso(cutoff - 1)}", "HEAD", "--").strip()
    if before:
        print("Design the checks in a copy from before the cut-off:")
        print(f"  git worktree add --detach <temp folder> {before}")
        aside = {row["id"] for row in rows if row["group"] == "set aside"}
        if early := len(aside & set(git(repo, "rev-list", before, "--").split())):
            print(f"Warning: commit dates are out of order, so this copy has {early} set-aside fix(es) in it.")
            print("  Its files and `git log` can give them away; say so with the forecast.")
    print("Not seen:")
    print(f"- {others} commits before the cut-off whose message does not say fix; some may be fixes")
    print(f"- {merges} merge commits (the commits they bring in are read), other branches, issues, review comments")
    if git(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
        print("- older history: this is a shallow clone. `git fetch --unshallow` gets the rest")
    if not design:
        print("Warning: all fixes have the same date, so none is left to design from. Was the history imported?")
    elif len(rows) - design < 10:
        print("Warning: few bugs are set aside, so their number will say little.")


def read_ledger(path: Path) -> tuple[dict, list[tuple[int, dict]]]:
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(f"cannot read the ledger: {clean(str(error))}") from None
    rows = []
    for number, line in enumerate(lines, 1):
        if line.strip():
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            if not isinstance(row, dict):
                raise Refused(f"line {number} is not a JSON object")
            rows.append((number, row))
    try:
        head = rows[0][1]
        seconds(head["cutoff"])
        head["listed"] = {group: int(head["listed"][group]) for group in GROUPS}
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        raise Refused("line 1 must be the one `list` wrote, with the cut-off date") from None
    return head, rows[1:]


def row_problem(row: dict, cutoff: float) -> str:
    def text(key: str) -> str:
        return clean(row[key]) if isinstance(row.get(key), str) else ""

    outcome = text("outcome")
    if not text("id"):
        return "no id"
    try:
        group = "set aside" if seconds(text("date")) >= cutoff else "design"
    except (ValueError, OverflowError):
        return "the date is missing or not like 2026-01-31T12:00:00Z"
    if row.get("group") != group:
        return f'by its date the group is "{group}"'
    if outcome not in OUTCOMES:
        return "not filled in: outcome must be one of " + ", ".join(OUTCOMES)
    if outcome == "left out":
        return "" if text("why") else "left out without a why"
    if not text("cause"):
        return "no cause"
    if outcome in ("caught", "judged") and not text("check"):
        return f"{outcome} without a check"
    if outcome == "caught" and text("proof") not in PROOFS:
        return 'caught without a proof ("old code" or "put back"); if it was not run, it is "judged"'
    return ""


def tally(args: argparse.Namespace) -> None:
    head, rows = read_ledger(Path(args.ledger).expanduser())
    cutoff = seconds(head["cutoff"])
    problems, seen = [], set()
    counts = {group: dict.fromkeys(OUTCOMES, 0) for group in GROUPS}
    commits = dict.fromkeys(GROUPS, 0)
    for number, row in rows:
        if args.design_only and row.get("group") == "set aside":
            continue
        problem = row_problem(row, cutoff)
        if not problem and row["id"] in seen:
            problem = "this id is listed twice"
        if problem:
            problems.append(f"line {number}: {problem}")
            continue
        seen.add(row["id"])
        counts[row["group"]][clean(row["outcome"])] += 1
        commits[row["group"]] += bool(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", row["id"]))
    shown = [group for group in GROUPS if not (args.design_only and group == "set aside")]
    if not problems:
        for group in shown:
            if commits[group] < head["listed"][group]:
                problems.append(f'rows are gone from "{group}": mark them "left out" with a why instead')
    if problems:
        more = [f"and {len(problems) - 20} more"] if len(problems) > 20 else []
        raise Refused("\n".join([f"no count, {len(problems)} problem(s):", *problems[:20], *more]))

    for group in shown:
        n = counts[group]
        bugs = sum(n.values()) - n["left out"]
        share = 100 * n["caught"] / bugs if bugs else 0
        percent = "no bugs" if not bugs else "under 1 %" if 0 < share < 1 else f"{share:.0f} %"
        print(
            f"{GROUPS[group]}: {n['caught']} of {bugs} caught and proven ({percent}); "
            f"{n['judged']} judged, not run; {n['not caught']} not caught; {n['left out']} left out"
        )
        if group == "set aside" and bugs < 10:
            print("So few set-aside bugs say little about the future: give the counts, not the percentage.")
    if args.design_only:
        print("Not finished: the set-aside bugs are not scored, so there is no forecast yet.")


def main() -> int:
    parser = argparse.ArgumentParser(description="List past bug fixes and count what new checks catch.")
    commands = parser.add_subparsers(dest="command", required=True)
    find = commands.add_parser("list", help="write a ledger of likely fixes, the newest fifth without titles")
    find.add_argument("--repo", default=".", help="the repository; its checked-out branch is read")
    find.add_argument("--out", required=True, help="new ledger file, outside the repository or git-ignored")
    find.add_argument("--match", help="regular expression for messages that also mean a fix")
    find.add_argument("--since", help="ignore commits before this date")
    find.set_defaults(run=list_bugs)
    count = commands.add_parser("tally", help="count a filled-in ledger, the two groups apart")
    count.add_argument("ledger")
    count.add_argument("--design-only", action="store_true", help="count before the set-aside bugs are scored")
    count.set_defaults(run=tally)
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        args.run(args)
    except (Refused, OSError) as error:
        print(f"past_bugs: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
