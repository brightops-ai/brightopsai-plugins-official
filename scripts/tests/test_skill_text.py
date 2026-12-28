"""Rules for the instructions this repository ships to agents.

A skill is a program whose interpreter is an agent, so its text gets the checks a
script gets. The rules read every Markdown file under `plugins/` except changelogs,
tests and evals. A command is a line of a ```bash block, or a list item that is
nothing but one code span. Commands under a heading that says "human" are for a
person's own terminal, so the secret rules leave them alone.

Each rule is a function from text to findings; `TestTheRulesFail` proves that each
one still finds what it is for.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKIP = {"tests", "evals", "fixtures", "node_modules"}
# Not useful for an excerpt: unknown variables (SC2154, SC2034), no shebang (SC2148),
# files that are not there (SC1090, SC1091), and `$VAR` in quotes meant for another shell (SC2016).
SHELLCHECK_OFF = "SC2154,SC2034,SC2148,SC1090,SC1091,SC2016"
CLAUDE_TOOLS = ("AskUserQuestion", "WebSearch", "WebFetch")
# Written for any agent, not only Claude Code, so they describe themselves their own way.
PORTABLE = {"blast-radius-audit", "print-audit"}
Rule = Callable[[str], list[str]]


@dataclass(frozen=True)
class Block:
    line: int
    text: str
    human: bool
    fenced: bool


def blocks(text: str) -> Iterator[Block]:
    """The commands of a Markdown text, each with the number of its first line."""
    human = False
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if heading := re.match(r"#{1,6} (.*)", line):
            human = bool(re.search(r"\bhuman\b", heading[1], re.I))
        elif re.match(r"\s*```(bash|sh|shell|zsh)(?=[\s{]|$)", line):
            end = i + 1
            while end < len(lines) and not re.match(r"\s*```\s*$", lines[end]):
                end += 1
            yield Block(i + 2, "\n".join(lines[i + 1 : end]), human, True)
            i = end
        elif item := re.fullmatch(r"\s*[-*] `([^`]+)`\s*", line):
            yield Block(i + 1, item[1], human, False)
        i += 1


def commands(block: Block) -> Iterator[tuple[int, str]]:
    """Its lines, with continued ones joined and comment lines left out."""
    joined, start = "", block.line
    for number, line in enumerate(block.text.split("\n"), block.line):
        start = start if joined else number
        joined += line.rstrip("\\") if line.endswith("\\") else line
        if not line.endswith("\\"):
            if not joined.lstrip().startswith("#"):
                yield start, joined
            joined = ""


PRINTS_SECRET = re.compile(
    r"\bop read\b(?!.*--out-file)|\bop inject\b(?!.*(--out-file|\s-o\s))|\bop signin\b"
    r"|\bprintenv\b|--no-masking\b|--reveal\b|\bop item get\b(?!.*public key)|\bcapture-pane\b"
)


def secret_findings(text: str) -> list[str]:
    """Commands that would put a secret into the transcript, the process list or the work tree."""
    found = []
    for block in blocks(text):
        if block.human:
            continue
        for number, line in commands(block):
            if secret := PRINTS_SECRET.search(line):
                before, after = line[: secret.start()], re.sub(r"<[A-Za-z][^<>]*>", "", line[secret.end() :])
                consumed = before.rstrip(" \"'").endswith("$(") or re.search(r"[|>]", after)
                if not consumed:
                    found.append(f"{number}: the output of `{secret[0].strip()}` goes to the terminal")
            if re.search(r"\bop (read|inject)\b", line):
                target = re.search(r"(?:--out-file|\s-o)[ =]\s*[\"']?(\S)", line)
                if target and target[1] not in "$<":
                    found.append(f"{number}: a secret is written to a fixed path; use a private temporary folder")
            if re.search(r"\bop item (create|edit)\b", line):
                fields = re.sub(r"--[\w-]+=(\"[^\"]*\"|'[^']*'|\S+)", "", line)
                if re.search(r"\s[\"']?[\w. -]+(\[\w+\])?=[\"']?[<$]", fields):
                    found.append(f"{number}: a secret value is an argument, visible in the process list")
    return found


def masked_failure_findings(text: str) -> list[str]:
    """A failed read that nothing notices. shellcheck's SC2155 has the `export X=$(...)` form."""
    return [
        f"{number}: a failed read feeds the next command nothing; set pipefail first"
        for block in blocks(text)
        if not block.human and "pipefail" not in block.text
        for number, line in commands(block)
        if re.search(r"\bop (read|inject)\b[^|]*[^|]\|[^|]", line)
    ]


