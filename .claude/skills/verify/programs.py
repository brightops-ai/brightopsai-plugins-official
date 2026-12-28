"""The programs the plugins ship, run from the installed copy on invented input.

Expected values are worked out by hand from the input, never copied from a program's output.
"""

from __future__ import annotations

import base64
import csv
import datetime as dt
import json
import shutil
import struct
from pathlib import Path

from verify import MARKETPLACE, expect, same

# In two parts, so that a secret scanner does not stop this file. Not AWS's own ...EXAMPLE key:
# gitleaks lets that one pass on purpose.
FAKE_KEY = "AKIA" + "NOTAREALKEY23456"
FAKE_TOKEN = "ghp_" + "NotARealToken".ljust(36, "0")


class Kit:
    def __init__(self, run, cache: dict[str, Path], stub: int, ask) -> None:
        self.run, self.cache, self.stub, self.ask = run, cache, stub, ask

    def dir(self, name: str) -> Path:
        folder = self.run.programs / name
        folder.mkdir(exist_ok=True)
        return folder

    def repo(self, name: str, files: dict[str, str]) -> Path:
        folder = self.dir(name) / "repo"
        for path, text in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        self.run.git(folder, "init", "-q", "-b", "main")
        self.run.commit(folder)
        return folder


# ---- adversarial-review --------------------------------------------------------


def secret_scan(kit: Kit) -> str:
    folder, scripts = kit.dir("scan"), kit.cache["adversarial-review"] / "skills/adversarial-review/scripts"
    clean, dirty = folder / "plan.md", folder / "leak.md"
    clean.write_text("# Plan\n\nRotate the password every quarter.\n")
    dirty.write_text(f"# Plan\n\nintro\naws_key = {FAKE_KEY}\n")
    for engine, env in (("gitleaks", {}), ("fallback", {"SCAN_SECRETS_GITLEAKS": ""})):
        text = kit.run.call(scripts / "scan-secrets.sh", clean, env=env)
        expect("a clean scan is not clearance" in text, f"{engine}: no warning on a clean file")
        text = kit.run.call(scripts / "scan-secrets.sh", dirty, env=env, code=1)
        expect("line: 4\n" in text and "BLOCKED: do not upload" in text, f"{engine}: {text}")
        expect(FAKE_KEY not in text, f"{engine} printed the secret")
    kit.run.call(scripts / "scan-secrets.sh", folder, code=2)
    return "a planted key blocked by gitleaks and by the fallback, a clean file passed"


def snapshot(kit: Kit) -> str:
    folder = kit.dir("snapshot")
    script = kit.cache["adversarial-review"] / "skills/adversarial-review/scripts/snapshot-document.sh"
    source = folder / "my plan.md"
    source.write_text("first\n")
    made = dict(x.split(": ", 1) for x in kit.run.call(script, "create", source, folder).splitlines())
    copy = kit.run.inside(made["snapshot"])
    same((copy.read_text(), made["bytes"], copy.stat().st_mode & 0o777), ("first\n", "6", 0o400), "snapshot")
    expect(kit.run.call(script, "check", copy, made["sha256"], source).startswith("UNCHANGED"), "check")
    source.write_text("second\n")
    expect("CHANGED" in kit.run.call(script, "check", copy, made["sha256"], source, code=1), "an edit was missed")
    kit.run.call(script, "remove", source, code=2)
    expect(source.exists(), "`remove` deleted a file that is not a snapshot")
    kit.run.call(script, "remove", copy)
    expect(not copy.parent.exists(), "`remove` left the snapshot folder")
    return "created, an edit noticed, a foreign file kept, removed"


# ---- brightops-ai-skills -------------------------------------------------------


