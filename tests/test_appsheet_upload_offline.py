"""Exercise the real upload functions against an in-memory Sheets API.

Run from the repository root: python tests/test_appsheet_upload_offline.py
"""
import ast
import contextlib
import io
import logging
import os
from datetime import datetime
from itertools import count
from pathlib import Path
import re
import runpy
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
WRITER = ROOT / "src/uploaders/google_sheet.py"
ENTRY = ROOT / "src/upload_appsheet.py"
TAB = "ngo_ranking_appsheet"


class FakeSheets:
    def __init__(self):
        self.rows = {1: ["header"], 2: ["metadata"]}
        self.grid_rows = 3
        self.ranges = []

    def spreadsheets(self):
        return self

    def get(self, *, spreadsheetId):
        assert spreadsheetId == "fake"
        return SimpleNamespace(execute=lambda: {"sheets": [{"properties": {
            "title": TAB, "sheetId": 17, "gridProperties": {"rowCount": self.grid_rows}
        }}]})

    def batchUpdate(self, *, spreadsheetId, body):
        def execute():
            assert spreadsheetId == "fake"
            append = body["requests"][0]["appendDimension"]
            assert (append["sheetId"], append["dimension"]) == (17, "ROWS")
            self.grid_rows += append["length"]
        return SimpleNamespace(execute=execute)

    def values(self):
        return self

    def update(self, *, spreadsheetId, range, valueInputOption, body):
        def execute():
            assert spreadsheetId == "fake"
            assert valueInputOption == "USER_ENTERED"
            start = int(re.fullmatch(r"ngo_ranking_appsheet!\$A(\d+)", range)[1])
            rows = body["values"]
            assert start >= 3 and start + len(rows) - 1 <= self.grid_rows
            self.ranges.append((start, len(rows)))
            for i, row in enumerate(rows, start):
                self.rows[i] = row
            return {"updatedRows": len(rows)}
        return SimpleNamespace(execute=execute)


def load_functions(fake, prepared):
    # Load the production definitions, not a reimplementation. Import-time
    # credentials and third-party libraries are deliberately excluded.
    names = {"write_to_sheet", "_get_batch", "upload_appsheet"}
    tree = ast.parse(WRITER.read_text(encoding="utf-8"))
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = {
        "count": count, "pprint": lambda _: None, "build": lambda *a, **kw: fake,
        "pd": SimpleNamespace(DataFrame=object), "List": list,
        "datetime": SimpleNamespace(now=lambda: datetime(2027, 1, 1)),
        "authenticate": lambda: object(), "environ": {"APPSHEET_SPREADSHEET_ID": "fake"},
        "_get_publish_sheet_values": lambda *a, **kw: prepared,
        "logger": logging.getLogger(__name__),
    }
    exec(compile(tree, str(WRITER), "exec"), ns)
    return ns


class AppSheetUploadTests(unittest.TestCase):
    def run_entry(self, directory, uploader, read_csv):
        # Stage local synthetic filenames and run the actual CLI entry point.
        pkg = ModuleType("uploaders")
        pkg.__path__ = []
        sheet = ModuleType("uploaders.google_sheet")
        sheet.upload_appsheet = uploader
        pandas = ModuleType("pandas")
        pandas.read_csv = read_csv
        with patch.dict(sys.modules, {
            "uploaders": pkg, "uploaders.google_sheet": sheet, "pandas": pandas
        }), patch.dict(os.environ, {"RANKED_NGO_FNAME": "RankedNGOResult"}), \
                patch("glob.glob", lambda pattern: sorted(str(p) for p in
                                                           Path(directory).glob(Path(pattern).name))):
            runpy.run_path(str(ENTRY), run_name="__main__")

    def test_writer_preserves_all_ids_in_order(self):
        for n in (0, 1, 4, 5, 6, 9, 10, 1001, 1002, 1003, 1004):
            with self.subTest(rows=n):
                fake = FakeSheets()
                ns = load_functions(fake, {})
                expected = [[i, "synthetic"] for i in range(n)]
                ns["write_to_sheet"](None, "fake", TAB, expected)
                self.assertEqual(fake.rows, {1: ["header"], 2: ["metadata"],
                                             **dict(enumerate(expected, 3))})
                self.assertEqual(sum(size for _, size in fake.ranges), n)
                self.assertLessEqual(len(fake.ranges), 5)

    def test_shorter_replacement_does_not_clear_unowned_tail(self):
        fake = FakeSheets()
        fake.grid_rows = 10
        fake.rows[9] = ["existing"]
        load_functions(fake, {})["write_to_sheet"](None, "fake", TAB, [[101]])
        self.assertEqual(fake.rows[3], [101])
        self.assertEqual(fake.rows[9], ["existing"])

    def test_annual_entry_writes_expected_year_and_all_ids(self):
        fake = FakeSheets()
        data = [[i] for i in range(1003)]
        ns = load_functions(fake, {2024: [[9999]], 2025: data})
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()):
            Path(d, "RankedNGOResult_2025.csv").touch()
            self.run_entry(d, ns["upload_appsheet"], lambda path: str(path))
        self.assertEqual([fake.rows[i] for i in range(3, 1006)], data)
        self.assertEqual(len(fake.rows), 1005)

    def test_annual_entry_fails_when_ranked_csv_missing(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(FileNotFoundError):
            self.run_entry(d, lambda *args: self.fail("unexpected upload"),
                           lambda *args: self.fail("unexpected read"))

    def test_annual_entry_fails_before_writing_missing_or_empty_year(self):
        for prepared in ({2024: [[7]]}, {2025: []}):
            with self.subTest(prepared=prepared), tempfile.TemporaryDirectory() as d:
                fake = FakeSheets()
                ns = load_functions(fake, prepared)
                ns["authenticate"] = lambda: self.fail("unexpected authentication")
                Path(d, "RankedNGOResult_2024.csv").touch()
                with self.assertRaisesRegex(ValueError, "2025"):
                    self.run_entry(d, ns["upload_appsheet"], lambda path: str(path))
                self.assertEqual(fake.ranges, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
