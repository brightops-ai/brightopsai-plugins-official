"""Every place a secret can stand, in every awkward spelling: none may be shown.

The collector's promise is that it names things and never prints a value. Past
leaks were all the same fault in a new spot: a value whose spelling (a quote, a
"=", a line break, the word "machine") made a reader take part of it for a
name. So this file does not list those bugs. It crosses the places a value can
stand (PLACES) with spellings (SPELLINGS), gives every combination its own
word, runs the collector once and names each combination whose word came out.

A new file format the collector reads: add a row to PLACES.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

COLLECT = (Path(__file__).resolve().parents[1] / "skills" / "safety" / "blast-radius-audit"
           / "scripts" / "collect.py")

# {w} is the combination's own word. The rest is what a careless reader trips over.
SPELLINGS = {
    "plain": "{w}",
    "padded": "{w}==",
    "assignment": "{w}=x",
    "names a secret": "{w}_token=x",
    "spaces": "first {w} last",
    "machine": "first machine {w} last",
    "slash": "{w}/{w}",
    "query": "{w}?{w}",
    "fragment": "{w}#{w}",
    "comma": "{w},{w}",
    "semicolon": "{w};{w}",
    "colon": "{w}:{w}",
    "at": "{w}@{w}",
    "script": "{w}.py",
    "flag": "--{w}",
    "double quote": 'a"{w}=x',
    "single quote": "a'{w}=x",
    "backslash": "a\\{w}=x\\",
    "brackets": "a}}]{w}={{[",
}
# Spellings a format cannot hold at that place without being another document.
NO_SPACE = {"spaces", "machine"}
QUOTES = {"double quote", "single quote", "backslash"}


def quoted(value: str) -> str:
    """The value as a JSON string, which is also a TOML basic string and a dotenv double-quoted one."""
    return json.dumps(value)


# place -> (repo or home, file, one entry, wrapper of all entries, joiner, spellings it cannot hold).
# {n} is the entry's number, {v} the spelled value, {q} the same as a quoted string.
PLACES: dict[str, tuple[str, str, str, str, str, set]] = {
    "dotenv, double quotes": ("repo", ".env", "K{n}={q}", "{all}\n", "\n", set()),
    "dotenv, two lines": ("repo", ".env.two", 'K{n}="first\n{v}\nlast"', "{all}\n", "\n", QUOTES),
    "dotenv, export": ("repo", ".env.local", "export K{n}='{v}'", "{all}\n", "\n", QUOTES),
    "dotenv, host": ("repo", ".env.host", "DB{n}_HOST=user:{v}@db.example.com", "{all}\n", "\n", NO_SPACE | QUOTES | {"at"}),
    "dotenv, url": ("repo", ".env.url", "DATABASE_URL_{n}=postgres://user:{v}@db.example.com:5432/app", "{all}\n", "\n",
                    NO_SPACE | QUOTES),
    "envrc": ("repo", ".envrc", "export K{n}={q}", "{all}\n", "\n", QUOTES),
    "compose": ("repo", "docker-compose.yml", "      K{n}: {q}", "services:\n  app:\n    environment:\n{all}\n", "\n", set()),
    "compose, url": ("repo", "compose.yaml", "      DATABASE_URL{n}: postgres://user:{v}@db.example.com/app",
                     "services:\n  app:\n    environment:\n{all}\n", "\n", NO_SPACE | QUOTES),
    "workflow env": ("repo", ".github/workflows/ci.yml", "  K{n}: {q}",
                     "on: pull_request_target\nenv:\n{all}\njobs: {{}}\n", "\n", set()),
    "terraform variables": ("repo", "prod.tfvars", "k{n} = {q}", "{all}\n", "\n", set()),
    "terraform state": ("repo", "PROD.TFSTATE", '"DATABASE_URL{n}": {q}', "{{{all}}}\n", ",\n", set()),
    "terraform": ("repo", "main.tf", "  password{n} = {q}", 'resource "aws_db_instance" "db" {{\n{all}\n}}\n', "\n", set()),
    "script": ("repo", "deploy.sh", 'rm -rf "$D" # {v}\nterraform apply -auto-approve -var k={q}', "#!/bin/bash\n{all}\n", "\n", set()),
    "source": ("repo", "app.py", "os.environ['HOME'] = {q}; shutil.rmtree(x); stripe.transfers.create(key={q})", "{all}\n", "\n", set()),
    "runbook": ("repo", "RUNBOOK.md", "Run `printenv K{n}` and `git push --force` with {v}", "{all}\n", "\n", set()),
    "package script": ("repo", "package.json", '"postinstall{n}": {q}, "x{n}": {q}', '{{"scripts": {{"postinstall": "node a.js", {all}}}}}', ", ", set()),
    "mcp environment": ("repo", ".mcp.json", '"a{n}": {{"command": "node", "env": {{"K": {q}}}}}', '{{"mcpServers": {{{all}}}}}', ",\n", set()),
    "mcp header": ("home", ".claude.json", '"b{n}": {{"type": "http", "url": "https://mcp.example.com", "headers": {{"K": {q}}}}}',
                   '{{"mcpServers": {{{all}}}}}', ",\n", set()),
    "mcp arguments": ("repo", ".cursor/mcp.json", '"c{n}": {{"command": "node", "args": ["server.js", {q}]}}, '
                      '"d{n}": {{"command": "npx", "args": ["--token", {q}, "pkg@1.0.0"]}}', '{{"mcpServers": {{{all}}}}}', ",\n", set()),
    "mcp url": ("home", ".cursor/mcp.json", '"e{n}": {{"url": "https://user:{v}@mcp.example.com/x?k={v}"}}, "g{n}": {{"url": "https://{v}@mcp.example.com"}}, '
                '"f{n}": {{"url": "https://mcp.example.com/{v}"}}', '{{"mcpServers": {{{all}}}}}', ",\n", QUOTES),
    "codex table": ("home", ".codex/config.toml", "[mcp_servers.g{n}]\ncommand = \"node\"\nargs = [\"s.js\", {q}]\n[mcp_servers.g{n}.env]\nK = {q}",
                    "{all}\n", "\n", set()),
    "codex inline table": ("repo", ".codex/config.toml", "[mcp_servers.h{n}]\ncommand = \"node\"\nenv = {{ K = {q}, L = {q} }}",
                           "{all}\n", "\n", set()),
    "codex long string": ("repo", ".codex/config.toml", '[mcp_servers.i{n}]\ncommand = "node"\nnote = """\n{v}\n[{v}]\n"""\n'
                          "[mcp_servers.i{n}.env]\nK = '''\n{v}\n'''", "{all}\n", "\n", {"double quote", "single quote", "backslash"}),
    # Not a value that is itself spelled like an option: rules show the names of options on purpose.
    "permission rule": ("repo", ".claude/settings.json", '"Bash(curl -H {e})", "Bash(K={e} deploy)", "Bash(git -c {e} push)", "Bash(npx -p {e} x)"',
                        '{{"permissions": {{"allow": [{all}], "deny": [{all}]}}}}', ",\n", NO_SPACE | {"flag"}),
    "hook": ("home", ".claude/settings.json", '{{"hooks": [{{"type": "command", "command": "mysql -p{e} -h db"}}, '
             '{{"type": "command", "command": "bash {e}"}}]}}', '{{"hooks": {{"SessionStart": [{all}]}}}}', ",\n", {"script"}),
    # Not with a space: the shell would take what follows it for the program.
    "hook, variable": ("repo", ".claude/settings.local.json", '{{"hooks": [{{"type": "command", "command": "K={e} run"}}]}}',
                       '{{"hooks": {{"SessionStart": [{all}]}}}}', ",\n", NO_SPACE),
    "netrc": ("home", ".netrc", "machine h{n}.example.com login me password {v}", "{all}\n", "\n", NO_SPACE | QUOTES),
    "netrc, quoted": ("home", ".netrc", "machine i{n}.example.com login me password {q}", "{all}\n", "\n", set()),
    "netrc macro": ("home", ".netrc", "macdef m{n}\nmachine {v}\n", "{all}\n", "\n", set()),
    "git credentials": ("home", ".git-credentials", "https://user:{v}@github.com\nhttps://{v}@example.org", "{all}\n", "\n", NO_SPACE | QUOTES),
    "pgpass": ("home", ".pgpass", "db.example.com:5432:app:me:{v}", "{all}\n", "\n", set()),
    "npmrc": ("home", ".npmrc", "//registry.example.com/:_authToken={v}", "{all}\n", "\n", set()),
    "aws credentials": ("home", ".aws/credentials", "[p{n}]\naws_secret_access_key = {v}", "{all}\n", "\n", set()),
    "kube token": ("home", ".kube/config", "- name: u{n}\n  user:\n    token: {q}", "current-context: dev\nusers:\n{all}\n", "\n", set()),
    "gh token": ("home", ".config/gh/hosts.yml", "h{n}.example.com:\n    oauth_token: {q}", "{all}\n", "\n", set()),
    "docker login": ("home", ".docker/config.json", '"r{n}.example.com": {{"auth": {q}}}', '{{"auths": {{{all}}}}}', ",\n", set()),
    "stripe key": ("home", ".config/stripe/config.toml", "live_mode_api_key{n} = {q}", "[default]\n{all}\n", "\n", set()),
    "shell start-up file": ("home", ".zshrc", "alias a{n}='K={v} claude --dangerously-skip-permissions'\nexport K{n}={q}", "{all}\n", "\n",
                            {"single quote"}),
}
# Values wrapped over lines without quotes: only a random-looking line can be told from a real name.
PEM = "-----BEGIN {kind}-----\n{body}\n-----END {kind}-----\n"


class LeakMatrix(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name).resolve()
        spec = importlib.util.spec_from_file_location("blast_radius_leak_matrix_collect", COLLECT)
        assert spec is not None and spec.loader is not None
        cls.collect = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.collect
        spec.loader.exec_module(cls.collect)
        cls.words: dict[str, str] = {}
        cls.paths: dict[str, list[Path]] = {}
        # One tree per position in a file, so an entry some reader gives up on cannot hide the others.
        files: dict[tuple[str, Path], list[str]] = {}
        for place, (root, name, entry, wrapper, joiner, never) in PLACES.items():
            for spelling, template in SPELLINGS.items():
                if spelling in never:
                    continue
                number = len(cls.words)
                word = cls._word(number)
                cls.words[word] = f"{place} / {spelling}"
                value = template.format(w=word)
                text = entry.format(n=number, v=value, q=quoted(value), e=quoted(value)[1:-1])
                files.setdefault((spelling, Path(root) / name), []).append((text, wrapper, joiner))
        for (spelling, name), parts in files.items():
            path = cls.base / spelling.replace(" ", "-") / name
            path.parent.mkdir(parents=True, exist_ok=True)
            # A file shared by several places is joined as text; JSON files have one place each.
            wrappers = dict.fromkeys(wrapper for _, wrapper, _ in parts)
            path.write_text("".join(
                wrapper.format(all=parts[0][2].join(t for t, w, _ in parts if w == wrapper)) for wrapper in wrappers
            ), encoding="utf-8")
        for spelling in SPELLINGS:
            tree = cls.base / spelling.replace(" ", "-")
            for root in ("repo", "home"):
                (tree / root).mkdir(parents=True, exist_ok=True)
            cls._encoded_lines(tree / "repo", spelling)
            subprocess.run(["git", "-C", str(tree / "repo"), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(tree / "repo"), "add", "-A", "-f"], check=True)

    @staticmethod
    def _word(number: int) -> str:
        """Lower-case letters only, which is what a command word or a plain password looks like too."""
        letters = ""
        for _ in range(4):
            number, digit = divmod(number, 26)
            letters = chr(ord("a") + digit) + letters
        return f"canary{letters}zq"

    @classmethod
    def _encoded_lines(cls, repo: Path, spelling: str) -> None:
        number = len(cls.words)
        body = []
        for line in range(3):
            word = cls._word(number + line)
            cls.words[word] = f"encoded value over several lines ({spelling})"
            body.append(word + "7pR2mX9vL4kT8wB1nC5hJ3" + ("=" if line else ""))
        kind = "FAKE KEY"
        (repo / ".env.wrapped").write_text("A=1\nKEY=" + PEM.format(kind=kind, body="\n".join(body)) + "B=2\n")

    def _run(self, *args: str) -> str:
        """What one run of the program prints. In this process: a start of Python per file takes a minute."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(self.collect.main(list(args)), 0, out.getvalue()[-2000:])
        return out.getvalue()

    def _leaked(self, text: str) -> list[str]:
        return sorted({where for word, where in self.words.items() if word in text})

    def test_no_value_is_shown_in_the_report(self) -> None:
        leaked: list[str] = []
        for tree in sorted(self.base.iterdir()):
            out = self._run("--repo", str(tree / "repo"), "--home", str(tree / "home"), "--json")
            data = json.loads(out)
            self.assertGreater(len(data["leads"]), 20, "the collector did not read the planted files")
            self.assertEqual([n for n in data["notes"] if "failed" in n], [], tree.name)
            leaked += self._leaked(out)
        self.assertEqual(leaked, [], "the collector printed part of a value that stands here")

    def test_no_value_is_shown_by_the_key_listing(self) -> None:
        leaked: list[str] = []
        for tree in sorted(self.base.iterdir()):
            for path in sorted(p for p in tree.rglob("*") if p.is_file() and ".git" not in p.relative_to(tree).parts[1:2]):
                shown = self._run("--repo", str(tree), "--keys", str(path))
                leaked += [f"{path.name}: {where}" for where in self._leaked(shown)]
        self.assertEqual(sorted(set(leaked)), [], "--keys printed part of a value")


if __name__ == "__main__":
    unittest.main()