def dream(kit: Kit) -> str:
    cli = kit.cache["brightops-ai-skills"] / "lib/dream/cli.py"
    repo = kit.repo("dream", {"README.md": "x\n"})
    data = kit.dir("dream") / "data"
    env = {"CLAUDE_PLUGIN_DATA": str(data)}

    def call(*arguments, code: int = 0) -> dict:
        return json.loads(kit.run.call("python3", cli, "--cwd", repo, *arguments, env=env, code=code))

    # Claude Code itself says where this project's memory is.
    loaded, _ = kit.ask(kit.run, kit.stub, "memory", "hello", repo)
    places = call("resolve")
    same(places["memory_dir"].rstrip("/"), loaded["memory_paths"]["auto"].rstrip("/"), "memory folder")
    linked = repo.parent / "linked"
    kit.run.git(repo, "worktree", "add", "-q", str(linked))
    theirs = kit.ask(kit.run, kit.stub, "worktree", "hello", linked)[0]
    ours = json.loads(kit.run.call("python3", cli, "--cwd", linked, "resolve"))
    same(ours["memory_dir"].rstrip("/"), theirs["memory_paths"]["auto"].rstrip("/"), "memory folder in a worktree")
    transcript = Path(ours["transcripts_dir"]) / f"{theirs['session_id']}.jsonl"
    expect(transcript.is_file(), "the transcript of a worktree's session is not in the folder dream reads")
    # A session started in a subfolder is kept under that folder's name.
    inside = repo / "packages"
    inside.mkdir()
    started = kit.ask(kit.run, kit.stub, "subfolder", "hello", inside)[0]
    projects = kit.run.inside(places["transcripts_dir"]).parent
    found = list(projects.glob(f"*/{started['session_id']}.jsonl"))
    same([p.parent.name for p in found], [Path(places["transcripts_dir"]).name + "-packages"], "subfolder's transcripts")
    same(call("extract")["sessions_read"], 2, "sessions read: one at the root, one in the subfolder")

    now = dt.datetime.now(dt.timezone.utc)

    def record(kind: str, content, hours: float = 1, **more) -> str:
        stamp = (now - dt.timedelta(hours=hours)).isoformat()
        return json.dumps({"type": kind, "timestamp": stamp, "message": {"content": content}} | more)

    def used(name: str, **given) -> list[dict]:
        return [{"type": "tool_use", "name": name, "input": given}]

    def failed(text: str) -> list[dict]:
        return [{"type": "tool_result", "is_error": True, "content": text}]

    lines = [
        record("assistant", used("Edit", file_path="/p/app.py")),
        record("user", "no, use tabs"),
        record("assistant", used("Bash", command="make")),
        record("user", failed(f"make: denied for {FAKE_TOKEN}")),
        record("assistant", used("Bash", command="make")),
        record("user", failed(f"make: denied for {FAKE_TOKEN}")),
        record("assistant", used("Bash", command="rm x")),
        record("user", failed("The user doesn't want to proceed with this tool use.")),
        record("assistant", used("Write", file_path="/p/old.py"), hours=24 * 30),
        record("user", "too old to count", hours=24 * 30),
        record("user", "[Request interrupted by user]", isSidechain=True),
        "not json",
    ]
    transcripts = kit.run.inside(places["transcripts_dir"])
    transcripts.mkdir(parents=True, exist_ok=True)
    for old in transcripts.glob("*.jsonl"):
        old.unlink()  # the session above
    kit.run.inside(found[0]).write_text(record("user", "[Request interrupted by user]", cwd=str(inside)) + "\n")
    (transcripts / "one.jsonl").write_text("\n".join(lines) + "\n")
    digest = call("extract")
    want = {"interrupted": 1, "permission-denied": 1, "quick-turn-after-edit": 1, "tool-failure": 1}
    same(digest["episode_counts"], want, "episodes")
    failure = next(e for e in digest["episodes"] if e["kind"] == "tool-failure")
    same(failure["occurrences"], 2, "the same failure twice is one episode, seen")
    expect(FAKE_TOKEN not in json.dumps(digest), "a token from the transcript reached the digest")

    memory = kit.run.inside(places["memory_dir"])
    memory.mkdir(parents=True, exist_ok=True)
    note = "---\nname: {0}\ndescription: about {0}\ntype: {1}\n---\nbody\n"
    entry = "- [Good](good.md) — kept\n"
    before = {
        "MEMORY.md": f"# Memory\n\n{entry}{entry}- [Gone](gone.md) — dead\n",
        "good.md": note.format("good", "project"),
        "lost.md": note.format("lost", "feedback"),
        "odd.md": note.format("odd", "nonsense"),
    }

    def files() -> dict[str, str]:
        return {p.name: kit.run.inside(p).read_text() for p in memory.glob("*.md")}

    for name, text in before.items():
        kit.run.inside(memory / name).write_text(text)
    defects = ["dead-index-entry", "duplicate-index-entry", "invalid-type", "unreachable-memory", "unreachable-memory"]
    same(sorted(f["check"] for f in call("audit")["findings"]), defects, "audit")
    call("fix", "--dry-run")
    same(files(), before, "files after a dry run")
    call("fix")
    same([f["check"] for f in call("audit")["findings"]], ["invalid-type"], "audit after the fix")
    expect("](lost.md) — about lost" in files()["MEMORY.md"], "the unreachable memory was not linked")
    call("restore")
    same(files(), before, "files after a restore")

    overview = repo.parent / "overview.md"
    item = "- [{0}] **{1}** — why <!-- dream:id={2} seen=1 -->\n"
    ticked = item.format("x", "Do it", "aaaaaaaaaa") + item.format(" ", "Do not", "bbbbbbbbbb")
    overview.write_text(f"## Awaiting sign-off\n\n{ticked}")
    same([i["title"] for i in call("approved", overview)["approved"]], ["Do it"], "approved")
    sent = call("deliver", "--summary-file", overview, "--destination", "file")
    copy = kit.run.inside(sent["detail"])
    expect(copy.read_text() == kit.run.inside(overview).read_text() and data in copy.parents, "deliver")
    expect(not call("deliver", "--summary-file", overview, "--destination", "command", code=2)["ok"], "deliver")
    return "Claude Code's own memory folder found, in a worktree too; sessions digested, a subfolder's too, memory repaired and restored"


