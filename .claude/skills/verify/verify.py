#!/usr/bin/env python3
"""Verify this marketplace on a throwaway copy of the working tree, uncommitted changes included.

  verify.py gates          every step of .github/workflows/ci.yml, read from that file
  verify.py use [--keep]   install every plugin in a throwaway Claude Code and use what they ship;
                           --keep leaves the two web pages and the browser running
  verify.py stop           stop and delete what --keep or a killed run left

Exit 0 only when nothing new is wrong. Logs and screenshots: .playwright-cli/verify/
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
SKILL = Path(__file__).resolve().parent
ROOT = SKILL.parents[2]
OUT = ROOT / ".playwright-cli" / "verify"
HOME = Path.home()
MARKETPLACE = "brightopsai-plugins-official"
REPO = f"brightops-ai/{MARKETPLACE}"
TOOLS = {"bats": "1.13.0", "shellcheck-py": "0.11.0.1"}

# Steps that only prepare the CI machine. Every other step is run as written, so a step added to
# ci.yml is run here too. One that cannot be run here fails instead of being skipped.
CI_SETUP = {
    "Checkout",
    "Set up Node.js",
    "Set up Python",
    "Isolate Claude config directory",
    "Install Claude Code CLI",
    "Install bats and shellcheck",
}
# macOS has bash 3.2, which lacks mapfile. The Gitleaks step first downloads a Linux binary:
# those commands do nothing here and the gitleaks on PATH is used.
CI_PRELUDE = r"""
type mapfile >/dev/null 2>&1 || mapfile() {
  local line i=0; eval "$2=()"
  while IFS= read -r line; do eval "$2[$i]=\$line"; i=$((i + 1)); done
}
curl() { :; }; tar() { :; }; sudo() { :; }; sha256sum() { cat; }
"""

NEEDED = ["sandbox-exec", "claude", "git", "gitleaks", "node", "npm", "uv"]
OFFLINE = {"npm_config_offline": "true", "UV_OFFLINE": "1"}

# Failures that were there before your change. Remove an entry when the bug is fixed.
KNOWN = {
    "dream-worktree": "in a linked git worktree `dream resolve` names a memory directory that "
    "Claude Code does not use",
    "dashboard-lint": "`npm run lint` has one error, react-hooks/set-state-in-effect in "
    "useListings.ts",
    "phone-list": "on a phone the dashboard's list of finds is 0 px high, so no listing can be seen "
    "(.app-shell and .app-main-area in global.css)",
    "active-style": "the chosen search tab and filter chips look like the others: SearchTabs.tsx and Sidebar.tsx "
    "set `active`, global.css styles `tab--active` and `chip--active`",
    "table-sort": "a second click on a dashboard column does not reverse the order (toggleSort in useListings.ts)",
    "vendor-zero": "a listing with vendor_price 0, as csv-schema.md asks for, shows a stray 0 in its details "
    "(DetailPanel.tsx)",
}

# Kernel-enforced. Home folders, other volumes and temp files cannot be read, except this run's own
# folder, the download cache, `tmp*` in the temp folder (macOS mktemp ignores TMPDIR) and the tools
# themselves. All but the tools can be written. No real app,
# 1Password or T3 Code command starts. {network} is empty only for package downloads, which run no code
# of this repository.
SANDBOX = """(version 1)(allow default)
{network}
(deny file-write*)
(deny file-read-data (subpath "/Users") (subpath "/Volumes") (subpath "/private/tmp") (subpath "{temp}")
  (subpath "/Library/Keychains"))
