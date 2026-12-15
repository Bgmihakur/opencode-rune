import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from importer import import_rows


class ImporterTests(unittest.TestCase):
    def test_mixed_rows(self):
        res = import_rows([
            {"sku": " A1 ", "qty": 2},
            {"sku": "B2", "qty": 0},
            {"sku": "", "qty": 3},
            {"sku": "C3", "qty": "x"},
            "not-a-row",
        ])
        self.assertEqual([r["sku"] for r in res["imported"]], ["A1"])
        self.assertEqual(len(res["errors"]), 4)
        self.assertFalse(res["ok"])
        self.assertEqual([e["row"] for e in res["errors"]], [2, 3, 4, 5])

    def test_all_valid(self):
        res = import_rows([{"sku": "X", "qty": 1}])
        self.assertEqual(res, {"imported": [{"sku": "X", "qty": 1}], "errors": [], "ok": True})


if __name__ == "__main__":
    unittest.main()