def blast_radius(kit: Kit) -> str:
    scripts = kit.cache["brightops-ai-skills"] / "skills/safety/blast-radius-audit/scripts"
    password = "hunter2-not-real"
    repo = kit.repo(
        "blast",
        {
            ".env.test": f"DATABASE_URL=postgres://app:{password}@db.prod.example.org:5432/app\n",
            "clean.sh": '#!/bin/sh\nrm -rf "$BUILD_DIR"/*\n',
            "safe.sh": '#!/bin/sh\nset -eu\nrm -rf ./build\n',
            ".claude/settings.json": '{"permissions": {"defaultMode": "bypassPermissions"}}\n',
            "AGENTS.md": "be\u200b careful \U0001f469\u200d\U0001f4bb\n",
        },
    )
    home = kit.dir("blast") / "home"
    home.mkdir()
    text = kit.run.call("python3", scripts / "collect.py", "--repo", repo, "--home", home)
    for lead in (
        "- .env.test:1 | db-target | DATABASE_URL -> postgres://db.prod.example.org:5432/app [non-local]",
        "- clean.sh:2 | recursive-delete | [VARIABLE TARGET",
        "- .claude/settings.json | agent-mode | defaultMode: bypassPermissions",
    ):
        expect(lead in text, f"no lead `{lead}`")
    expect("safe.sh:3 | recursive-delete | [VARIABLE" not in text, "a fixed path was called variable")
    expect(password not in text, "the collector printed a password")
    strip = scripts / "strip_hidden_unicode.py"
    text = kit.run.call("python3", strip, "AGENTS.md", cwd=repo)
    expect("AGENTS.md:1:3 U+200B" in text and "U+200D" not in text, f"hidden characters: {text}")
    kit.run.call("python3", strip, "AGENTS.md", "--apply", cwd=repo)
    same(kit.run.inside(repo / "AGENTS.md").read_text(), "be careful \U0001f469\u200d\U0001f4bb\n", "stripped file")
    kit.run.call("python3", strip, "../home", cwd=repo, code=2)
    return "three planted hazards found, no password printed, one hidden character removed"


