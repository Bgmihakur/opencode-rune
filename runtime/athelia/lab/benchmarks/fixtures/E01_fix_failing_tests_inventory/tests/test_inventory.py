import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from inventory import Inventory


class InventoryTests(unittest.TestCase):
    def test_reserve_success(self):
        inv = Inventory()
        inv.add("sku-1", 5)
        self.assertEqual(inv.reserve("sku-1", 2), 3)
        self.assertEqual(inv.stock["sku-1"], 3)

    def test_reserve_insufficient_raises_without_change(self):
        inv = Inventory()
        inv.add("sku-1", 2)
        with self.assertRaises(ValueError):
            inv.reserve("sku-1", 3)
        self.assertEqual(inv.stock["sku-1"], 2)

    def test_reserve_non_positive_raises(self):
        inv = Inventory()
        inv.add("sku-1", 2)
        for bad in [0, -1]:
            with self.assertRaises(ValueError):
                inv.reserve("sku-1", bad)
        self.assertEqual(inv.stock["sku-1"], 2)


if __name__ == "__main__":
    unittest.main()
