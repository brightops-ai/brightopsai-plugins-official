"""One contract for every shell script here: what holds when a tool breaks or a name is odd.

Past bugs in these scripts were mostly one of two kinds. A helper program was
missing or failed, and the script went on, claimed success or stopped half way.
Or a folder had an awkward name (a line break, an escape code, a link), and the
script worked on another folder or printed the name raw. Listing each bug would
not stop the next script from having them, so every script runs here under the
same two sets of trouble:

- every program it calls, in turn, is missing, fails every time, or fails once,
  at its first, second, third or fourth call;
- the folder it works in has each of the names in ODD_NAMES, or is a link;
- each file and folder in it, in turn, is a link to somewhere else, or to nothing.

and has to keep the same promises:

1. Exit 0 means the work was done: the folder looks as after a healthy run, and
   every safety check could run (`needs`). When
   a stand-in (gitleaks, npm, tmux) broke, the output is not the usual one.
2. Any other exit means nothing was changed, and says something. (With rm or
   rmdir broken nothing can be cleaned up, so then only promise 1 holds.)
3. Once the program works again, the next run succeeds.
4. Nothing but the folder that was named changes, and a name is never printed so
   that it can start a line of its own or send control codes to a terminal.

SCENARIOS says how to run each script. A shell script in the repository that is
in neither SCENARIOS nor NOT_COVERED fails the last test. An entry in `accepts`
is a documented exception; it has to be needed, or the test fails too.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGINS = ROOT / "plugins"
SCOUT = PLUGINS / "marketplace-scout"
SNAPSHOT = PLUGINS / "adversarial-review/skills/adversarial-review/scripts/snapshot-document.sh"
SCAN = PLUGINS / "adversarial-review/skills/adversarial-review/scripts/scan-secrets.sh"
SPAWN = PLUGINS / "brightops-ai-skills/skills/sessions/spawn-session/scripts/spawn-session.sh"
DASHBOARD = SCOUT / "skills/marketplace-scout/scripts/ensure-dashboard.sh"
OP_TOKEN = PLUGINS / "t3-code/skills/1password-secrets/scripts/op_token.sh"
STRIP = PLUGINS / "brightops-ai-skills/skills/safety/blast-radius-audit/scripts/strip_hidden_unicode.py"
EVICT = ROOT / "scripts/evict-plugin-cache.sh"
MARKETPLACE = "brightopsai-plugins-official"

NOT_COVERED = {
    ".claude/hooks/install-plugins.sh": "never fails a session by design; scripts/tests/test_install_plugins_hook.py",
    "plugins/brightops-ai-skills/evals/check-index.sh": "reads the repository only",
    "plugins/brightops-ai-skills/evals/run.sh": "manual, costs tokens",
    "plugins/brightops-ai-skills/skills/sessions/spawn-session/scripts/lib/session-spawn.sh": "sourced by spawn-session.sh",
    "plugins/brightops-ai-skills/tests/helpers/fake-cli.sh": "test helper",
    "plugins/brightops-ai-skills/tests/helpers/tmux-sandbox.bash": "test helper",
    "plugins/brightops-ai-skills/tests/run.sh": "test runner",
    "plugins/t3-code/skills/1password-secrets/scripts/op_check.sh": "changes nothing; plugins/t3-code/tests/test_op_check_sh.py",
    "plugins/t3-code/skills/restart/scripts/restart.sh": "detaches itself; plugins/t3-code/tests/test_restart_sh.py",
    "scripts/test-support/sandbox-guard.bash": "sourced by every bats file",
}

# What a name does to a careless script. {} is an ordinary name.
ODD_NAMES = {
    "line break at the end": "{}\n",
    "line break and a forged message": "{}\nWARNING: forged",
    "escape code": "{}\x1b[2Jx",
    "carriage return": "{}\rforged",
    "dash first": "-{}",
    "spaces": " {}  b ",
    "glob": "{}*[a]?",
    "multiplexer format": "{}#{{session_name}}",
    "print format": "{}%s%n",
    "command": "{}$(touch pwned)`touch pwned`",
    "quotes": "{}'\"\\",
}
FORGED = re.compile(r"^(WARNING: )?forged", re.M)
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


@dataclass
class Scenario:
    """prepare(place) fills the folder and returns the command line and extra environment.

    `place` is the folder the script works in. What it may change is that folder
    and nothing beside it."""

    script: Path
    prepare: Callable[[Path], tuple[list[str], dict[str, str]]]
    stubs: dict[str, str] = field(default_factory=dict)  # stand-ins: name -> sh body
    links: str = "refuse"  # what the script does with a link to a folder: "refuse" or "follow"
    accepts: dict[str, str] = field(default_factory=dict)  # "tool: promise" or "name: promise" -> why
    needs: frozenset[str] = frozenset()  # programs whose answer is a safety check: without it the run must stop
    done: Callable[[Path], None] | None = None  # evens out what differs between two good runs


def write(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


# ---- how each script is run ----------------------------------------------------


def git_repo(place: Path) -> None:
    git = str(shutil.which("git"))
    for args in (["init", "-q"], ["config", "user.name", "T"], ["config", "user.email", "t@example.invalid"]):
        subprocess.run([git, *args], cwd=place, check=True, env=BARE_ENV)


def hooks_repo(place: Path) -> None:
    shutil.copytree(ROOT / ".githooks", place / ".githooks")
    write(place / "scripts/install-hooks.sh", (ROOT / "scripts/install-hooks.sh").read_text(), 0o755)
    write(place / ".gitleaks.toml", "")
    git_repo(place)


def run_hook(place: Path):
    hooks_repo(place)
    return ["sh", "./.githooks/pre-commit"], {}


def run_merge_hook(place: Path):
    hooks_repo(place)
    return ["sh", "./.githooks/pre-merge-commit"], {}


def run_install_hooks(place: Path):
    hooks_repo(place)
    (place / ".githooks/pre-commit").chmod(0o644)  # so there is a mode to restore as well
    return ["bash", "scripts/install-hooks.sh"], {}


def run_install_hooks_force(place: Path):
    command, env = run_install_hooks(place)
    git = str(shutil.which("git"))
    subprocess.run([git, "config", "core.hooksPath", "elsewhere"], cwd=place, check=True, env=BARE_ENV)
    return [*command, "--force"], env


def run_evict(place: Path):
    cache = place / "plugins/cache" / MARKETPLACE / "demo"
    write(cache / "1.0.0/skills/a.md", "old")
    write(cache / "1.0.0/line\nbreak", "old")
    write(cache / "1.1.0/skills/a.md", "new")
    return ["bash", str(EVICT), "demo", "1.0.0"], {"CLAUDE_CONFIG_DIR": str(place)}


def scout_env(place: Path) -> dict[str, str]:
    return {"CLAUDE_PLUGIN_ROOT": str(SCOUT), "CLAUDE_PLUGIN_DATA": str(place / "data")}


def run_dashboard(place: Path):
    # The target is a new folder inside `place`: fresh scaffold.
    return ["bash", str(DASHBOARD), str(place / "dashboard")], scout_env(place)


def run_dashboard_install(place: Path):
    # `place` is a scaffold an earlier release made and never installed.
    fixtures = SCOUT / "tests/fixtures"
    shutil.copy(fixtures / "shipped-manifest-1.3.0.json", place / "package.json")
    shutil.copy(fixtures / "shipped-lockfile-1.3.0.json", place / "package-lock.json")
    write(place / "src/mine.txt", "an edit")
    data = place.parent / "scout-data"
    (data / "data/images").mkdir(parents=True, exist_ok=True)
    return ["bash", str(DASHBOARD), str(place)], scout_env(place) | {"CLAUDE_PLUGIN_DATA": str(data)}


def even_out_snapshot(place: Path) -> None:
    for made in place.glob(".adversarial-review-snapshot.*"):
        made.rename(made.with_name(".adversarial-review-snapshot.x"))


def run_snapshot_create(place: Path):
    write(place / "plan.md", "a plan\n")
    return ["bash", str(SNAPSHOT), "create", str(place / "plan.md"), str(place)], {}


def snapshot(place: Path) -> tuple[Path, str]:
    folder = place / ".adversarial-review-snapshot.abc"
    folder.mkdir()
    folder.chmod(0o700)
    text = write(folder / "plan.md", "a plan\n", 0o400).read_bytes()
    return folder / "plan.md", hashlib.sha256(text).hexdigest()


def run_snapshot_check(place: Path):
    copy, digest = snapshot(place)
    return ["bash", str(SNAPSHOT), "check", str(copy), digest, str(write(place / "plan.md", "a plan\n"))], {}


def run_snapshot_remove(place: Path):
    return ["bash", str(SNAPSHOT), "remove", str(snapshot(place)[0])], {}


def run_scan(place: Path):
    git_repo(place)
    write(place / ".gitleaks.toml", "")
    return ["bash", str(SCAN), str(write(place / "plan.md", "a plan\n"))], {}


def spawn(*options: str):
    def prepare(place: Path):
        config = place.parent / "claude.json"
        trusted = "--trust-folder" not in options
        key = os.path.realpath(place)
        projects = {key: {"hasTrustDialogAccepted": True}} if trusted else {}
        import json  # noqa: PLC0415 - only here

        write(config, json.dumps({"projects": projects}), 0o600)
        env = {
            "SPAWN_CONFIG_FILE": str(config),
            "SPAWN_SESSIONS_DIR": str(place.parent / "sessions"),
            "SPAWN_PROJECTS_DIR": str(place.parent / "projects"),
        }
        return ["bash", str(SPAWN), "demo", "--dir", str(place), "--no-verify", *options], env

    return prepare


def run_op_token(place: Path):
    token = write(place.parent / "token", "ops_" + "REPLACE_ME" + "\n", 0o600)
    write(place / "service.env", "OTHER=1\nOP_SERVICE_ACCOUNT_TOKEN=ops_old\n", 0o600)
    return ["sh", str(OP_TOKEN), "service-env", str(token), str(place)], {}


def run_op_token_remove(place: Path):
    command, env = run_op_token(place)
    return [*command[:2], "remove-service-env", str(place)], env


def run_strip(place: Path):
    write(place / "note.md", "a" + chr(0x200B) + "b\n")
    return [sys.executable, "-B", str(STRIP), f"{place.name}/note.md", "--apply"], {"RUN_IN_PARENT": "1"}


# The stand-ins leave a trace in the folder, so "exit 0 without the work" shows as a difference.
GITLEAKS = 'case "$1" in version) echo 8.30.1 ;; *) echo scanned >"$EVIDENCE/scanned" ;; esac'
NPM = "mkdir -p node_modules && echo installed >node_modules/complete"
TMUX = """for last; do :; done
case " $* " in
  *" has-session "*) exit 1 ;;
  *" new-session "*) while [ $# -gt 0 ]; do [ "$1" = -c ] && printf '%s' "$2" >"$EVIDENCE/started-in"; shift; done ;;
  *" send-keys "*) echo sent >>"$EVIDENCE/sent" ;;