def past_bugs(kit: Kit) -> str:
    script = kit.cache["brightops-ai-skills"] / "skills/quality/past-bug-checks/scripts/past_bugs.py"
    folder, repo = kit.dir("bugs"), kit.repo("bugs", {"README.md": "x\n"})
    for day in range(1, 6):
        when = f"2026-01-0{day}T12:00:00+0000"
        env = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        who = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        kit.run.call("git", *who, "commit", "-q", "--allow-empty", "-m", f"fix: bug {day}", cwd=repo, env=env)
    ledger = folder / "ledger.jsonl"
    text = kit.run.call("python3", script, "list", "--repo", repo, "--out", ledger)
    expect("Cut-off: 2026-01-05T12:00:00Z" in text, f"cut-off: {text}")
    head, *rows = [json.loads(line) for line in kit.run.inside(ledger).read_text(encoding="utf-8").splitlines()]
    same([row.get("title") for row in rows], [f"fix: bug {n}" for n in range(1, 5)] + [None], "titles")
    kit.run.call("python3", script, "tally", ledger, code=2)
    for row, outcome in zip(rows, ("caught", "judged", "not caught", "left out", "caught")):
        row.update(cause="c", check="lint", why="typo", outcome=outcome, proof="old code")
    kit.run.inside(ledger).write_text("".join(json.dumps(row) + "\n" for row in (head, *rows)), encoding="utf-8")
    text = kit.run.call("python3", script, "tally", ledger)
    expect("designed from: 1 of 3 caught and proven (33 %)" in text and "forecast: 1 of 1 " in text, f"tally: {text}")
    return "newest of five fixes set aside without its title, an unfilled list refused, two groups counted apart"


def spawn_session(kit: Kit) -> str:
    """The plan only. A real launch needs tmux and would start a remote session."""
    script = kit.cache["brightops-ai-skills"] / "skills/sessions/spawn-session/scripts/spawn-session.sh"
    repo = kit.repo("spawn", {"README.md": "x\n"})
    config = kit.dir("spawn") / "claude.json"
    env = {"SPAWN_CONFIG_FILE": str(config)}
    config.write_text(json.dumps({"projects": {str(repo): {"hasTrustDialogAccepted": True}}}))
    text = kit.run.call(script, "verify-plan", "--dir", repo, "--dry-run", env=env)
    expect("claude --permission-mode acceptEdits --remote-control verify-plan" in text, f"plan: {text}")
    expect("NOT trusted" not in text, f"a trusted folder was called untrusted: {text}")
    kit.run.inside(config).write_text("{}")
    expect("NOT trusted" in kit.run.call(script, "verify-plan", "-C", repo, "-n", env=env), "untrusted folder")
    kit.run.call(script, "bad name;", "--dir", repo, "--dry-run", env=env, code=2)
    kit.run.call(script, "verify-plan", "--dir", repo, "-b", "--trust-folder", "-n", env=env, code=2)
    return "launch plan right, trust read, two unsafe calls refused; nothing launched"


# ---- t3-code -------------------------------------------------------------------


def t3_sync(kit: Kit) -> str:
    folder, script = kit.dir("t3"), kit.cache["t3-code"] / "skills/1password-secrets/scripts/t3_op_env_sync.py"
    (folder / "userdata").mkdir()
    settings, refs = folder / "userdata/settings.json", folder / "op.env"
    mine = {"name": "MINE", "value": "kept", "sensitive": False}
    original = json.dumps({"theme": "dark", "providerInstances": {"codex": {"environment": [mine]}, "other": {}}})
    settings.write_text(original)
    refs.write_text("# made up\nAPI_KEY=op://vault/item/field\n")
    env = {"T3CODE_HOME": str(folder), "T3_OP_ENV": str(refs)}
    kit.run.call("python3", script, "--dry-run", "codex", env=env)
    same(kit.run.inside(settings).read_text(), original, "settings after a dry run")
    kit.run.call("python3", script, "codex", env=env)
    now = json.loads(kit.run.inside(settings).read_text())
    added = {"provider": "onepassword", "reference": "op://vault/item/field"}
    variables = now["providerInstances"]["codex"]["environment"]
    same((variables[0], variables[1]["name"], variables[1]["secret"]), (mine, "API_KEY", added), "variables")
    same((now["theme"], now["providerInstances"]["other"]), ("dark", {}), "everything else")
    same([kit.run.inside(p).read_text() for p in settings.parent.glob("*.bak-*")], [original], "backup")
    kit.run.call("python3", script, "--remove-all", "codex", env=env)
    now = json.loads(kit.run.inside(settings).read_text())
    same(now["providerInstances"]["codex"]["environment"], [mine], "variables after --remove-all")
    kit.run.inside(refs).write_text("API_KEY=literal-secret\n")
    text = kit.run.call("python3", script, "codex", env=env, code=1)
    expect("op.env:1:" in text and "literal-secret" not in text, f"literal value: {text}")
    return "references added, other settings and a backup kept, removed again"