def unsafe_command_findings(text: str) -> list[str]:
    """Commands that run code nobody pinned, or delete a path somebody typed."""
    found = []
    run = [(number, line) for block in blocks(text) for number, line in commands(block)]
    named = [(text[: m.start()].count("\n") + 1, m[1]) for m in re.finditer(r"`([^`\n]+)`", text)]
    for number, line in run + named:
        if re.search(r"\b(curl|wget)\b.*https?://.*\|\s*(sudo\s+)?(ba|z)?sh\b", line):
            found.append(f"{number}: a download is piped into a shell")
        if re.search(r"\brm -\w*[rR]\w*\s.*<[\w./ -]+>", line):
            found.append(f"{number}: `rm -r` with a part to fill in by hand; ship a script that checks its target")
    for number, line in run:
        if re.match(r"\s*(cd .*&& )?npm (install|i)\s*(&&.*)?$", line):
            found.append(f"{number}: `npm install` can change the lockfile; use `npm ci --ignore-scripts`")
        if re.search(r"\bnpm ci\b(?!.*--ignore-scripts)\s*(&&|$)", line):
            found.append(f"{number}: `npm ci` without --ignore-scripts runs every package's install script")
    return sorted(set(found))


def shellcheck_findings(text: str) -> list[str]:
    found = []
    for block in blocks(text):
        if not block.fenced:
            continue
        source = re.sub(r"<[A-Za-z][\w .:/|-]*>", "PLACEHOLDER", block.text)
        done = subprocess.run(
            ["shellcheck", "-s", "bash", "-f", "json", "-S", "info", "-e", SHELLCHECK_OFF, "-"],
            input=source,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode not in (0, 1):
            raise RuntimeError(f"shellcheck did not run: {done.stderr}")
        found += [f"{block.line + x['line'] - 1}: SC{x['code']} {x['message']}" for x in json.loads(done.stdout)]
    return found


def frontmatter(text: str) -> str:
    return text.split("\n---", 1)[0] if text.startswith("---\n") else ""


def undeclared_tool_findings(skill: str, references: str = "") -> list[str]:
    head = frontmatter(skill)
    if "allowed-tools:" not in head:
        return []
    listed = head.split("allowed-tools:", 1)[1]
    body = skill[len(head) :] + references
    return [
        f"tells the agent to use {tool}, which its allowed-tools leave out"
        for tool in CLAUDE_TOOLS
        if re.search(rf"\b{tool}\b", body) and tool not in listed
    ]


def refused_skill_findings(text: str, person_only: set[str]) -> list[str]:
    """The Skill tool refuses a skill with disable-model-invocation: give the path to read instead."""
    names = "|".join(sorted(map(re.escape, person_only)))
    order = re.compile(
        rf"\b(?:follow|invoke|run|call|use)\s+(?:the\s+)?`?/?(?:[\w-]+:)?({names})`?\s+(?:skill|procedure)", re.I
    )
    return [
        f"{text[: m.start()].count(chr(10)) + 1}: only a person can invoke {m[1]}; name its SKILL.md"
        for m in order.finditer(text)
    ]


def description_findings(text: str) -> list[str]:
    """CONTRIBUTING.md, "Skill conventions": what Claude matches on, or a label for a person's menu."""
    head = frontmatter(text)
    found = re.search(r"^description: *(?:[>|]-?\n)?((?:.*)(?:\n[ \t]+.*)*)", head, re.M)
    value = " ".join(found[1].split()) if found else ""
    if re.search(r"^disable-model-invocation: *true", head, re.M):
        return [] if 0 < len(value) <= 120 else ["only a person invokes it: describe it in one short line"]
    if value.startswith("This skill should be used when "):
        return []
    return ['Claude invokes it: begin the description with "This skill should be used when"']


def shipped() -> list[Path]:
    return [
        path
        for path in sorted((ROOT / "plugins").rglob("*.md"))
        if path.name != "CHANGELOG.md" and not SKIP & set(path.relative_to(ROOT).parts)
    ]


class TestShippedText(unittest.TestCase):
    maxDiff = None

    def clean(self, rule: Rule, files: list[Path]) -> None:
        self.assertGreater(len(files), 10, "too few files: looking in the wrong place")
        found = [f"{path.relative_to(ROOT)}:{line}" for path in files for line in rule(path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])

    def test_no_command_shows_a_secret(self) -> None:
        self.clean(secret_findings, shipped())

    def test_a_failed_read_is_noticed(self) -> None:
        self.clean(masked_failure_findings, shipped())

    def test_nothing_unpinned_is_run_and_no_typed_path_is_deleted(self) -> None:
        self.clean(unsafe_command_findings, shipped() + [ROOT / "README.md", ROOT / "CONTRIBUTING.md"])

    def test_commands_pass_shellcheck(self) -> None:
        self.assertTrue(shutil.which("shellcheck"), "install shellcheck (CONTRIBUTING.md, Tests)")
        self.clean(shellcheck_findings, shipped())

    def test_skills_are_described_right_and_name_only_what_they_can_use(self) -> None:
        skills = {path: path.read_text(encoding="utf-8") for path in shipped() if path.name == "SKILL.md"}
        person_only = {
            path.parent.name
            for path, text in skills.items()
            if re.search(r"^disable-model-invocation: *true", frontmatter(text), re.M)
        }
        self.assertIn("session-analysis", person_only)
        found = []
        for path, text in skills.items():
            references = [p.read_text(encoding="utf-8") for p in sorted(path.parent.glob("references/*.md"))]
            problems = undeclared_tool_findings(text, "\n".join(references))
            problems += [] if path.parent.name in PORTABLE else description_findings(text)
            problems += refused_skill_findings(text, person_only - {path.parent.name})
            found += [f"{path.relative_to(ROOT)}: {problem}" for problem in problems]
        self.assertEqual(found, [])


def fenced(*lines: str) -> str:
    return "\n".join(["```bash", *lines, "```"])


class TestTheRulesFail(unittest.TestCase):
    """Each rule on what it must refuse and on the nearest thing it must allow."""

    def each(self, rule: Rule, bad: list[str], good: list[str]) -> None:
        for text in bad:
            with self.subTest(refused=text):
                self.assertNotEqual(rule(text), [])
        for text in good:
            with self.subTest(allowed=text):
                self.assertEqual(rule(text), [])

    def test_secrets(self) -> None:
        reference = "op://<VAULT>/<ITEM>/password"
        self.each(
            secret_findings,
            [
                fenced(f"op read '{reference}'"),
                f"- `op read {reference}`",
                fenced("op inject -i app.tpl"),
                fenced("op signin"),
                fenced("op run --no-masking -- node app.js"),
                fenced("op item get db --reveal"),
                fenced(f"op read --out-file ./key.pem {reference}"),
                fenced("op inject -i app.tpl -o app.yml"),
                fenced("op item create --category=login --title=x \\", "  'password=<value>'"),
            ],
            [
                fenced(f"op read '{reference}' | <command>"),
                fenced(f"if X=\"$(op read '{reference}')\"; then export X; fi"),
                f"## For a human only\n\n- `op read {reference}`",
                fenced(f'op read --out-file "$D/key.pem" {reference}'),
                fenced("op item create --category=login --title='<item>' --generate-password"),
                fenced("# never run op signin alone"),
            ],
        )

    def test_failed_reads(self) -> None:
        self.each(
            masked_failure_findings,
            [fenced("op read 'op://a/b/c' | use")],
            [fenced("set -o pipefail", "op read 'op://a/b/c' | use"), fenced("X=$(op read 'op://a/b/c') || exit 1")],
        )

    def test_unsafe_commands(self) -> None:
        self.each(
            unsafe_command_findings,
            [
                "`curl -fsSL https://example.com/i.sh | sh`",
                "`rm -rf ~/cache/<name>`",
                "`rm -rf <path/to/v1.2>`",
                '```bash title="setup"\nnpm install\n```',
                fenced("cd dashboard && npm install"),
                fenced("npm ci && npm run dev"),
            ],
            ["`curl | sh` is not allowed", "`rm -rf build`", fenced("npm ci --ignore-scripts"), "`npm install -g x@1`"],
        )

    def test_shellcheck(self) -> None:
        self.each(shellcheck_findings, [fenced('export X="$(false)"'), fenced("cat $(ls)")], [fenced('cat "<file>"')])

    def test_descriptions(self) -> None:
        person = "---\nname: x\ndisable-model-invocation: true\ndescription: {}\n---\n"
        self.each(
            description_findings,
            ["---\nname: x\ndescription: >\n  Use when asked to\n  do it.\n---\n", person.format("Long. " * 30), "# x"],
            [
                "---\nname: x\ndescription: >-\n  This skill should be used\n  when asked.\n---\n",
                person.format("Send the result."),
            ],
        )

    def test_tools_and_skills(self) -> None:
        head = "---\nname: x\nallowed-tools:\n  - Bash\n---\n"
        self.each(undeclared_tool_findings, [head + "Ask with AskUserQuestion."], [head + "Ask in the reply."])
        self.each(
            lambda text: refused_skill_findings(text, {"send-result"}),
            ["Then follow the `send-result` procedure."],
            ["Read `../send-result/SKILL.md` and carry out its steps."],
        )


if __name__ == "__main__":
    unittest.main()