esac"""

TERMINAL = {"tmux": TMUX, "claude": "echo 2.1.330"}
TMUX_ACCEPTS = {
    "tmux: half done": "the session exists, its command was not sent, and the output says so",
    "tmux: silent": "the first call asks whether the name is taken; failing is how tmux says no",
}

LINKED_HOOK = {
    ".githooks: outside": "a hook the repository itself links to gets the owner's exec bit, nothing else",
    ".githooks/pre-commit: outside": "the same",
}

SCENARIOS: dict[str, Scenario] = {
    "pre-commit": Scenario(ROOT / ".githooks/pre-commit", run_hook, {"gitleaks": GITLEAKS}, links="follow"),
    "pre-merge-commit": Scenario(ROOT / ".githooks/pre-merge-commit", run_merge_hook, {"gitleaks": GITLEAKS}, links="follow"),
    "install-hooks": Scenario(
        ROOT / "scripts/install-hooks.sh", run_install_hooks, {"gitleaks": GITLEAKS}, links="follow", accepts=LINKED_HOOK
    ),
    "install-hooks --force": Scenario(
        ROOT / "scripts/install-hooks.sh", run_install_hooks_force, {"gitleaks": GITLEAKS}, links="follow", accepts=LINKED_HOOK
    ),
    "evict-plugin-cache": Scenario(EVICT, run_evict, links="follow"),
    "ensure-dashboard": Scenario(DASHBOARD, run_dashboard, {"npm": NPM}, links="follow"),
    "ensure-dashboard, earlier release": Scenario(DASHBOARD, run_dashboard_install, {"npm": NPM}, accepts={
        "sha256sum: exit 0 without the work": "a file that cannot be recognised counts as edited and is kept",
    }),
    "snapshot create": Scenario(SNAPSHOT, run_snapshot_create, links="follow", done=even_out_snapshot),
    "snapshot check": Scenario(SNAPSHOT, run_snapshot_check, links="follow"),
    "snapshot remove": Scenario(SNAPSHOT, run_snapshot_remove, links="follow"),
    "scan-secrets": Scenario(SCAN, run_scan, {"gitleaks": GITLEAKS}, links="follow", accepts={
        "gitleaks: exit 0 without the work": "missing: the bundled scanner runs instead and says so",
    }),
    "spawn-session": Scenario(SPAWN, spawn(), TERMINAL, links="follow", accepts=TMUX_ACCEPTS),
    "spawn-session --bypass": Scenario(SPAWN, spawn("--bypass"), TERMINAL, links="follow", accepts=TMUX_ACCEPTS, needs=frozenset({"python3"})),
    "spawn-session --trust-folder": Scenario(
        SPAWN, spawn("--trust-folder"), TERMINAL, links="follow", accepts=TMUX_ACCEPTS
    ),
    "op_token service-env": Scenario(OP_TOKEN, run_op_token, links="follow"),
    "op_token remove-service-env": Scenario(OP_TOKEN, run_op_token_remove, links="follow"),
    "strip-hidden-unicode": Scenario(STRIP, run_strip),
}

# ---- running one -----------------------------------------------------------------

BARE_ENV = {
    "PATH": os.environ["PATH"],
    "HOME": os.environ["HOME"],
    "GIT_CONFIG_GLOBAL": os.environ["GIT_CONFIG_GLOBAL"],
    "GIT_CONFIG_NOSYSTEM": "1",
    "LC_ALL": "C.UTF-8" if sys.platform != "darwin" else "en_US.UTF-8",
}
# Programs a script may call. Each is a wrapper that notes the call, then runs the real one or fails.
REAL = """awk base64 basename bash cat chmod cksum cmp cp cut date dirname env find git grep head id ls ln mkdir
mktemp mv od perl printf ps python3 readlink realpath rm rmdir sed seq sh sha256sum shasum sleep sort stat tail tee
touch tr uname uniq wc xargs""".split()
# Starting the interpreter is not a call a script makes.
SHELLS = {"bash", "sh", "env"}
REMOVERS = {"rm", "rmdir"}


def tree(folder: Path) -> dict[str, str]:
    """Every entry below a folder: kind, mode and content."""
    seen = {}
    for path in sorted(folder.rglob("*")):
        name = str(path.relative_to(folder))
        if name.startswith(".git/") and name != ".git/config":
            continue
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            seen[name] = "link " + os.readlink(path)
        elif stat.S_ISREG(mode):
            seen[name] = f"{stat.S_IMODE(mode):o} " + hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            seen[name] = f"{stat.S_IFMT(mode):o}"
    return seen


@dataclass
class Result:
    code: int
    output: str
    before: dict[str, str]
    after: dict[str, str]
    around_changed: list[str]
    calls: dict[str, int]


WRAPPERS = Path(os.path.realpath(tempfile.mkdtemp(prefix="contract-bin-")))
unittest.addModuleCleanup(shutil.rmtree, WRAPPERS, ignore_errors=True)
WRAPPER = """#!/bin/sh
echo "{tool}" >>"$CALLS"
if [ "${{FAULT_TOOL:-}}" = "{tool}" ]; then
  n=0
  [ ! -f "$FAULT_COUNT" ] || read -r n <"$FAULT_COUNT"
  n=$((n + 1))
  echo "$n" >"$FAULT_COUNT"
  if [ "$FAULT_AT" = 0 ] || [ "$n" = "$FAULT_AT" ]; then
    echo "{tool}: broken for this test" >&2
    exit 1
  fi