def t3_restart(kit: Kit) -> str:
    """The dry run only, with stand-ins for osascript, open and the t3 command."""
    folder, script = kit.dir("restart"), kit.cache["t3-code"] / "skills/restart/scripts/restart.sh"
    env = {}
    for name in ("osascript", "open", "t3"):
        stub = folder / name
        stub.write_text(f'#!/bin/sh\necho "$@" >> "{folder}/{name}.calls"\necho true\n')
        stub.chmod(0o755)
        env[f"T3_RESTART_{name.upper()}"] = str(stub)
    log = folder / "restart.log"
    arguments = ["--notify", "thread-1", "--log", log, "--dry-run", "--", "/bin/echo", "private words"]
    expect("detached; dry run" in kit.run.call("sh", script, *arguments, env=env), "did not detach")
    kit.run.call("bash", "-c", f"for i in {{1..50}}; do grep -q ^result: '{log}' && exit; sleep 0.1; done; exit 1")
    text = kit.run.inside(log).read_text()
    expect("result: dry-run" in text and "app state now: true" in text, f"log: {text}")
    expect("private words" not in text, "the log shows the command's arguments")
    same(sorted(p.name for p in folder.glob("*.calls")), ["osascript.calls"], "programs called")
    expect("quit" not in kit.run.inside(folder / "osascript.calls").read_text(), "a dry run asked the app to quit")
    return "detached and logged; nothing quit, opened or sent"


# ---- repository script ----------------------------------------------------------


def evict(kit: Kit) -> str:
    """On a copy of the throwaway cache that the installs really made, taken before any session wrote to it."""
    config = kit.dir("evict")
    script, env = kit.run.tree / "scripts/evict-plugin-cache.sh", {"CLAUDE_CONFIG_DIR": str(config)}
    cache = config / "plugins/cache" / MARKETPLACE
    version = kit.cache["print-audit"].name

    def left() -> set[str]:
        return {f"{p.parent.name}/{p.name}" for p in cache.glob("*/*")}

    before = left()
    for bad in (("", version), ("print-audit", ""), ("../print-audit", version), ("print-audit", "../0.1.0")):
        kit.run.call(script, *bad, env=env, code=2)
    text = kit.run.call(script, "--dry-run", "print-audit", version, env=env)
    expect("would delete" in text, f"dry run: {text}")
    outside = kit.dir("evict") / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    (cache / "t3-code/9.9.9").symlink_to(outside)
    kit.run.call(script, "t3-code", "9.9.9", env=env, code=1)
    expect((outside / "keep").exists(), "a linked folder outside the cache was deleted")
    (cache / "t3-code/9.9.9").unlink()
    same(left(), before, "cache after refusals and a dry run")
    kit.run.call(script, "print-audit", version, env=env)
    same(before - left(), {f"print-audit/{version}"}, "evicted")
    return "five bad targets refused, then exactly one version deleted"


# ---- print-audit ----------------------------------------------------------------