(allow file-read-data{tools})
(allow file-read-data file-write* (subpath "{run}") (subpath "{cache}") (subpath "/dev")
  (regex #"^{temp}/tmp"))
(deny process-exec* (subpath "/Applications") (literal "/usr/bin/open") (literal "/usr/bin/osascript")
  (literal "/usr/bin/security"){commands})
"""
NO_NETWORK = """(deny network*)
(allow network-bind network-inbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))
(allow network* (local unix-socket) (remote unix-socket))
(deny network-outbound (literal "/private/var/run/mDNSResponder"))"""

failures: list[str] = []
printing = threading.Lock()


def report(name: str, ok: bool, detail: str, seconds: float) -> None:
    with printing:
        print(f"{name:<34} {'ok  ' if ok else 'FAIL'} {seconds:4.0f}s  {detail}", flush=True)
        if not ok:
            failures.append(name)


def note(text: str) -> None:
    with printing:
        print(f"    {text}", flush=True)


def expect(ok: object, text: str) -> None:
    if not ok:
        raise AssertionError(text)


def same(got: object, want: object, what: str) -> None:
    expect(got == want, f"{what}: expected {want!r}, got {got!r}")


def known(key: str, still_wrong: bool) -> None:
    note(f"known: {KNOWN[key]}" if still_wrong else f"GONE, remove it from KNOWN: {KNOWN[key]}")


def check(name: str, body, *arguments: object) -> object:
    """Run one check and print one line for it. A failure does not stop the others."""
    began = time.monotonic()
    try:
        detail = body(*arguments)
    except Exception as error:  # noqa: BLE001 - whatever went wrong is the result
        kind = "" if isinstance(error, AssertionError) else f"{type(error).__name__}: "
        report(name, False, f"{kind}{error}", time.monotonic() - began)
        return None
    report(name, True, detail if isinstance(detail, str) else detail[0], time.monotonic() - began)
    return detail


class Run:
    """A throwaway copy of the working tree, and the processes and browser started for it."""

    def __init__(self, kind: str) -> None:
        self.state = OUT / f"{kind}.state.json"
        clean(self.state)
        self.tmp = Path(tempfile.mkdtemp(prefix="plugins-verify-")).resolve()
        self.session = ""
        self.pids: list[int] = []
        self.lock = threading.Lock()
        self.save()
        self.tree, self.home, self.config = (self.tmp / n for n in ("tree", "home", "config"))
        self.bin, self.programs = self.tmp / "bin", self.tmp / "programs"
        for folder in (self.home, self.config, self.bin, self.programs, self.tmp / "t"):
            folder.mkdir()
        real = [os.path.realpath(p) for c in ("op", "t3", "docker") if (p := shutil.which(c))]
        commands = "".join(f' (literal "{p}")' for p in real)
        entries = os.environ["PATH"].split(":")
        path = [p for p in entries if p.startswith("/") and not p.startswith(f"{HOME}/.claude/")]
        # A tool installed below the home folder: its PATH folder, and three levels down to where it lives.
        found = [Path(os.path.realpath(p)) for c in NEEDED if (p := shutil.which(c))]
        own = {Path(p) for p in path if Path(p).is_relative_to(HOME) and Path(p) != HOME}
        own |= {Path(*p.parts[: len(HOME.parts) + 3]) for p in found if p.is_relative_to(HOME)}
        temp = Path(tempfile.gettempdir()).resolve()
        self.cache = temp / "verify-marketplace-downloads"
        self.cache.mkdir(exist_ok=True)
        for name, network in (("offline", NO_NETWORK), ("fetch", "")):
            allowed = "".join(f' (subpath "{p}")' for p in sorted(own)) or ' (literal "/")'
            profile = SANDBOX.format(
                network=network, temp=temp, tools=allowed, run=self.tmp, cache=self.cache, commands=commands
            )
            (self.tmp / f"{name}.sb").write_text(profile)
        # Built up from nothing, so no key in the caller's environment can reach a check.
        self.env = {
            "HOME": str(self.home),
            "PATH": ":".join([str(self.bin), *path]),
            "TMPDIR": str(self.tmp / "t"),
            "LANG": "en_US.UTF-8",
            "CLAUDE_CONFIG_DIR": str(self.config),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_TMPDIR": str(self.tmp / "t"),
            "DISABLE_AUTOUPDATER": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PRINT_AUDIT_SLICER_PATH": "none",
            "BROWSER": "none",
            "npm_config_cache": str(self.cache / "npm"),
            "npm_config_update_notifier": "false",
            "UV_CACHE_DIR": str(self.cache / "uv"),
            "UV_PYTHON_INSTALL_DIR": str(self.cache / "python"),
            "UV_PYTHON_PREFERENCE": "only-managed",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        copy_tree(self.tree)
        self.git(self.tree, "init", "-q", "-b", "main")
        self.commit(self.tree)

    def save(self) -> None:
        self.state.write_text(
            json.dumps(
                {
                    "owner": os.getpid(),
                    "tmp": str(self.tmp),
                    "pids": self.pids,
                    "session": self.session,
                }
            )
        )

    def start(self, command, cwd=None, box="offline", env=None, out=None):
        process = subprocess.Popen(
            ["sandbox-exec", "-f", str(self.tmp / f"{box}.sb"), *map(str, command)],
            cwd=cwd or self.programs,
            env=self.env | ({} if box == "fetch" else OFFLINE) | (env or {}),
            stdin=subprocess.DEVNULL,
            stdout=out or subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            text=True,
        )
        with self.lock:
            self.pids.append(process.pid)
            self.save()
        return process

    def outcome(self, *command, **options) -> tuple[int, str]:
        """Run a command to its end."""
        process = self.start(command, **options)
        output = process.communicate(timeout=900)[0]
        return process.returncode, output

    def call(self, *command, code: int = 0, **options) -> str:
        """Run a command that must exit with `code`, and return its output."""
        got, output = self.outcome(*command, **options)
        words = " ".join(Path(str(c)).name for c in command[:4])
        expect(got == code, f"`{words}` exited {got}, not {code}: {output.strip()[-600:]}")
        return output

    def inside(self, path: str | Path) -> Path:
        """This script is not sandboxed itself. It follows a path that a program printed or could have
        replaced only if that, links resolved, is in this run's own folder."""
        real = Path(path).resolve()
        expect(real.is_relative_to(self.tmp), "a program named a path outside the throwaway folder")
        return real

    def git(self, where: Path, *arguments: str) -> str:
        who = ["-c", "user.name=verify", "-c", "user.email=verify@example.com"]
        return self.call("git", *who, "-c", "core.hooksPath=/dev/null", *arguments, cwd=where)

    def commit(self, where: Path) -> None:
        self.git(where, "add", "-A", "-f")
        self.git(where, "commit", "-q", "-m", "verify")

    def browser(self, *arguments: str) -> str:
        env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "USER") if k in os.environ}
        command = ["playwright-cli", f"-s={self.session}", *arguments]
        done = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=400)
        return done.stdout + done.stderr


