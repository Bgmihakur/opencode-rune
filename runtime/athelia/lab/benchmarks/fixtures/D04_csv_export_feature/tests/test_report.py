import csv
import io
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from report import export_csv, summarize


class ReportTests(unittest.TestCase):
    def test_quoted_export(self):
        out = export_csv([{"name": "Ada, Lovelace", "note": 'says "hi"'}], ["name", "note"])
        rows = list(csv.reader(io.StringIO(out)))
        self.assertEqual(rows, [["name", "note"], ["Ada, Lovelace", 'says "hi"']])

    def test_summary(self):
        self.assertEqual(summarize([{"amount": "2.5"}, {"amount": "1.5"}]), {"count": 2, "total": 4.0})


if __name__ == "__main__":
    unittest.main()