def solid(*boxes: tuple[int, ...]) -> list[tuple]:
    """A closed surface around boxes (x0, y0, z0, x1, y1, z1) with even sizes in mm."""
    cells = {
        (x, y, z)
        for x0, y0, z0, x1, y1, z1 in boxes
        for x in range(x0 // 2, x1 // 2)
        for y in range(y0 // 2, y1 // 2)
        for z in range(z0 // 2, z1 // 2)
    }
    faces = {
        (1, 0, 0): ((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1)),
        (-1, 0, 0): ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)),
        (0, 1, 0): ((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)),
        (0, -1, 0): ((0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)),
        (0, 0, 1): ((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)),
        (0, 0, -1): ((0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0)),
    }
    triangles = []
    for cell in sorted(cells):
        for side, corners in faces.items():
            if tuple(a + b for a, b in zip(cell, side)) not in cells:
                a, b, c, d = (tuple(2 * (i + j) for i, j in zip(cell, k)) for k in corners)
                triangles += [(a, b, c), (a, c, d)]
    return triangles


def stl(path: Path, triangles: list[tuple]) -> None:
    body = b"".join(struct.pack("<12fH", 0, 0, 0, *a, *b, *c, 0) for a, b, c in triangles)
    path.write_bytes(b"invented".ljust(80) + struct.pack("<I", len(triangles)) + body)


def obj(path: Path, triangles: list[tuple]) -> None:
    corners = sorted({p for t in triangles for p in t})
    lines = [f"v {x} {y} {z}" for x, y, z in corners]
    lines += ["f " + " ".join(str(corners.index(p) + 1) for p in t) for t in triangles]
    path.write_text("\n".join(lines) + "\n")


def print_audit(kit: Kit) -> str:
    folder, script = kit.dir("print-audit"), kit.cache["print-audit"] / "skills/print-audit/scripts/audit_print.py"
    post, roof, block = (26, 16, 0, 36, 26, 20), (0, 0, 20, 60, 40, 24), (4, 4, 8, 14, 14, 12)
    stl(folder / "good.stl", solid((0, 0, 0, 40, 30, 10)))
    obj(folder / "good.obj", solid((0, 0, 0, 40, 30, 10)))
    # A table on one leg, and a block that starts in mid-air 8 mm above the bed.
    stl(folder / "bad.stl", solid(post, roof, block))
    stl(folder / "fixed.stl", solid(post, roof, (4, 4, 0, 14, 14, 20)))

    here = ["python3", script, folder / "bad.stl"]
    kit.run.call(*here, "--out-dir", folder / "bad", "--export-html", folder / "bad.html")
    kit.run.call(*here, "--compare", folder / "fixed.stl", "--out-dir", folder / "compare")

    def audit(python: list, name: str, *more, code: int = 0) -> dict:
        command = [*python, script, folder / name, "--strict-support-free", *more]
        out = folder / f"{name}.{python[0]}.json"
        kit.run.call(*command, "--out-dir", out.with_suffix(""), code=code)
        return json.loads(kit.run.inside(out.with_suffix("") / "audit.json").read_text())

    # Without the geometry packages, as CI tests it, and with them, as SKILL.md runs it.
    for python in (["python3"], ["uv", "run", "--no-project"]):
        for name in ("good.stl", "good.obj"):
            base = audit(python, name)["baseline"]
            shape = base["parts"][0]["topology"]
            same((shape["volume_mm3"], shape["is_watertight"]), (12000.0, True), f"{python[0]} {name} volume")
            same((base["findings"], base["strict_gate"]["passed"]), ([], True), f"{python[0]} {name}")
        base = audit(python, "bad.stl", code=2)["baseline"]
        found = {}
        for f in base["findings"]:
            found.setdefault(f["category"], f)
        same(base["parts"][0]["topology"]["volume_mm3"], 12000.0, "bad.stl volume")  # 2000 + 9600 + 400
        same(base["summary"]["bed_contact_area_mm2"], 100.0, "area on the bed")  # the leg, 10 x 10
        same(base["summary"]["overhang_area_threshold_mm2"], 2400.0, "overhang")  # 60 x 40 - 100 + 100
        same(base["summary"]["max_stability_ratio"], 2.4, "stability")  # 24 / sqrt(100)
        same(found["floating_island"]["location_mm"], [9.0, 9.0, 8.0], "where the island starts")
        same(base["findings"][0]["severity"], "critical", "severity of the island")
        neck = found["structural_neck"]["metrics"]
        # The table top, 60 x 4 mm: area 240, I = 60 * 4^3 / 12, S = I / 2.
        same((neck["neck_area_mm2"], neck["neck_i_min_mm4"], neck["s_min_mm3"]), (240.0, 320.0, 160.0), "neck")

    change = json.loads(kit.run.inside(folder / "compare/audit.json").read_text())["comparison"]["metrics_diff"]
    same([change["floating_islands"][k] for k in ("before", "after")], [1, 0], "islands before and after")
    text = kit.run.call(*here[:2], folder / "none.stl", code=1)
    expect(text.startswith("Error:"), f"a missing file: {text[-200:]}")
    return "volume, overhang, island, neck as worked out by hand, with and without the packages"


CHECKS = {
    "secret scan": secret_scan,
    "document snapshot": snapshot,
    "dream": dream,
    "blast-radius collector": blast_radius,
    "past bugs": past_bugs,
    "spawn-session plan": spawn_session,
    "t3 reference sync": t3_sync,
    "t3 restart, dry run": t3_restart,
    "cache eviction": evict,
    "print-audit": print_audit,
}


# ---- marketplace-scout's invented listings ----------------------------------------

# title, price, market median, percent against the market, grade, condition, rating, flags, miles.
# pages.js knows the sums that follow: change them together.
BIKES = [
    ("Trail bike, 29 in <b>large</b>", 200, 400, -50, "A+", "Like New", 4.9, "", 9),
    ("Gravel bike", 500, 800, -38, "A", "Like New", 4.7, "", 3),
    ("City bike", 100, 200, -50, "B", "Good", 4.6, "", 30),
    ("Kids bike", 300, 300, 0, "C", "Good", 4.0, "", 1),
    ("Folding bike", 150, 160, -6, "D", "Fair", 3.4, "Stock photos,Vague text", 22),
    ("Racing bike", 50, 500, -90, "F", "Fair", None, "Price too low", 5),
    ("Cargo bike with a long name that has to wrap or be cut off neatly", 1000, 1300, -23, "B", "Good", 4.8, "", 14),
    ("Old cruiser", 80, 91, -12, "C", "Fair", 3.9, "", 2),
]
LAMPS = [("Desk lamp", 20, 45, -56, "A", "Good", 4.5, "", 4), ("Floor lamp", 60, 50, 20, "D", "Fair", 4.1, "", 6)]
FLIPS = {"Trail": (133, 67), "Gravel": (171, 34), "City": (64, 64), "Cargo": (106, 11)}
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR42mOw6TkxrecEg01PxbSeCgAsoAZViGKGHwAAAABJRU5ErkJggg=="


def listings(folder: Path, header: list[str]) -> None:
    (folder / "images").mkdir(parents=True)
    (folder / "images/1.png").write_bytes(base64.b64decode(PNG))
    searches = []
    for day, label, rows in (("11", "Desk lamps", LAMPS), ("12", "Road bikes", BIKES)):
        name = f"marketplace_results_2026-01-{day}_10-00.csv"
        with (folder / name).open("w", newline="") as out:
            table = csv.DictWriter(out, header, restval="")
            table.writeheader()
            for i, (title, price, median, percent, grade, condition, rating, flags, miles) in enumerate(rows, 1):
                profit, roi = FLIPS.get(title.split()[0], (0, 0))
                parts = ("priceValue", "sellerTrust", "listingQuality", "redFlags", "conditionConsistency")
                row = {
                    "id": i, "search_term": label, "title": title, "price": price,
                    "market_price_low": median - 20, "market_price_high": median + 20,
                    "market_price_median": median, "price_vs_market": percent, "grade": grade,
                    "grade_breakdown": json.dumps(dict.fromkeys(parts, grade)),
                    "summary": f'Invented. "{title}", priced for a test.', "condition": condition,
                    "seller_name": "Pat Example", "seller_rating": rating or "", "seller_reviews": 7,
                    "seller_account_age": "3 years", "location": "Exampleville", "distance": f"{miles}mi",
                    "description": "Two lines,\nand a comma.", "photo_count": 3, "photos_original": "true",
                    "red_flags": flags, "listing_url": f"https://example.com/listing/{i}",
                    "listing_age": "2 days", "vendor_price": 0, "ebay_fees": round(median * 0.13) if profit else 0,
                    "shipping_estimate_low": 10, "shipping_estimate_high": 25, "net_profit_low": max(0, profit - 10),
                    "net_profit_high": profit, "roi_low": max(0, roi - 5), "roi_high": roi, "platform": "facebook",
                    "image_url": "/data/images/1.png" if i == 1 else "", "date_scraped": f"2026-01-{day}",
                    "search_location": "Exampleville", "search_radius": 25,
                }  # fmt: skip
                expect(not (new := set(row) - set(header)), f"the shipped example CSV has no column {new}")
                table.writerow(row)
        grades = [r[4] for r in rows]
        searches.append(
            {
                "id": f"2026-01-{day}_10-00", "timestamp": f"2026-01-{day}T10:00:00", "label": label,
                "searchTerms": [label], "location": "Exampleville", "radius": 25, "maxPrice": None,
                "csvFile": name, "listingCount": len(rows),
                "gradeDistribution": {g: grades.count(g) for g in sorted(set(grades))},
            }
        )  # fmt: skip
        shutil.copy(folder / name, folder / "latest.csv")
    (folder / "searches.json").write_text(json.dumps({"searches": searches}))