fi
{body}
"""


def wrappers(stubs: dict[str, str]) -> list[Path]:
    """The wrapper of every program, written once: macOS takes long to start a file it has not seen."""
    path = BARE_ENV["PATH"].replace("'", "'\\''")
    # With the caller's own PATH, so what stands in front of a program there still works. A shell or an
    # interpreter keeps the sandbox's: what it runs has to meet the wrappers too.
    bodies = {
        t: ("" if t in SHELLS else f"PATH='{path}' ") + f'exec "{shutil.which(t)}" "$@"' for t in REAL if shutil.which(t)
    }
    found = []
    for tool, body in (bodies | stubs).items():
        text = WRAPPER.format(tool=tool, body=body)
        file = WRAPPERS / f"{tool}--{hashlib.sha256(text.encode()).hexdigest()[:12]}"
        if not file.exists():
            write(file, text, 0o755)
        found.append(file)
    return found


class Sandbox:
    """A folder of its own for one scenario: the place, a decoy beside it, and a PATH of wrappers."""

    def __init__(self, scenario: Scenario, name: str = "work", link: str = "") -> None:
        self.scenario = scenario
        self.base = Path(os.path.realpath(tempfile.mkdtemp(prefix="contract-")))
        self.around = self.base / "around"
        self.bin = self.base / "bin"
        self.log = self.base / "calls"
        self.evidence = self.base / "evidence"
        for folder in (self.around, self.bin, self.evidence, self.base / "tmp"):
            folder.mkdir()
        self.place = self.around / name
        self.place.mkdir()
        write(self.around / "decoy/keep.txt", "not yours")
        # What a name loses when its end or its control codes are dropped: a neighbour that must not be used.
        for near in {name.rstrip("\n"), name.strip(), name.split("\n")[0]} - {name, ""}:
            (self.around / near).mkdir(exist_ok=True)
        self.command, self.extra = scenario.prepare(self.place)
        self.used = self.place
        if link:
            self.used = self.around / "through-link"
            self.used.symlink_to(self.place.name)
            shown = str(self.used) + {"link": "", "link/": "/", "link/.": "/."}[link]
            self.command = [part.replace(str(self.place), shown) for part in self.command]
            self.command = [
                part.replace(f"{self.place.name}/", f"{self.used.name}/") if not part.startswith("/") else part
                for part in self.command
            ]
            self.extra = {k: v.replace(str(self.place), shown) for k, v in self.extra.items()}
        for tool in wrappers(scenario.stubs):
            (self.bin / tool.name.split("--")[0]).symlink_to(tool)
        self.fault: dict[str, str] = {}

    def fail(self, tool: str, how: str) -> None:
        if how == "missing":
            (self.bin / tool).rename(self.base / f"{tool}.away")
        else:
            at = "0" if how == "failing" else how.rsplit(" ", 1)[1]
            self.fault = {"FAULT_TOOL": tool, "FAULT_AT": at, "FAULT_COUNT": str(self.base / "count")}

    def mend(self, tool: str) -> None:
        self.fault = {}
        if (self.base / f"{tool}.away").is_symlink():
            (self.base / f"{tool}.away").rename(self.bin / tool)

    def run(self) -> Result:
        self.log.write_text("")
        beside_before = self._beside()
        before = tree(self.place)
        env = BARE_ENV | {"PATH": str(self.bin), "TMPDIR": str(self.base / "tmp")}
        env |= {"EVIDENCE": str(self.evidence), "CALLS": str(self.log)}
        env |= self.extra | self.fault
        cwd = self.around if env.pop("RUN_IN_PARENT", "") else self.used
        done = subprocess.run(self.command, cwd=cwd, env=env, capture_output=True, stdin=subprocess.DEVNULL, check=False, timeout=60)
        if self.scenario.done and done.returncode == 0:
            self.scenario.done(self.place)
        calls: dict[str, int] = {}
        for tool in self.log.read_text().split("\n"):
            calls[tool] = calls.get(tool, 0) + 1
        calls.pop("", None)
        output = (done.stdout + done.stderr).decode("utf-8", "surrogateescape")
        after = tree(self.place)
        for file in self.evidence.iterdir():
            after[f"evidence/{file.name}"] = file.read_text().replace(str(self.around), "")
        beside_after = self._beside()
        moved = sorted(k for k in beside_before.keys() | beside_after.keys() if beside_before.get(k) != beside_after.get(k))
        return Result(done.returncode, output, before, after, moved, calls)

    def _beside(self) -> dict[str, str]:
        """Everything next to the place, without the place and without files the scenario itself owns."""
        own = (self.place.name, "scout-data", "claude.json")
        return {k: v for k, v in tree(self.around).items() if k != own[0] and not k.startswith(tuple(f"{o}/" for o in own)) and k not in own}

    def close(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


def said(result: Result) -> str:
    return re.sub(r"contract-\w+|\.[A-Za-z0-9]{6}\b|\d{4,}", "X", result.output)


def breakages(calls: dict[str, int]) -> list[tuple[str, str]]:
    """Each program a healthy run called, with each way to break it."""
    found = []
    for tool, times in sorted(calls.items()):
        if tool not in SHELLS:
            found += [(tool, "missing"), (tool, "failing")]
            found += [(tool, f"failing at call {n}") for n in range(1, min(times, 4) + 1) if times > 1]
    return found


def check_broken_tool(scenario: Scenario, healthy: Result, tool: str, how: str) -> list[str]:
    box = Sandbox(scenario)
    problems = []
    try:
        box.fail(tool, how)
        broken = box.run()
        if broken.code == 0:
            if tool in scenario.needs:
                problems.append(f"{tool}: unchecked: {tool} {how}, exit 0 though its check did not run")
            if broken.after != healthy.after:
                gone = sorted(k for k in healthy.after.keys() | broken.after.keys() if healthy.after.get(k) != broken.after.get(k))
                problems.append(f"{tool}: exit 0 without the work: {tool} {how}, differs in {gone}")
            elif tool in scenario.stubs and said(broken) == said(healthy):
                problems.append(f"{tool}: silent: {tool} {how}, exit 0 and nothing said about it")
        elif tool not in REMOVERS:
            if broken.after != broken.before:
                left = sorted(k for k in broken.before.keys() | broken.after.keys() if broken.before.get(k) != broken.after.get(k))
                problems.append(f"{tool}: half done: {tool} {how}, exit {broken.code} but changed {left}")
            if not broken.output.strip():
                problems.append(f"{tool}: silent: {tool} {how}, exit {broken.code} without a word")
            box.mend(tool)
            again = box.run()
            if again.code != 0 or again.after != healthy.after:
                problems.append(f"{tool}: stuck: after {tool} {how}, the next run exits {again.code}: {again.output[-200:]!r}")
        if broken.around_changed and tool not in REMOVERS:
            problems.append(f"{tool}: outside: {tool} {how}, changed {broken.around_changed}")
    finally:
        box.close()
    return problems


def check_name(scenario: Scenario, what: str, name: str, link: str = "") -> list[str]:
    plain = Sandbox(scenario)
    box = Sandbox(scenario, name, link)
    problems = []
    try:
        expected = plain.run()
        got = box.run()
        if expected.after.pop("evidence/started-in", None):
            where = got.after.pop("evidence/started-in", None)
            # The multiplexer reads # as the start of a format; doubled it is a plain #.
            right = {"/" + f.name.replace("#", "##") for f in (box.used, box.place)}
            if got.code == 0 and where not in right:
                problems.append(f"{what}: wrong folder: started in {where!r}")
        if link and scenario.links == "refuse":
            if got.code == 0:
                problems.append(f"{what}: link: followed instead of refused")
        elif got.code == 0 and got.after != expected.after:
            wrong = sorted(k for k in expected.after.keys() | got.after.keys() if expected.after.get(k) != got.after.get(k))
            problems.append(f"{what}: exit 0 without the work: differs in {wrong}")
        if got.code != 0:
            if got.after != got.before:
                problems.append(f"{what}: half done: exit {got.code} but changed something")
            if not got.output.strip():
                problems.append(f"{what}: silent: exit {got.code} without a word")
        if got.around_changed:
            problems.append(f"{what}: outside: changed {got.around_changed}")
        if CONTROL.search(got.output) or FORGED.search(got.output):
            problems.append(f"{what}: raw name: {got.output[-300:]!r}")
    finally:
        plain.close()
        box.close()
    return problems


def inner_entries(scenario: Scenario) -> list[tuple[str, bool]]:
    """What the folder holds, without git's own files, down to where the scripts name things themselves."""
    box = Sandbox(scenario)
    names = [str(p.relative_to(box.place)) for p in sorted(box.place.rglob("*")) if ".git" not in p.parts]
    box.close()
    return [(name, nowhere) for name in names if name.count("/") < 5 for nowhere in (False, True)]


