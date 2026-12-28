""".claude/hooks/install-plugins.sh — installs a plugin only on a sure "missing".

The hook carries a Python program that reads `claude plugin list --json`, and
installs when no row for the plugin applies to this project. The
listing is untrusted input: anything but a well-formed listing must make the
answer "unknown" (warn, install nothing), never "missing".

Two layers:

* `TestListingDecision` loads that program out of the hook file and calls its
  `decide` in this process, which is what lets it try thousands of malformed
  listings: wrong types at every
  level, non-standard JSON, oversized values, and seeded random damage checked
  against a validator written separately in this file.
* `TestInstallPluginsHook` runs a copy of the hook in a throwaway repository,
  with a stand-in `claude` first on PATH that serves a canned listing and
  records its calls.

The real CLI is never run, and the real git and Claude configuration are never
read or written: HOME and the git config variables point into the temp
directory.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import subprocess
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / ".claude" / "hooks"
HOOK = HOOKS / "install-plugins.sh"
PLUGIN = "mattpocock-skills@claude-plugins-official"
OTHER = "another@marketplace"

INSTALL = f"claude plugin install {PLUGIN} -y"
UNKNOWN = f"WARNING: cannot tell whether {PLUGIN} is installed"


def _load_helper() -> types.ModuleType:
    """The program between the hook's two PLUGIN_STATUS_PY lines, as a module."""
    lines = HOOK.read_text(encoding="utf-8").split("\n")
    opens = [i for i, line in enumerate(lines) if "<<'PLUGIN_STATUS_PY'" in line]
    closes = [i for i, line in enumerate(lines) if line == "PLUGIN_STATUS_PY"]
    if len(opens) != 1 or len(closes) != 1 or closes[0] <= opens[0]:
        raise AssertionError(f"expected one PLUGIN_STATUS_PY heredoc in {HOOK.name}: {opens}, {closes}")
    source = "\n".join(lines[opens[0] + 1 : closes[0]]) + "\n"
    module = types.ModuleType("plugin_status")
    exec(compile(source, f"{HOOK.name}:PLUGIN_STATUS_PY", "exec"), module.__dict__)  # noqa: S102 - this repo's own hook
    return module


def _row(**fields: object) -> dict[str, object]:
    """A well-formed user-scope row for PLUGIN; `...` as a value drops the key."""
    row: dict[str, object] = {"id": PLUGIN, "version": "1.2.3", "scope": "user", "enabled": True}
    row.update(fields)
    return {key: value for key, value in row.items() if value is not ...}


# Values no field of a row should hold. Each field also has its own list below.
JUNK = (
    None,
    True,
    False,
    0,
    7,
    1.5,
    "",
    " ",
    "    ",
    "\t",
    "\n",
    [],
    {},
    [PLUGIN],
    {"id": PLUGIN},
    [[PLUGIN]],
    "x" * 100_000,
    "line\nbreak",
    "esc\x1b[2K",
    "nul\x00byte",
    "\ud800",
    " ",
)

BAD_IDS = JUNK + (
    "mattpocock-skills",  # no marketplace
    "@claude-plugins-official",
    "mattpocock-skills@",
    "a@b@c",
    " " + PLUGIN,
    PLUGIN + " ",
    PLUGIN + "\n",
    "matt pocock@claude-plugins-official",
    "-leading@marketplace",
    "name@marketplace/",
    "../x@marketplace",
    "ñame@marketplace",
)

BAD_SCOPES = JUNK + ("User", "user ", " user", "us er", "user\n", "1user", "-user", "x" * 33)

# A version may be absent; one that is there has to look like one.
BAD_VERSIONS = JUNK + (
    "1.2.3 ",
    " 1.2.3",
    "1.2.3\n",
    "1.2.3 (user scope), 9.9.9",
    "-1",
    "x" * 65,
)

# The other fields the CLI emits, each with values that are not its shape.
BAD_FLAGS = tuple(v for v in JUNK if v is not True and v is not False) + ("true", "false", 1, "yes")
BAD_TIMESTAMPS = JUNK + (
    "2026-01-01",
    "2026-01-01 10:00:00Z",
    "2026-01-01T10:00:00",
    "2026-01-01T10:00:00Z ",
    "2026-01-01T10:00:00Z\n",
    "yesterday",
    1767261600,
)

# For a project or local row. Absent and null are bad there too.
BAD_PATHS = JUNK + (
    ...,
    ".",
    "..",
    "repo",
    "./repo",
    "~/repo",
    "/tmp/no\x00such",
    "/tmp/line\nbreak",
    "/tmp/esc\x1b",
    "/tmp/\ud800",
    "/tmp/c1\u009b",
    "/tmp/sep ",
    "/" + "x" * 5000,
)

