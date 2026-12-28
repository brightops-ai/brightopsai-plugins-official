"""The CSV that the skill writes and the dashboard reads is described in four places: they must agree."""

from __future__ import annotations

import csv
import io
import json
import re
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
SKILL = PLUGIN / "skills/marketplace-scout"
SAMPLE = SKILL / "examples/sample-output.csv"
READER = SKILL / "assets/dashboard/src/utils/csv.ts"


def schema_columns() -> list[str]:
    text = (SKILL / "references/csv-schema.md").read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if line.startswith("id,"))
    return line.split(",")


class TestCsvSchema(unittest.TestCase):
    maxDiff = None

    def test_the_sample_follows_the_schema(self) -> None:
        header, *rows = csv.reader(io.StringIO(SAMPLE.read_text(encoding="utf-8")), strict=True)
        self.assertEqual(header, schema_columns())
        self.assertGreater(len(rows), 0)
        for number, row in enumerate(rows, 1):
            with self.subTest(row=number):
                self.assertEqual(len(row), len(header), "fields in the row and in the header")
                listing = dict(zip(header, row, strict=True))
                self.assertIsInstance(json.loads(listing["grade_breakdown"]), dict)
                self.assertRegex(listing["listing_url"], r"^https://")
                self.assertRegex(listing["date_scraped"], r"^\d{4}-\d\d-\d\d$")

    def test_the_dashboard_reads_every_column_and_no_other(self) -> None:
        read = set(re.findall(r"\brow\.(\w+)", READER.read_text(encoding="utf-8")))
        self.assertEqual(sorted(read), sorted(schema_columns()))

    def test_every_stated_column_count_is_right(self) -> None:
        stated = {
            f"{path.relative_to(PLUGIN)}: {found[0]}": int(found[1])
            for path in PLUGIN.rglob("*.md")
            if path.name != "CHANGELOG.md" and "node_modules" not in path.parts
            for line in path.read_text(encoding="utf-8").splitlines()
            if re.search(r"csv|header", line, re.I)  # not the columns of some other table
            for found in re.finditer(r"\b(\d+)[- ]columns?\b", line)
        }
        self.assertGreater(len(stated), 2)
        self.assertEqual({k: v for k, v in stated.items() if v != len(schema_columns())}, {})


if __name__ == "__main__":
    unittest.main()