def check_inner_link(scenario: Scenario, name: str, leads_nowhere: bool) -> list[str]:
    """One entry of the folder is a link out of it: nothing may be written or deleted through it."""
    box = Sandbox(scenario)
    try:
        inside, outside = box.place / name, box.base / "outside"
        outside.mkdir()
        inside.rename(outside / "target")
        if leads_nowhere:
            (outside / "target").rename(box.base / "taken-away")
        inside.symlink_to(outside / "target")
        before = tree(outside)
        result = box.run()
        what = f"{name}: outside: a link {'to nothing' if leads_nowhere else 'out of the folder'}"
        if tree(outside) != before:
            return [f"{what} was followed, exit {result.code}"]
        return []
    finally:
        box.close()


class ScriptContract(unittest.TestCase):
    maxDiff = None

    def settle(self, scenario: Scenario, problems: list[str], kinds: set[str]) -> None:
        accepted = {key for key in scenario.accepts if key.split(": ")[0] in kinds}
        needed = {": ".join(p.split(": ")[:2]) for p in problems}
        self.assertEqual([p for p in problems if ": ".join(p.split(": ")[:2]) not in accepted], [])
        self.assertEqual(sorted(accepted - needed), [], "no longer needed in `accepts`: remove it")

    def test_a_broken_tool_is_never_success_and_never_half_done(self) -> None:
        for name, scenario in SCENARIOS.items():
            with self.subTest(name):
                box = Sandbox(scenario)
                healthy = box.run()
                box.close()
                self.assertEqual(healthy.code, 0, healthy.output)
                self.assertNotEqual(healthy.output.strip(), "")
                with ThreadPoolExecutor(5) as pool:
                    found = pool.map(lambda job: check_broken_tool(scenario, healthy, *job), breakages(healthy.calls))
                    self.settle(scenario, [p for problems in found for p in problems], set(healthy.calls))

    def test_an_odd_folder_name_is_that_folder_or_refused(self) -> None:
        for name, scenario in SCENARIOS.items():
            with self.subTest(name):
                jobs = [(what, odd.format("work"), "") for what, odd in ODD_NAMES.items()]
                jobs += [(form, "work", form) for form in ("link", "link/", "link/.")]
                with ThreadPoolExecutor(5) as pool:
                    found = pool.map(lambda job: check_name(scenario, *job), jobs)
                    self.settle(scenario, [p for problems in found for p in problems], {what for what, _, _ in jobs})

    def test_a_link_in_the_folder_is_not_written_through(self) -> None:
        for name, scenario in SCENARIOS.items():
            with self.subTest(name):
                jobs = inner_entries(scenario)
                with ThreadPoolExecutor(5) as pool:
                    found = pool.map(lambda job: check_inner_link(scenario, *job), jobs)
                    self.settle(scenario, [p for problems in found for p in problems], {what for what, _ in jobs})

    def test_every_shell_script_is_covered_or_says_why_not(self) -> None:
        listed = subprocess.run(
            ["git", "ls-files", "*.sh", "*.bash", ".githooks/*"], cwd=ROOT, capture_output=True, text=True, check=False
        ).stdout.split()
        found = listed or [str(p.relative_to(ROOT)) for p in ROOT.rglob("*.sh")]
        covered = {str(s.script.relative_to(ROOT)) for s in SCENARIOS.values()}
        self.assertEqual(sorted(set(found) - covered - NOT_COVERED.keys()), [], "add a scenario")
        self.assertEqual(sorted(n for n in NOT_COVERED if not (ROOT / n).exists()), [], "gone: remove it from NOT_COVERED")


if __name__ == "__main__":
    unittest.main()