# Text that is not one strict JSON document holding a list.
NOT_A_LISTING = {
    "empty": "",
    "whitespace": " \n\t ",
    "truncated": "[",
    "truncated row": '[{"id":',
    "trailing junk": "[] garbage",
    "two documents": "[][]",
    "trailing comma": '[{"id":"a@b","scope":"user"},]',
    "single quotes": "[{'id':'a@b','scope':'user'}]",
    "comment": '[] // none',
    "NaN": '[{"id":"another@example","scope":"user","version":NaN}]',
    "Infinity": '[{"id":"another@example","scope":"user","n":Infinity}]',
    "-Infinity": '[{"id":"another@example","scope":"user","n":-Infinity}]',
    "bare NaN": "NaN",
    "float out of range": '[{"id":"another@example","scope":"user","n":1e999}]',
    "duplicate id, target first": f'[{{"id":"{PLUGIN}","id":"other@example","scope":"user"}}]',
    "duplicate id, target last": f'[{{"id":"other@example","id":"{PLUGIN}","scope":"user"}}]',
    "duplicate scope": '[{"id":"other@example","scope":"user","scope":"user"}]',
    "duplicate key in a field we ignore": '[{"id":"other@example","scope":"user","x":{"a":1,"a":2}}]',
    "byte order mark": "﻿[]",
    "raw control character in a string": '[{"id":"other@example","scope":"user","note":"a\tb"}]',
    "null": "null",
    "true": "true",
    "number": "0",
    "string": f'"{PLUGIN}"',
    "object": "{}",
    "object holding the list": '{"plugins":[]}',
    "object keyed by id": json.dumps({PLUGIN: {"scope": "user"}}),
    "list in a list": "[[]]",
    "row in a list in a list": json.dumps([[_row()]]),
    "string row": json.dumps([PLUGIN]),
    "null row": "[null]",
    "number row": "[0]",
    "a good row then a bad one": json.dumps([_row(id=OTHER), None]),
    "one level deeper than the bound": '[{"id":"other@example","scope":"user","x":'
    + "[" * 15
    + "]" * 15
    + "}]",
    "an integer longer than the bound": '[{"id":"other@example","scope":"user","x":' + "9" * 33 + "}]",
    "an integer far longer than the bound": '[{"id":"other@example","scope":"user","x":' + "9" * 5000 + "}]",
    "a float longer than the bound": '[{"id":"other@example","scope":"user","x":0.' + "1" * 40 + "}]",
    "deep nesting": "[" * 100_000,
    "deep nesting, closed": "[" * 100_000 + "]" * 100_000,
    "deep nesting in an ignored field": '[{"id":"other@example","scope":"user","x":'
    + "[" * 100_000
    + "]" * 100_000
    + "}]",
}

NOT_A_LISTING_BYTES = {
    "invalid UTF-8": b'[{"id":"other@example","scope":"user","note":"\xff"}]',
    "UTF-16": "[]".encode("utf-16"),
    "raw NUL between the brackets": b"[\x00]",
    "raw NUL after the listing": b"[]\x00",
    "larger than the cap": b"[" + b" " * (4 * 1024 * 1024) + b"]",
}


