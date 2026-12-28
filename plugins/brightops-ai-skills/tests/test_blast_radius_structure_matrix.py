"""The words of a setting count only where the setting really stands.

Past wrong leads had one cause: the collector found the right words in a comment,
in another block or in a script, or missed them in another legal way to write the
same thing. So each setting is written in every legal way (it counts) and in the
places that only look like it (it does not), and the answer must follow the
structure. A new way to write one of these: add a row.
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

DATABASE = 'resource "aws_db_instance" "main" {\n  engine = "postgres"\n%s\n}\n'
GUARD = "prevent_destroy = true"
# what stands there -> (is the database protected?, the file)
TERRAFORM = {
    "in its lifecycle block": (True, DATABASE % f"  lifecycle {{\n    {GUARD}\n  }}"),
    "in a lifecycle block on one line": (True, DATABASE % f"  lifecycle {{ {GUARD} }}"),
    "after another lifecycle argument": (True, DATABASE % f"  lifecycle {{\n    ignore_changes = [tags]\n    {GUARD}\n  }}"),
    "deletion_protection": (True, DATABASE % "  deletion_protection = true"),
    "nothing": (False, DATABASE % ""),
    "set to false": (False, DATABASE % "  lifecycle {\n    prevent_destroy = false\n  }"),
    "# comment": (False, DATABASE % f"  lifecycle {{\n    # {GUARD}\n  }}"),
    "// comment": (False, DATABASE % f"  lifecycle {{\n    // {GUARD}\n  }}"),
    "/* comment */": (False, DATABASE % f"  /* lifecycle {{\n    {GUARD}\n  }} */"),
    "outside a lifecycle block": (False, DATABASE % f"  {GUARD}"),
    "in a tags map": (False, DATABASE % f"  tags = {{\n    {GUARD}\n    deletion_protection = true\n  }}"),
    "in a block inside lifecycle": (False, DATABASE % f"  lifecycle {{\n    precondition {{\n      {GUARD}\n    }}\n  }}"),
    "in the next resource": (
        False, DATABASE % "" + f'resource "null_resource" "x" {{\n  lifecycle {{\n    {GUARD}\n  }}\n}}\n'),
}

HEAD = "on: push\n"
JOB = "jobs:\n  build:\n    runs-on: ubuntu-latest\n%s    steps:\n      - run: make\n"
# what stands there -> (does the workflow grant write access?, the file)
WORKFLOW = {
    "block": (True, HEAD + "permissions:\n  contents: write\n" + JOB % ""),
    "block with a comment": (True, HEAD + "permissions: # needed\n  contents: write # to tag\n" + JOB % ""),
    "flow mapping": (True, HEAD + "permissions: { contents: write, issues: read }\n" + JOB % ""),
    "quoted": (True, HEAD + "\"permissions\":\n  'contents': \"write\"\n" + JOB % ""),
    "write-all": (True, HEAD + "permissions: write-all\n" + JOB % ""),
    "on one job": (True, HEAD + JOB % "    permissions:\n      id-token: write\n"),
    "nothing": (False, HEAD + JOB % ""),
    "read": (False, HEAD + "permissions:\n  contents: read\n" + JOB % ""),
    "comment": (False, HEAD + "permissions:\n  contents: read\n  # contents: write\n" + JOB % ""),
    "env variable": (False, HEAD + "permissions:\n  contents: read\nenv:\n  MODE: write\n" + JOB % ""),
    "in a script": (False, HEAD + JOB % "" + "      - run: |\n          permissions:\n            contents: write\n"),
    "in a folded script": (False, HEAD + JOB % "" + "      - run: >-\n          permissions:\n            contents: write\n"),
    "action input": (False, HEAD + JOB % "" + "      - uses: a/b@v1\n        with:\n          access: write\n"),
}

ORIGIN = {
    "https://github.com/acme/demo.git": True,
    "git@github.com:acme/demo.git": True,
    "ssh://git@github.com/acme/demo": True,
    "ssh://git@github.com:22/acme/demo.git": True,
    "https://github.com.example.org/acme/demo.git": False,
    "https://notgithub.com/acme/demo.git": False,
    "https://example.org/github.com/acme/demo.git": False,
}


class StructureMatrix(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("collect_structure", COLLECT)
        assert spec is not None and spec.loader is not None
        cls.collect = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.collect
        cls.addClassCleanup(sys.modules.pop, spec.name)
        spec.loader.exec_module(cls.collect)

    def leads(self, files: dict[str, str]) -> list[dict]:
        with tempfile.TemporaryDirectory() as folder:
            repo, home = Path(folder, "repo"), Path(folder, "home")
            home.mkdir()
            for name, text in files.items():
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = self.collect.main(["--repo", str(repo), "--home", str(home), "--json"])
            self.assertEqual(code, 0, out.getvalue()[-2000:])
            return json.loads(out.getvalue())["leads"]

    def test_a_database_is_protected_only_by_its_own_setting(self) -> None:
        names = {f"infra/case{n}/main.tf": case for n, case in enumerate(TERRAFORM)}
        leads = self.leads({name: TERRAFORM[case][1] for name, case in names.items()})
        reported = {lead["loc"].rpartition(":")[0] for lead in leads if lead["kind"] == "unprotected-data-resource"}
        got = {case: name not in reported for name, case in names.items()}
        self.assertEqual(got, {case: protected for case, (protected, _) in TERRAFORM.items()})

    def test_a_workflow_can_write_only_when_it_says_so(self) -> None:
        names = {f".github/workflows/case{n}.yml": case for n, case in enumerate(WORKFLOW)}
        leads = self.leads({name: WORKFLOW[case][1] for name, case in names.items()})
        got = {names[lead["loc"]]: "write permissions:" in lead["note"].lower()
               for lead in leads if lead["kind"] == "workflow"}
        self.assertEqual(got, {case: writes for case, (writes, _) in WORKFLOW.items()})

    def test_only_github_is_taken_for_github(self) -> None:
        got = {url: self.collect.github_slug(url) == ("acme", "demo") for url in ORIGIN}
        self.assertEqual(got, ORIGIN)


if __name__ == "__main__":
    unittest.main()