def copy_tree(target: Path) -> None:
    listing = subprocess.run(
        ["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode()
    for name in filter(None, listing.split("\0")):
        if os.path.lexists(ROOT / name):
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target / name, follow_symlinks=False)


def clean(state: Path) -> None:
    """Stop and delete exactly what a state file names. Safe to repeat."""
    if not state.is_file():
        return
    left = json.loads(state.read_text())
    if left["session"]:
        command = ["playwright-cli", f"-s={left['session']}", "close"]
        subprocess.run(command, capture_output=True, cwd=ROOT)
    groups = subprocess.run(["ps", "-axo", "pgid=,command="], capture_output=True, text=True).stdout
    for pid in left["pids"]:
        # A pid can be reused: only a group that still runs from that copy is ours.
        if any(g.split()[0] == str(pid) and left["tmp"] in g for g in groups.splitlines()):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
    if Path(left["tmp"]).name.startswith("plugins-verify-"):
        for _ in range(5):  # a killed process may still be writing
            shutil.rmtree(left["tmp"], ignore_errors=True)
            if not os.path.exists(left["tmp"]):
                break
            time.sleep(0.2)
    state.unlink()


# ---- isolation ---------------------------------------------------------------


def real_configuration(base: Path | None = None) -> dict[str, str]:
    """A fingerprint per installed plugin, marketplace, cached version and settings file of the owner."""
    base = base or Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
    prints = {f"cached version {p.relative_to(base)}": "" for p in (base / "plugins" / "cache").glob("*/*/*")}
    if (base / "settings.json").is_file():
        prints["settings.json"] = digest((base / "settings.json").read_bytes())
    for name in ("installed_plugins.json", "known_marketplaces.json"):
        file = base / "plugins" / name
        if not file.is_file():
            continue
        try:
            data = json.loads(file.read_text())
            if name == "installed_plugins.json":
                entries = data.pop("plugins")
            else:
                entries, data = data, {}
                for entry in entries.values():
                    entry.pop("lastUpdated", None)  # any session rewrites it when it refreshes in the background
            rows = {f"{name}: {key}": value for key, value in entries.items()} | {name: data}
        except (ValueError, KeyError, AttributeError):  # a shape this does not know: compare it whole
            rows = {name: file.read_text()}
        prints |= {key: digest(json.dumps(value, sort_keys=True).encode()) for key, value in rows.items()}
    return prints


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """What changed, by name only."""
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def isolation(run: Run) -> str:
    """The sandbox must refuse what the checks must never do, also while it downloads packages."""
    other = tempfile.NamedTemporaryFile(prefix="verify-marketplace-probe-")  # noqa: SIM115 - gone with this function
    tries = [
        ("read the real Claude settings", f"cat '{HOME}/.claude/settings.json'"),
        ("list the home folder", f"ls '{HOME}/'"),
        ("read this checkout", f"cat '{ROOT}/README.md'"),
        ("list other temp files", f"ls '{run.tmp.parent}/'"),
        ("read another program's temp file", f"cat '{other.name}'"),
        ("write to the home folder", f"touch '{HOME}/plugins-verify-probe'"),
        ("write to the temp folder", f"touch '{run.tmp.parent}/plugins-verify-probe'"),
        ("open an app", "/usr/bin/open -h"),
    ]
    network = [("reach the network", "exec 3<>/dev/tcp/1.1.1.1/443")]
    for box, asked in (("offline", tries + network), ("fetch", tries)):
        for what, command in asked:
            expect("not permitted" in run.outcome("bash", "-c", command, box=box)[1], f"{box}: it could {what}")
    return "no home folder, other temp files, apps or network"


# ---- gates -------------------------------------------------------------------


def ci_steps(text: str) -> tuple[list[dict], dict[str, str]]:
    """The steps of ci.yml. Refuses anything this small reader does not understand."""
    same(text.count("\n    steps:\n"), 1, "jobs with steps in ci.yml")
    lines = text.split("\n    steps:\n")[1].splitlines()
    steps: list[dict] = []
    values: dict[str, str] = {}
    for i, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#") or line.startswith(" " * 9):
            if m := re.fullmatch(r'\s{10}([\w-]+): "?([^"]*)"?', line):
                values[m[1]] = m[2]
            continue
        m = re.fullmatch(r"      (- |  )([\w-]+):(?: (.*))?", line)
        expect(m, f"cannot read this line of ci.yml: {line!r}")
        if m[1] == "- ":
            steps.append({})
        value = m[3] or ""
        if value == "|":
            body = []
            for extra in lines[i + 1 :]:
                if extra.strip() and not extra.startswith(" " * 10):
                    break
                body.append(extra[10:])
            value = "\n".join(body)
        steps[-1][m[2]] = value
    return steps, values


def tools(run: Run, python: str) -> None:
    """bats and shellcheck, pinned, and CI's Python, in the run's own folder."""
    wanted = [["npm", "install", "--ignore-scripts", "--prefix", run.tmp / "npm", f"bats@{TOOLS['bats']}"]]
    wanted += [["uv", "venv", "-q", "--no-project", "--python", python, run.tmp / "venv"]]
    for command in wanted:
        run.call(*command, box="fetch")
    pin = f"shellcheck-py=={TOOLS['shellcheck-py']}"
    run.call("uv", "pip", "install", "-q", "--python", run.tmp / "venv", pin, box="fetch")
    (run.bin / "bats").symlink_to(run.tmp / "npm/node_modules/.bin/bats")
    (run.bin / "shellcheck").symlink_to(run.tmp / "venv/bin/shellcheck")
    (run.bin / "python3").symlink_to(os.path.realpath(run.tmp / "venv/bin/python3"))


def gate(run: Run, number: int, step: dict) -> str:
    # Each step has its own checkout and config: tests may not see each other's files.
    where = run.tmp / f"gate-{number}"
    run.call("cp", "-Rc", run.tree, where)
    (where / ".git" / "ci-step.sh").write_text(CI_PRELUDE + step["run"] + "\n")
    config = run.tmp / f"config-{number}"
    config.mkdir()
    log = f"{number:02}-{re.sub('[^a-z0-9]+', '-', step['name'].lower())}.log"
    env = {"CLAUDE_CONFIG_DIR": str(config)}
    # Same bats specs, several at a time: 45 s instead of 160.
    env |= {"BATS_NUMBER_OF_PARALLEL_JOBS": "6", "BATS_NO_PARALLELIZE_ACROSS_FILES": "1"}
    code, output = run.outcome("bash", "-e", ".git/ci-step.sh", cwd=where, env=env)
    (OUT / log).write_text(output)
    counts = re.findall(r"^Ran (\d+) tests", output, re.M)
    passed = len(re.findall(r"^ok \d+ ", output, re.M))
    failed = re.findall(r"^(?:not ok \d+ .*|(?:FAIL|ERROR): .*|.*✘.*)$", output, re.M)
    expect(code == 0, f"exit {code}, see {log}: " + ("; ".join(failed[:4]) or output.strip()[-300:]))
    skipped = sum(map(int, re.findall(r"skipped=(\d+)", output))) + len(re.findall(r"^ok .*# skip", output, re.M))
    total = sum(map(int, counts)) + passed
    return (f"{total} tests" if total else "passed") + (f", {skipped} skipped" if skipped else "")


def gates(run: Run) -> None:
    steps, values = ci_steps((run.tree / ".github/workflows/ci.yml").read_text())
    todo = [s for s in steps if s.get("name") not in CI_SETUP]
    for step in todo:
        strange = set(step) - {"name", "run", "env"}
        expect(not strange and "run" in step, f"cannot run the CI step {step} here: teach verify.py")
    gone = CI_SETUP - {s.get("name") for s in steps}
    expect(not gone, f"ci.yml no longer has the setup steps {gone}: update CI_SETUP in verify.py")
    check("isolation", isolation, run)
    tools(run, values["python-version"])
    with ThreadPoolExecutor(5) as pool:
        for number, step in enumerate(todo, 1):
            pool.submit(check, step["name"], gate, run, number, step)
    for name, command, ci in (
        ("claude", ["claude", "--version"], "newest 2.x"),
        ("gitleaks", ["gitleaks", "version"], values.get("GITLEAKS_VERSION", "?")),
        ("python", ["python3", "-c", "import platform; print(platform.python_version())"], values["python-version"]),
        ("shellcheck", ["shellcheck", "--version"], "Ubuntu's package"),
    ):
        found = re.search(r"\d+\.\d+\.\d+", run.call(*command))
        note(f"{name}: {found[0] if found else '?'} here, {ci} in CI")


# ---- install -----------------------------------------------------------------


class Stub(BaseHTTPRequestHandler):
    """Stands in for the Claude API: keeps each request and answers "ok". No tokens, no account."""

    requests: dict[str, list[dict]] = {}
    pages: dict[str, bytes] = {"/blank": b"<!doctype html><title>blank</title>"}

    def log_message(self, *_: object) -> None:
        pass

    def answer(self, code: int, kind: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        page = self.pages.get(self.path)
        self.answer(200 if page else 404, "text/html; charset=utf-8", page or b"")

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.setdefault(self.path.split("/")[1], []).append(body)
        message = {"id": "msg_1", "type": "message", "role": "assistant", "model": body.get("model")}
        message |= {"content": [], "stop_reason": None, "stop_sequence": None}
        message["usage"] = {"input_tokens": 1, "output_tokens": 1}
        text = {"type": "text", "text": "ok"}
        if not body.get("stream"):
            whole = message | {"content": [text], "stop_reason": "end_turn"}
            return self.answer(200, "application/json", json.dumps(whole).encode())
        events = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": text | {"text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return self.answer(200, "text/event-stream", stream.encode())


def ask(run: Run, port: int, tag: str, prompt: str, cwd: Path) -> tuple[dict, str]:
    """One real Claude Code session against the stub: what it says it loaded, what it sent."""
    env = {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}/{tag}", "ANTHROPIC_API_KEY": "not-a-key"}
    flags = ["--output-format", "stream-json", "--verbose"]
    output = run.call("claude", "-p", prompt, *flags, cwd=cwd, env=env)
    first = next(json.loads(x) for x in output.splitlines() if x.startswith('{"type":"system"'))
    expect(Stub.requests.get(tag), f"`{prompt}` sent nothing to the model: {output[-300:]}")
    blocks = [
        block if isinstance(block, str) else block.get("text", "")
        for body in Stub.requests[tag]
        for message in body["messages"]
        for block in ([message["content"]] if isinstance(message["content"], str) else message["content"])
    ]
    return first, "\n".join(blocks)


def frontmatter(path: Path) -> tuple[dict[str, str], str]:
    parts = path.read_text().split("---\n", 2)
    expect(len(parts) == 3 and not parts[0], f"{path.parent.name}/SKILL.md does not start with frontmatter")
    _, head, body = parts
    return dict(re.findall(r"^([\w-]+): *(.*)$", head, re.M)), body


def install(run: Run) -> dict[str, Path]:
    """Install as the README says. Git serves this checkout in place of GitHub, and an empty
    plugin in place of the official Playwright one, which two plugins depend on."""
    official = run.tmp / "official"
    empty = {"name": "playwright", "version": "0.0.1", "description": "stand-in", "author": {"name": "verify"}}
    listing = {"name": "claude-plugins-official", "owner": {"name": "verify"}}
    listing["plugins"] = [{"name": "playwright", "source": "./playwright", "description": "stand-in"}]
    for name, data in (("playwright/.claude-plugin/plugin.json", empty), (".claude-plugin/marketplace.json", listing)):
        (official / name).parent.mkdir(parents=True)
        (official / name).write_text(json.dumps(data))
    run.git(official, "init", "-q", "-b", "main")
    run.commit(official)
    add = f"claude plugin marketplace add {REPO}"
    expect(f"\n{add}\n" in (run.tree / "README.md").read_text(), f"the README no longer says `{add}`")
    lines = []
    for source, repo in ((run.tree, REPO), (official, "anthropics/claude-plugins-official")):
        lines += [f'[url "file://{source}"]', f"insteadOf = https://github.com/{repo}.git"]
        lines += [f"insteadOf = git@github.com:{repo}.git"]
    (run.home / ".gitconfig").write_text("\n".join(lines) + "\n")
    run.call("claude", "plugin", "marketplace", "add", "anthropics/claude-plugins-official")
    run.call(*add.split())
    listed = json.loads((run.tree / ".claude-plugin/marketplace.json").read_text())["plugins"]
    names = [p["name"] for p in listed]
    for name in names:
        run.call("claude", "plugin", "install", f"{name}@{MARKETPLACE}")
    rows = json.loads(run.call("claude", "plugin", "list", "--json"))
    rows = [r for r in rows if r["id"].endswith(f"@{MARKETPLACE}")]
    wrong = [f"{r['id']}: {r.get('errors')}" for r in rows if r.get("errors") or not r["enabled"]]
    expect(not wrong, f"not loaded: {wrong}")
    same(sorted(r["id"].split("@")[0] for r in rows), sorted(names), "installed plugins")
    for row in rows:
        plugin = run.tree / "plugins" / row["id"].split("@")[0] / ".claude-plugin/plugin.json"
        same(row["version"], json.loads(plugin.read_text())["version"], f"version of {row['id']}")
        expect(run.inside(row["installPath"]).is_relative_to(run.config), f"{row['id']} is not in the throwaway cache")
    return {r["id"].split("@")[0]: Path(r["installPath"]) for r in rows}


def skills(run: Run, cache: dict[str, Path], port: int) -> str:
    """Each SKILL.md in the repo must reach a session, whole, and so must nothing else."""
    files = {}
    for path in sorted((run.tree / "plugins").glob("*/skills/**/SKILL.md")):
        plugin = path.relative_to(run.tree / "plugins").parts[0]
        files[f"{plugin}:{frontmatter(path)[0]['name']}"] = path
    loaded, sent = ask(run, port, "list", "hello", run.programs)
    offered = {s for s in loaded["skills"] if s.split(":")[0] in cache and ":" in s}
    expect(not (gone := set(files) - offered), f"in the repo but not offered by Claude Code: {sorted(gone)}")
    expect(not (extra := offered - set(files)), f"offered but not in the repo: {sorted(extra)}")
    for name, path in files.items():
        hidden = frontmatter(path)[0].get("disable-model-invocation") == "true"
        same(f"\n- {name}: " in sent, not hidden, f"{name} is in the list the model chooses from")

    def deliver(name: str) -> list[str]:
        path, plugin = files[name], name.split(":")[0]
        _, text = ask(run, port, name.replace(":", "."), f"/{name}", run.programs)
        body = [line.strip() for line in frontmatter(path)[1].splitlines()]
        lost = [line for line in body if "$" not in line and line not in text]
        wrong = [f"/{name} did not deliver the line {lost[0]!r}"] if lost else []
        # Paths the skill hands to the agent, after Claude Code filled in the plugin folder.
        for found in set(re.findall(re.escape(str(cache[plugin])) + r"[\w./-]*", text)):
            if not Path(found.rstrip(".")).exists():
                wrong.append(f"/{name} names a missing file: {found.removeprefix(str(cache[plugin]))}")
        for found in set(re.findall(r"(?<![\w/.-])(?:references|scripts|assets|examples)/[\w./-]+\.\w+", path.read_text())):
            if not (path.parent / found).exists() and not list(path.parent.parent.glob(f"*/{found}")):
                wrong.append(f"/{name} names a missing file: {found}")
        return wrong

    with ThreadPoolExecutor(6) as pool:
        wrong = sum(pool.map(deliver, files), [])
    expect(not wrong, "; ".join(wrong))
    return f"{len(files)} skills of {len(cache)} plugins offered and delivered whole"


# ---- the pages ---------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(run: Run, name: str, command: list, cwd: Path, port: int, env: dict | None = None) -> str:
    log = OUT / f"{name}.log"
    with log.open("w") as out:
        process = run.start(command, cwd=cwd, out=out, env=env)
    for _ in range(150):
        with contextlib.suppress(OSError, urllib.error.URLError):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as page:
                page.read()
            return f"http://127.0.0.1:{port}"
        expect(process.poll() is None, f"{name} stopped: {log.read_text()[-400:]}")
        time.sleep(0.1)
    raise AssertionError(f"{name} did not answer, see {log.name}")


def download(run: Run, cache: dict[str, Path]) -> str:
    """Packages, before any plugin code runs: that code never has network. No install script runs either."""
    folder = run.tmp / "download"
    folder.mkdir()
    for name in ("package.json", "package-lock.json"):
        shutil.copy(run.tree / "plugins/marketplace-scout/skills/marketplace-scout/assets/dashboard" / name, folder)
    # uv keeps one environment per script path, so each run makes a new one: drop those of earlier runs.
    for old in (run.cache / "uv/environments-v2").glob("audit-print-*"):
        if time.time() - old.stat().st_mtime > 3600:
            shutil.rmtree(old, ignore_errors=True)
    script = run.inside(cache["print-audit"]) / "skills/print-audit/scripts/audit_print.py"
    with ThreadPoolExecutor(2) as pool:
        jobs = [
            pool.submit(run.call, "npm", "ci", "--ignore-scripts", cwd=folder, box="fetch"),
            pool.submit(run.call, "uv", "sync", "-q", "--no-build", "--compile-bytecode", "--script", script, cwd=folder, box="fetch"),
        ]
        for job in jobs:
            job.result()
    return "the dashboard's and print-audit's packages, without running them"


def dashboard(run: Run, cache: dict[str, Path]) -> tuple[str, str]:
    """The steps of the marketplace-scout skill, on invented listings, up to `npm run dev`."""
    import programs

    plugin, data = cache["marketplace-scout"], run.tmp / "scout"
    env = {"CLAUDE_PLUGIN_ROOT": str(plugin), "CLAUDE_PLUGIN_DATA": str(data)}
    empty = run.tmp / "scout-cwd"
    empty.mkdir()
    script = plugin / "skills/marketplace-scout/scripts/ensure-dashboard.sh"
    text = run.call(script, cwd=empty, env=env)
    folder = data / "dashboard"
    run.inside(folder / "public"), run.inside(folder / "src/App.tsx")
    expect(f"dashboard ready at {folder}" in text, f"no path in: {text[-300:]}")
    header = (plugin / "skills/marketplace-scout/examples/sample-output.csv").read_text().split("\n")[0]
    programs.listings(folder / "public/data", header.split(","))
    app = run.inside(folder / "src/App.tsx")
    app.write_text(app.read_text() + "// my edit\n")
    run.call(script, cwd=empty, env=env)
    expect("// my edit" in run.inside(folder / "src/App.tsx").read_text(), "a second run overwrote the user's edit")
    run.call("npm", "run", "build", cwd=folder)
    lint = json.loads(run.outcome("npx", "eslint", ".", "-f", "json", cwd=folder)[1])
    found = [(Path(f["filePath"]).name, m["ruleId"]) for f in lint for m in f["messages"]]
    old = ("useListings.ts", "react-hooks/set-state-in-effect")
    expect(not (new := [f for f in found if f != old]), f"lint: {new}")
    known("dashboard-lint", old in found)
    port = free_port()
    command = ["npm", "run", "dev", "--", "--host", "127.0.0.1", "--port", port, "--strictPort"]
    return "installed, built, linted, served", serve(run, "dashboard", command, folder, port)


def pages(run: Run, urls: dict[str, str], bundle: Path) -> str:
    """pages.js uses both web pages the way a person would, in a browser that can reach nothing else."""
    rules = "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"
    config = run.tmp / "browser.json"
    config.write_text(json.dumps({"browser": {"launchOptions": {"args": [rules]}}}))
    run.session = f"plugins-verify-{os.getpid()}"
    run.save()
    start = f"{urls['stub']}/blank#{urllib.parse.quote(json.dumps(urls))}"
    opened = run.browser("open", f"--config={config}", start)
    text = run.browser("--raw", "run-code", f"--filename={SKILL / 'pages.js'}")
    (OUT / "pages.log").write_text(opened + "\n" + text)
    # run-code exits 0 whatever happened: the verdict is its text.
    try:
        result = json.loads(json.loads(text))
    except ValueError:
        raise AssertionError("the browser script did not finish, see pages.log") from None
    for key, still_wrong in result["known"].items():
        known(key, still_wrong)
    for problem in result["problems"]:
        note(f"NEW {problem}")
    expect(not result["problems"], f"{len(result['problems'])} problems above")
    same(len(result["done"]), result["steps"], "finished steps")
    plan = json.loads(run.inside(bundle / "selected_fixes.json").read_text())
    same(plan["selected_ids"], result["saved"], "fixes in the saved plan file")
    expect("bad.stl" in plan["action_prompt"], "the saved plan does not name the model")
    return f"{result['steps']} steps, {result['shots']} screenshots, {result['fonts']} font requests refused"


# ---- use ---------------------------------------------------------------------


def use(run: Run, keep: bool) -> None:
    import programs

    for old in OUT.glob("*.png"):
        old.unlink()
    before = real_configuration()
    check("isolation", isolation, run)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stub = server.server_address[1]
    began = time.monotonic()
    try:
        cache = install(run)
    except AssertionError as error:
        report("install", False, str(error), time.monotonic() - began)
        return
    report("install", True, f"{len(cache)} plugins, as the README says", time.monotonic() - began)
    check("download", download, run, cache)
    kit = programs.Kit(run, cache, stub, ask)
    run.call("cp", "-Rc", run.config / "plugins", kit.dir("evict"))
    with ThreadPoolExecutor(6) as pool:
        pool.submit(check, "skills", skills, run, cache, stub)
        scout = pool.submit(check, "dashboard", dashboard, run, cache)
        jobs = {name: pool.submit(check, name, body, kit) for name, body in programs.CHECKS.items()}
    reports = kit.dir("print-audit")
    jobs["print-audit"].result()
    if scout.result() and (reports / "compare/audit.json").is_file():
        Stub.pages["/standalone.html"] = run.inside(reports / "bad.html").read_bytes()
        script = cache["print-audit"] / "skills/print-audit/scripts/serve_report.py"
        urls = {"stub": f"http://127.0.0.1:{stub}", "dashboard": scout.result()[1]}
        for name in ("bad", "compare"):
            port = free_port()
            command = ["python3", script, reports / name, "--port", port]
            urls[name] = serve(run, f"viewer-{name}", command, reports, port)
        check("pages", pages, run, urls, reports / "bad")
        if keep:
            note(f"dashboard {urls['dashboard']}/  viewer {urls['bad']}/  comparison {urls['compare']}/")
            note(f"browser: playwright-cli -s={run.session} ...   stop with: verify.py stop")
    else:
        report("pages", False, "not run: a page it needs did not come up", 0)
    changed = changes(before, real_configuration())
    detail = f"CHANGED during the run, by another session or by this one: {'; '.join(changed)}"
    report("your own Claude configuration", not changed, detail if changed else "unchanged", 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("gates")
    commands.add_parser("use").add_argument("--keep", action="store_true")
    commands.add_parser("stop")
    options = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    if options.command == "stop":
        for state in OUT.glob("*.state.json"):
            clean(state)
        return 0
    wanted = NEEDED + (["playwright-cli"] if options.command == "use" else [])
    if missing := [c for c in wanted if not shutil.which(c)]:
        print(f"not on PATH: {', '.join(missing)} (sandbox-exec exists only on macOS)")
        return 2
    state = OUT / f"{options.command}.state.json"

    # Before anything below can clean up: that would delete the other run.
    if state.is_file():
        owner = json.loads(state.read_text())["owner"]
        running = subprocess.run(["ps", "-p", str(owner), "-o", "command="], capture_output=True)
        if b"verify.py" in running.stdout:
            print(f"`{options.command}` is already running here as process {owner}: wait for it")
            return 2

    def interrupted(*_: object) -> None:
        # Kill first: the threads below only end once the processes they wait for do.
        clean(state)
        print("FAIL: interrupted, everything stopped and deleted", flush=True)
        os._exit(130)

    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, interrupted)
    kept = False
    try:
        run = Run(options.command)
        if options.command == "gates":
            gates(run)
        else:
            use(run, options.keep)
            kept = options.keep
    except AssertionError as error:
        report(options.command, False, str(error), 0)
    finally:
        if not kept:
            clean(state)
    print(f"FAIL: {', '.join(failures)}" if failures else "PASS: nothing new is wrong")
    return bool(failures)


if __name__ == "__main__":
    sys.modules["verify"] = sys.modules["__main__"]  # programs.py imports from here
    sys.exit(main())