def well_formed(text: str) -> bool:
    """This file's own reading of "a listing the hook may act on".

    Written separately from the hook's program, with a different parser set-up
    and plain string checks, so the random test below compares two
    implementations rather than one with itself.
    """

    def refuse(_):
        raise ValueError

    def pairs(items):
        keys = [key for key, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError
        return dict(items)

    def number(convert):
        def parse(digits):
            if len(digits) > 32:
                raise ValueError
            value = convert(digits)
            if value in (float("inf"), float("-inf")):
                raise ValueError
            return value

        return parse

    def depth(value) -> int:
        if isinstance(value, dict):
            return 1 + max((depth(v) for v in value.values()), default=0)
        if isinstance(value, list):
            return 1 + max((depth(v) for v in value), default=0)
        return 0

    def clean_path(path) -> bool:
        if type(path) is not str or not path.startswith("/") or len(path) > 4096:
            return False
        if any(ord(c) < 32 or 127 <= ord(c) < 160 or 0xD800 <= ord(c) <= 0xDFFF for c in path):
            return False
        return "\u2028" not in path and "\u2029" not in path

    def timestamp(value) -> bool:
        if type(value) is not str or len(value) < 20 or value[10] != "T":
            return False
        date, clock = value[:10], value[11:]
        if [len(part) for part in date.split("-")] != [4, 2, 2] or not date.replace("-", "").isascii():
            return False
        if not date.replace("-", "").isdigit():
            return False
        if clock.endswith("Z"):
            clock = clock[:-1]
        elif len(clock) > 6 and clock[-6] in "+-" and clock[-3] == ":":
            zone = clock[-5:].replace(":", "")
            if len(zone) != 4 or not (zone.isascii() and zone.isdigit()):
                return False
            clock = clock[:-6]
        else:
            return False
        whole, dot, fraction = clock.partition(".")
        if dot and not (1 <= len(fraction) <= 9 and fraction.isascii() and fraction.isdigit()):
            return False
        parts = whole.split(":")
        return [len(part) for part in parts] == [2, 2, 2] and all(p.isascii() and p.isdigit() for p in parts)

    try:
        # The listing arrives as bytes; text that is not UTF-8 is not a listing.
        text.encode("utf-8")
        # Nesting is counted on the text first, as brackets outside strings,
        # because a parser's own limit differs between Python versions.
        level, quoted, skip = 0, False, False
        for char in text:
            if quoted:
                if skip:
                    skip = False
                elif char == "\\":
                    skip = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in "[{":
                level += 1
                if level > 16:
                    return False
            elif char in "]}":
                level -= 1
        rows = json.loads(
            text,
            parse_constant=refuse,
            object_pairs_hook=pairs,
            parse_float=number(float),
            parse_int=number(int),
        )
    except (ValueError, RecursionError):
        return False
    if type(rows) is not list or depth(rows) > 16:
        return False
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    alnum = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
    for row in rows:
        if type(row) is not dict:
            return False
        ident = row.get("id")
        if type(ident) is not str or ident.count("@") != 1:
            return False
        for part in ident.split("@"):
            if not 1 <= len(part) <= 128 or not set(part) <= allowed:
                return False
            if part[0] not in alnum or part[-1] not in alnum:
                return False
        scope = row.get("scope")
        if type(scope) is not str or not 1 <= len(scope) <= 32:
            return False
        if not set(scope) <= set("abcdefghijklmnopqrstuvwxyz-") or scope[0] == "-":
            return False
        if "version" in row:
            version = row["version"]
            if type(version) is not str or not 1 <= len(version) <= 64:
                return False
            if not set(version) <= allowed | {"+"} or version[0] not in alnum:
                return False
        for flag in ("enabled", "projectEnabled"):
            if flag in row and type(row[flag]) is not bool:
                return False
        for stamp in ("installedAt", "lastUpdated"):
            if stamp in row and not timestamp(row[stamp]):
                return False
        for path in ("installPath", "projectPath"):
            if path in row and not clean_path(row[path]):
                return False
        if scope in ("project", "local") and "projectPath" not in row:
            return False
        if ident == PLUGIN and scope not in ("user", "managed", "project", "local"):
            return False
    return True


class TestListingDecision(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.helper = _load_helper()

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.root = self.base / "repo"
        self.root.mkdir()
        self.elsewhere = str(self.base / "other-project")

    def decide(self, listing: object) -> str:
        if isinstance(listing, bytes):
            raw = listing
        elif isinstance(listing, str):
            raw = listing.encode("utf-8", "surrogatepass")
        else:
            raw = json.dumps(listing).encode("utf-8")
        return self.helper.decide(raw, PLUGIN, str(self.root))

    def assert_unknown(self, listing: object) -> None:
        with self.assertRaises(self.helper.Malformed):
            self.decide(listing)

    # -- answers it must still give -------------------------------------------

    def test_well_formed_listings_are_answered(self) -> None:
        here = str(self.root)
        for label, rows, want in (
            ("empty", [], ""),
            ("another plugin", [_row(id=OTHER)], ""),
            ("an id that shares a suffix", [_row(id="x" + PLUGIN)], ""),
            ("another project", [_row(scope="project", projectPath=self.elsewhere)], ""),
            ("another plugin, scope not known here", [_row(id=OTHER, scope="synced")], ""),
            ("user", [_row()], "1.2.3 (user scope)"),
            ("no version", [_row(scope="managed", version=...)], "unknown version (managed scope)"),
            ("a git revision as version", [_row(version="0a1b2c3d4e5f")], "0a1b2c3d4e5f (user scope)"),
            ("this project", [_row(scope="local", projectPath=here)], "1.2.3 (local scope)"),
            ("this project, trailing slash", [_row(scope="project", projectPath=here + "/")], "1.2.3 (project scope)"),
            (
                "two scopes",
                [_row(), _row(scope="project", projectPath=here, version="2.0.0")],
                "1.2.3 (user scope), 2.0.0 (project scope)",
            ),
            (
                "fields this hook does not read",
                [_row(futureField="/x", other=None, nested={"a": [1, 2.5, None, True]})],
                "1.2.3 (user scope)",
            ),
            (
                "every field the CLI emits",
                [
                    _row(
                        scope="project",
                        projectPath=here,
                        projectEnabled=False,
                        installPath="/cache/plugin/1.2.3",
                        installedAt="2026-05-01T10:20:30.123Z",
                        lastUpdated="2026-05-01T10:20:30+02:00",
                    )
                ],
                "1.2.3 (project scope)",
            ),
        ):
            with self.subTest(listing=label):
                self.assertEqual(self.decide(rows), want)

    # -- the four listings the review found, and their neighbours -------------

    def test_listings_that_used_to_trigger_an_install(self) -> None:
        for label, listing in (
            ("whitespace-only id", [{"id": "    ", "scope": "user", "version": "1.0.0"}]),
            ("NUL in a project path", [_row(scope="project", projectPath="/tmp/no\x00such")]),
            ("lone surrogate in a project path", [_row(scope="project", projectPath="/tmp/\ud800")]),
            ("duplicate id keys", NOT_A_LISTING["duplicate id, target first"]),
            ("NaN", NOT_A_LISTING["NaN"]),
            # Wrong types in fields the CLI emits, on a row for another plugin.
            (
                "metadata of the wrong types",
                [_row(id=OTHER, enabled=[], projectEnabled={}, installPath=42, installedAt=False, lastUpdated=[])],
            ),
            ("enabled as a list, installPath as a number", [{"id": OTHER, "scope": "user", "enabled": [], "installPath": 42}]),
            ("lone surrogate in installPath", [_row(id=OTHER, installPath="\ud800")]),
            ("null version", [_row(id=OTHER, version=None)]),
            ("null projectPath", [_row(id=OTHER, projectPath=None)]),
        ):
            with self.subTest(listing=label):
                self.assert_unknown(listing)

    def test_bounds_are_the_hooks_own_not_the_interpreters(self) -> None:
        # Python 3.15 parses 100,000 nested arrays without complaint, and
        # older versions refuse a 5,000-digit integer that 3.9 accepts. The
        # answer must not depend on either, so the bounds are checked here at
        # their edges, where no interpreter limit is anywhere near.
        def nested(levels: int) -> str:
            # The list is level 1 and the row level 2.
            return '[{"id":"other@example","scope":"user","x":' + "[" * (levels - 2) + "]" * (levels - 2) + "}]"

        self.assertEqual(self.decide(nested(16)), "")
        self.assert_unknown(nested(17))
        self.assert_unknown(nested(100_000))
        self.assert_unknown("[" * 17 + "]" * 17)
        # Brackets inside a string are text, not nesting.
        self.assertEqual(self.decide([_row(id=OTHER, note="[" * 500 + '"' + "{" * 500 + "\\")]), "")

        def number(text: str) -> str:
            return '[{"id":"other@example","scope":"user","x":' + text + "}]"

        self.assertEqual(self.decide(number("9" * 32)), "")
        self.assert_unknown(number("9" * 33))
        self.assert_unknown(number("9" * 5000))
        self.assertEqual(self.decide(number("0." + "1" * 30)), "")
        self.assert_unknown(number("0." + "1" * 31))
        self.assert_unknown(number("1e999"))

    def test_a_project_row_is_matched_by_directory_not_by_spelling(self) -> None:
        here = str(self.root)
        link = self.base / "link"
        os.symlink(self.root, link)
        (self.root / "inner").mkdir()
        for label, path in (
            ("trailing slash", here + "/"),
            ("through a link", str(link)),
            ("with a dot-dot", str(self.root / "inner" / "..")),
        ):
            with self.subTest(spelling=label):
                self.assertEqual(self.decide([_row(scope="project", projectPath=path)]), "1.2.3 (project scope)")
        for label, path in (
            ("another directory", self.elsewhere),
            ("a directory that does not exist", here + "-gone"),
            ("a directory inside", str(self.root / "inner")),
        ):
            with self.subTest(spelling=label):
                self.assertEqual(self.decide([_row(scope="project", projectPath=path)]), "")
        # Capitals: one project where the filesystem ignores them, two where
        # it does not. Either way the answer is the filesystem's.
        mixed = self.base / "MixedCase"
        mixed.mkdir()
        variant = self.base / "mixedcase"
        raw = json.dumps([_row(scope="project", projectPath=str(variant))]).encode()
        answer = self.helper.decide(raw, PLUGIN, str(mixed))
        self.assertEqual(answer, "1.2.3 (project scope)" if variant.exists() else "")

    # -- wrong types and shapes, field by field --------------------------------

    def test_every_field_is_checked_in_every_row(self) -> None:
        here = str(self.root)
        cases = [("id", bad, _row(id=bad)) for bad in BAD_IDS]
        cases += [("id", "absent", _row(id=...))]
        cases += [("scope", bad, _row(scope=bad)) for bad in BAD_SCOPES]
        cases += [("scope", "absent", _row(scope=...))]
        cases += [("version", bad, _row(version=bad)) for bad in BAD_VERSIONS]
        cases += [("enabled", bad, _row(enabled=bad)) for bad in BAD_FLAGS]
        cases += [("projectEnabled", bad, _row(projectEnabled=bad)) for bad in BAD_FLAGS]
        cases += [("installedAt", bad, _row(installedAt=bad)) for bad in BAD_TIMESTAMPS]
        cases += [("lastUpdated", bad, _row(lastUpdated=bad)) for bad in BAD_TIMESTAMPS]
        cases += [("installPath", bad, _row(installPath=bad)) for bad in BAD_PATHS if bad is not ...]
        cases += [("projectPath", bad, _row(scope="project", projectPath=bad)) for bad in BAD_PATHS]
        cases += [("projectPath", bad, _row(scope="local", projectPath=bad)) for bad in BAD_PATHS]
        # A path on a row that needs none still has to be a path.
        cases += [("projectPath on a user row", bad, _row(projectPath=bad)) for bad in BAD_PATHS if bad is not ...]
        for field, bad, row in cases:
            shown = repr(bad)[:40]
            # As the only row, beside a good row for the plugin, and on a row
            # for another plugin: the whole listing is unknown each time.
            bystander = dict(row)
            if field != "id":
                bystander["id"] = OTHER
            for where, rows in (
                ("alone", [row]),
                ("after an installed row", [_row(), row]),
                ("before an installed row", [row, _row()]),
                ("on another plugin's row", [bystander, _row(scope="local", projectPath=here)]),
            ):
                with self.subTest(field=field, value=shown, where=where):
                    self.assert_unknown(rows)

    def test_a_scope_this_hook_does_not_know(self) -> None:
        # On the plugin's own row the answer is unknown. On another plugin's
        # row the scope is not this hook's business, so long as it is one.
        self.assert_unknown([_row(scope="synced")])
        self.assert_unknown([_row(scope="future-scope")])
        self.assertEqual(self.decide([_row(id=OTHER, scope="synced"), _row()]), "1.2.3 (user scope)")

    # -- not strict JSON, or not a list ----------------------------------------

    def test_text_that_is_not_a_strict_json_list(self) -> None:
        for label, text in NOT_A_LISTING.items():
            with self.subTest(listing=label):
                self.assert_unknown(text)
        for label, raw in NOT_A_LISTING_BYTES.items():
            with self.subTest(listing=label):
                self.assert_unknown(raw)

    def test_a_large_well_formed_listing_is_still_answered(self) -> None:
        rows = [_row(id=f"plugin-{n}@marketplace", installPath="/x" * 200) for n in range(5000)]
        self.assertEqual(self.decide(rows), "")
        self.assertEqual(self.decide(rows + [_row()]), "1.2.3 (user scope)")

    # -- random damage, judged by a second implementation ---------------------

    def _mutate(self, rng: random.Random, text: str) -> str:
        fragments = (
            '"', "\\", "{", "}", "[", "]", ",", ":", " ", "\n", "\x00", "\x1b", "\ud800",
            "NaN", "Infinity", "null", "true", "1e999", "-", '"id"', '"scope"', '"version"',
            '"projectPath"', '""', '" "', '"/"', '"."', "user", "synced", "@", "//", "﻿",
            f'"id":"{PLUGIN}",', '"id":"   ",', '"scope":"user",', '"enabled":[],', '"enabled":true,',
            '"installPath":42,', '"installPath":"/p",', '"installedAt":"2026-01-01T00:00:00Z",',
            '"lastUpdated":false,', '"projectEnabled":null,', '"version":null,', "[[[[[[[[[[[[[[[[", "9" * 33,
        )
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(text) + 1)
            kind = rng.randrange(4)
            if kind == 0:
                text = text[:at] + rng.choice(fragments) + text[at:]
            elif kind == 1 and text:
                end = min(len(text), at + rng.randint(1, 12))
                text = text[:at] + text[end:]
            elif kind == 2 and text:
                end = min(len(text), at + rng.randint(1, 20))
                text = text[:at] + text[at:end] * 2 + text[end:]
            else:
                text = text[:at] + chr(rng.choice((0, 9, 10, 27, 32, 34, 44, 58, 92, 127, 0x9B))) + text[at:]
        return text

    def test_random_damage_never_yields_an_answer_from_a_bad_listing(self) -> None:
        rng = random.Random(94)
        here = str(self.root)
        seeds = [
            json.dumps([]),
            json.dumps([_row(id=OTHER)]),
            json.dumps([_row(id=OTHER, scope="synced"), _row(id="third@marketplace", version=...)]),
            json.dumps([_row(scope="project", projectPath=self.elsewhere), _row(id=OTHER)]),
            json.dumps([_row()], indent=2),
            json.dumps([_row(scope="local", projectPath=here), _row(scope="managed", version=...)]),
            json.dumps(
                [
                    _row(
                        id=OTHER,
                        installPath="/cache/other/1.0.0",
                        installedAt="2026-05-01T10:20:30.123Z",
                        lastUpdated="2026-05-01T10:20:30Z",
                        projectEnabled=True,
                    )
                ]
            ),
        ]
        answered = refused = 0
        for round_ in range(6000):
            text = self._mutate(rng, rng.choice(seeds))
            try:
                answer = self.decide(text)
            except self.helper.Malformed:
                refused += 1
                # The other direction: what this file calls well-formed must
                # not be refused, or the hook would never install anything.
                self.assertFalse(well_formed(text), f"round {round_}: refused a well-formed listing: {text!r}")
                continue
            answered += 1
            self.assertTrue(well_formed(text), f"round {round_}: answered {answer!r} for: {text!r}")
        # The test means something only if both outcomes were exercised.
        self.assertGreater(answered, 200, (answered, refused))
        self.assertGreater(refused, 2000, (answered, refused))

    def test_random_well_formed_listings_are_answered_correctly(self) -> None:
        rng = random.Random(97)
        here = str(self.root)
        names = ("alpha", "beta-2", "g.amma", "d_elta", "mattpocock-skills")
        markets = ("marketplace", "claude-plugins-official", "x")
        for round_ in range(500):
            rows, expect = [], []
            for _ in range(rng.randint(0, 6)):
                ident = f"{rng.choice(names)}@{rng.choice(markets)}"
                scope = rng.choice(("user", "managed", "project", "local") + (("synced",) if ident != PLUGIN else ()))
                row: dict[str, object] = {"id": ident, "scope": scope, "enabled": rng.random() < 0.5}
                version = rng.choice(("1.0.0", "2.3.4-rc.1+build", "abc1234", ...))
                if version is not ...:
                    row["version"] = version
                if scope in ("project", "local"):
                    row["projectPath"] = rng.choice((here, self.elsewhere, "/"))
                if rng.random() < 0.5:
                    row["installPath"] = "/cache/" + ident.replace("@", "/")
                    row["installedAt"] = "2026-0%d-1%dT0%d:00:00.000Z" % (rng.randint(1, 9), rng.randint(0, 9), rng.randint(0, 9))
                    row["lastUpdated"] = row["installedAt"]
                rows.append(row)
                applies = scope in ("user", "managed") or row.get("projectPath") == here
                if ident == PLUGIN and applies:
                    expect.append(f"{row.get('version') or 'unknown version'} ({scope} scope)")
            with self.subTest(round=round_):
                self.assertTrue(well_formed(json.dumps(rows)))
                self.assertEqual(self.decide(rows), ", ".join(expect))


class TestInstallPluginsHook(unittest.TestCase):
    def setUp(self) -> None:
        for tool in ("git", "bash", "python3"):
            self.assertIsNotNone(shutil.which(tool), f"{tool} is required")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.repo = self.base / "repo"
        self.other = self.base / "other-project"
        self.bin = self.base / "bin"
        self.calls = self.base / "calls.txt"
        self.listing = self.base / "listing.json"
        home = self.base / "home"
        for d in (self.other, self.bin, home):
            d.mkdir()
        self._checkout(self.repo)

        # The stand-in CLI. `plugin list` prints the canned listing; `plugin
        # install` succeeds and, as the real one does, makes the next listing
        # show the plugin.
        (self.bin / "claude").write_text(
            "#!/bin/sh\n"
            'echo "claude $*" >> "$STUB_CALLS"\n'
            'case "$1 $2" in\n'
            '  "plugin list")\n'
            '    if [ -n "${STUB_LIST_HANGS:-}" ]; then\n'
            '      [ -z "${STUB_PID_FILE:-}" ] || echo "$$" > "$STUB_PID_FILE"\n'
            '      sleep "$STUB_LIST_HANGS"; echo late >> "$STUB_CALLS"\n'
            "    fi\n"
            '    cat "$STUB_LISTING"; exit "${STUB_LIST_RC:-0}" ;;\n'
            '  "plugin install") cp "$STUB_INSTALLED" "$STUB_LISTING" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        (self.bin / "claude").chmod(0o755)
        installed = self.base / "installed.json"
        installed.write_text(json.dumps([_row(version="9.9.9")]), encoding="utf-8")

        self.env = {
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "HOME": str(home),
            "GIT_CONFIG_GLOBAL": os.environ["GIT_CONFIG_GLOBAL"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "STUB_CALLS": str(self.calls),
            "STUB_LISTING": str(self.listing),
            "STUB_INSTALLED": str(installed),
        }
        self._git_init(self.repo)

    def _checkout(self, repo: Path) -> None:
        """A copy of what the hook needs, laid out as in this repository."""
        (repo / ".claude" / "hooks").mkdir(parents=True)
        shutil.copy(HOOK, repo / ".claude" / "hooks" / HOOK.name)
        (repo / "scripts").mkdir()
        shutil.copy(ROOT / "scripts" / "install-hooks.sh", repo / "scripts")
        shutil.copytree(ROOT / ".githooks", repo / ".githooks")

    def _git_init(self, repo: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=repo, env=self.env, check=True, capture_output=True)

    def _hook(
        self, listing: object, cwd: Path | None = None, repo: Path | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        if isinstance(listing, bytes):
            self.listing.write_bytes(listing)
        elif isinstance(listing, str):
            self.listing.write_bytes(listing.encode("utf-8", "surrogatepass"))
        else:
            self.listing.write_text(json.dumps(listing), encoding="utf-8")
        self.calls.write_text("", encoding="utf-8")
        repo = repo or self.repo
        result = subprocess.run(
            ["bash", str(repo / ".claude" / "hooks" / HOOK.name)],
            cwd=cwd or repo,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        # Never fails the session, and never writes to the model's context.
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        return result

    def _installs(self) -> int:
        return self.calls.read_text(encoding="utf-8").splitlines().count(INSTALL)

    def _assert_unknown(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(self._installs(), 0, f"installed on an unreadable listing\n{result.stderr}")
        self.assertIn(UNKNOWN, result.stderr)
        self.assertIn("SKIPS the install", result.stderr)
        self.assertNotIn("is installed:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    # -- malformed listings, end to end ----------------------------------------

    def test_a_row_without_a_usable_id_makes_the_answer_unknown(self) -> None:
        # Such a row may be the plugin asked about. Skipping it used to leave
        # "no row found", which is the one answer that installs.
        for label, row in (
            ("no id", _row(id=...)),
            ("null id", _row(id=None)),
            ("empty id", _row(id="")),
            ("whitespace id", _row(id="    ")),
            ("numeric id", _row(id=7)),
            ("id in a list", _row(id=[PLUGIN])),
        ):
            for others in ([], [_row(id=OTHER)]):
                with self.subTest(row=label, other_rows=len(others)):
                    self._assert_unknown(self._hook([*others, row]))

    def test_a_project_row_needs_a_clean_absolute_project_path(self) -> None:
        # An empty or relative path resolves against the directory the hook
        # runs in. Run from the repository, that made a row for nowhere in
        # particular count as installed for this project.
        for scope in ("project", "local"):
            for label, path in (
                ("empty", ""),
                ("dot", "."),
                ("relative", "repo"),
                ("missing", ...),
                ("null", None),
                ("NUL", "/tmp/no\x00such"),
                ("lone surrogate", "/tmp/\ud800"),
                ("newline", "/tmp/a\nb"),
            ):
                for cwd in (self.repo, self.base):
                    with self.subTest(scope=scope, project_path=label, cwd=cwd.name):
                        result = self._hook([_row(scope=scope, projectPath=path)], cwd=cwd)
                        self._assert_unknown(result)

    def test_listings_that_are_not_strict_json_install_nothing(self) -> None:
        for label in (
            "empty",
            "truncated",
            "trailing junk",
            "NaN",
            "Infinity",
            "float out of range",
            "duplicate id, target first",
            "duplicate id, target last",
            "duplicate key in a field we ignore",
            "byte order mark",
            "object",
            "object holding the list",
            "string row",
            "row in a list in a list",
            "deep nesting",
        ):
            with self.subTest(listing=label):
                self._assert_unknown(self._hook(NOT_A_LISTING[label]))
        for label, raw in NOT_A_LISTING_BYTES.items():
            with self.subTest(listing=label):
                self._assert_unknown(self._hook(raw))

    def test_wrong_types_in_fields_the_cli_emits_install_nothing(self) -> None:
        # A listing that is not shaped like the CLI's output is not one to
        # act on, even when the odd row is for another plugin.
        for label, listing in (
            (
                "enabled as a list, installPath as a number",
                [{"id": "other@market", "scope": "user", "enabled": [], "installPath": 42}],
            ),
            (
                "every metadata field of the wrong type",
                [_row(id=OTHER, enabled=[], projectEnabled={}, installPath=42, installedAt=False, lastUpdated=[])],
            ),
            ("lone surrogate in installPath", [_row(id=OTHER, installPath="\ud800")]),
            ("null version", [_row(id=OTHER, version=None)]),
            ("deep nesting in an ignored field", NOT_A_LISTING["deep nesting in an ignored field"]),
            ("one level deeper than the bound", NOT_A_LISTING["one level deeper than the bound"]),
            ("an integer far longer than the bound", NOT_A_LISTING["an integer far longer than the bound"]),
        ):
            with self.subTest(listing=label):
                self._assert_unknown(self._hook(listing))
        # And a field this hook has never heard of does not switch it off.
        result = self._hook([_row(id=OTHER, futureField={"extra": [{}, [], False, None]})])
        self.assertEqual(self._installs(), 1, result.stderr)

    def test_a_listing_that_does_not_answer_is_stopped(self) -> None:
        # The stand-in sleeps for a minute before it would print an empty
        # listing, which is the answer that installs. The hook gives up
        # after the bound, installs nothing, and leaves nothing running.
        started = time.monotonic()
        result = self._hook([], STUB_LIST_HANGS="60", INSTALL_PLUGINS_LIST_TIMEOUT="1")
        elapsed = time.monotonic() - started
        self._assert_unknown(result)
        self.assertIn("did not answer in time and was stopped", result.stderr)
        self.assertLess(elapsed, 30, "the hook waited for the hung listing")
        calls = self.calls.read_text(encoding="utf-8")
        self.assertNotIn("late", calls, "the hung listing was left running")

    def test_stopping_the_hook_stops_the_listing(self) -> None:
        # The listing runs in a process group of its own, so a signal to the
        # hook has to be passed on, or the listing would outlive it.
        pid_file = self.base / "listing.pid"
        self.listing.write_text("[]", encoding="utf-8")
        self.calls.write_text("", encoding="utf-8")
        hook = subprocess.Popen(
            ["bash", str(self.repo / ".claude" / "hooks" / HOOK.name)],
            cwd=self.repo,
            env={**self.env, "STUB_LIST_HANGS": "60", "STUB_PID_FILE": str(pid_file)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.monotonic() + 20
        while not pid_file.exists() and hook.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(pid_file.exists(), "the listing never started")
        time.sleep(0.1)
        listing_pid = int(pid_file.read_text(encoding="utf-8"))
        os.killpg(hook.pid, signal.SIGTERM)
        out, err = hook.communicate(timeout=20)
        self.assertEqual(self._installs(), 0, err.decode(errors="replace"))
        gone = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(listing_pid, 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.05)
        self.assertTrue(gone, "the listing was left running after the hook was stopped")

    def test_other_unreadable_listings_stay_unknown(self) -> None:
        for label, listing in (
            ("a scope this hook does not know", [_row(scope="synced")]),
            ("no scope", [_row(scope=...)]),
            ("a version that is a sentence", [_row(version="1.2.3 (user scope), 9.9.9")]),
            ("another plugin's row with an empty project path", [_row(id=OTHER, projectPath=""), _row()]),
        ):
            with self.subTest(listing=label):
                self._assert_unknown(self._hook(listing))
        with self.subTest(listing="the listing command failed"):
            result = self._hook([_row()], STUB_LIST_RC="1")
            self._assert_unknown(result)
            self.assertIn("claude plugin list --json failed", result.stderr)

    def test_the_hook_is_one_file(self) -> None:
        # Copied somewhere on its own, it still decides: nothing it needs
        # lives beside it.
        alone = self.base / "alone"
        (alone / ".claude" / "hooks").mkdir(parents=True)
        shutil.copy(HOOK, alone / ".claude" / "hooks" / HOOK.name)
        self.assertEqual([p.name for p in HOOKS.iterdir() if p.is_file()], [HOOK.name])
        result = self._hook([_row()], repo=alone)
        self.assertIn(f"{PLUGIN} is installed: 1.2.3 (user scope)", result.stderr)
        result = self._hook([], repo=alone)
        self.assertEqual(self._installs(), 1, result.stderr)
        self._assert_unknown(self._hook(NOT_A_LISTING["NaN"], repo=alone))

    def test_without_python_the_answer_is_unknown(self) -> None:
        # A PATH with the tools the hook itself needs and no python3.
        bindir = self.base / "nopython"
        bindir.mkdir()
        for tool in ("bash", "git", "dirname", "cat", "chmod"):
            os.symlink(str(shutil.which(tool)), bindir / tool)
        os.symlink(self.bin / "claude", bindir / "claude")
        result = self._hook([], PATH=str(bindir))
        self._assert_unknown(result)
        self.assertIn("python3 is not on PATH", result.stderr)

    # -- what must keep working -------------------------------------------------

    def test_installed_rows_are_reported_and_not_updated(self) -> None:
        link = self.base / "repo-link"
        os.symlink(self.repo, link)
        for label, rows, said in (
            ("user", [_row()], "1.2.3 (user scope)"),
            ("managed, no version", [_row(scope="managed", version=...)], "unknown version (managed scope)"),
            ("project, here", [_row(scope="project", projectPath=str(self.repo))], "1.2.3 (project scope)"),
            ("local, via a link", [_row(scope="local", projectPath=str(link))], "1.2.3 (local scope)"),
            (
                "two scopes",
                [_row(), _row(scope="project", projectPath=str(self.repo), version="2.0.0")],
                "1.2.3 (user scope), 2.0.0 (project scope)",
            ),
            (
                "beside another plugin's row with a scope not known here",
                [_row(id=OTHER, scope="synced"), _row()],
                "1.2.3 (user scope)",
            ),
        ):
            with self.subTest(rows=label):
                result = self._hook(rows)
                self.assertEqual(self._installs(), 0)
                self.assertIn(f"{PLUGIN} is installed: {said}", result.stderr)
                self.assertIn("not updating", result.stderr)

    def test_a_sure_missing_installs_once(self) -> None:
        for label, rows in (
            ("empty listing", []),
            ("another plugin only", [_row(id=OTHER)]),
            ("an id that shares a suffix", [_row(id="x" + PLUGIN)]),
            ("a row for another project", [_row(scope="project", projectPath=str(self.other))]),
            ("another plugin's row with a scope not known here", [_row(id=OTHER, scope="synced")]),
        ):
            with self.subTest(rows=label):
                result = self._hook(rows)
                self.assertEqual(self._installs(), 1, result.stderr)
                self.assertIn(f"WARNING: {PLUGIN} is not installed; this INSTALLS", result.stderr)
                self.assertIn(f"installed {PLUGIN}: 9.9.9 (user scope)", result.stderr)

    def test_a_checkout_reached_by_a_relative_path_that_starts_with_a_dash(self) -> None:
        # The hook finds itself from the path it was started by. That path is
        # used as a path, never as an option to cd or to bash.
        odd = self.base / "-withdash"
        self._checkout(odd)
        self._git_init(odd)
        self.listing.write_text(json.dumps([_row()]), encoding="utf-8")
        self.calls.write_text("", encoding="utf-8")
        result = subprocess.run(
            ["bash", "--", "-withdash/.claude/hooks/" + HOOK.name],
            cwd=self.base,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("install-hooks.sh failed", result.stderr)
        self.assertNotIn("invalid option", result.stderr)
        self.assertIn("hooks active in this worktree", result.stderr)
        self.assertIn(f"{PLUGIN} is installed: 1.2.3 (user scope)", result.stderr)

    def test_runs_from_anywhere_including_a_checkout_named_with_a_newline(self) -> None:
        # The hook finds the checkout from its own location. Nothing is
        # printed and read back, so a directory name ending in a newline
        # works like any other.
        odd = self.base / "trailing-newline\n"
        self._checkout(odd)
        self._git_init(odd)
        (odd / "sub").mkdir()
        for repo in (self.repo, odd):
            for cwd in (repo, repo / ".claude", self.base):
                with self.subTest(repo=repo.name, cwd=cwd.name):
                    result = self._hook([_row()], cwd=cwd, repo=repo)
                    self.assertNotIn("install-hooks.sh failed", result.stderr)
                    self.assertIn("hooks active in this worktree", result.stderr)
                    self.assertIn(f"{PLUGIN} is installed: 1.2.3 (user scope)", result.stderr)
                    hooks_path = subprocess.run(
                        ["git", "config", "--local", "--get", "core.hooksPath"],
                        cwd=repo,
                        env=self.env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(hooks_path.stdout.strip(), ".githooks")


if __name__ == "__main__":
    unittest.main()
