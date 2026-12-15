import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from catalog import list_products


class CatalogTests(unittest.TestCase):
    def test_second_page(self):
        products = [{"id": i} for i in range(5)]
        res = list_products(products, page=2, page_size=2)
        self.assertEqual([p["id"] for p in res["items"]], [2, 3])
        self.assertEqual(res["total"], 5)
        self.assertEqual(res["total_pages"], 3)
        self.assertTrue(res["has_next"])

    def test_invalid_page(self):
        with self.assertRaises(ValueError):
            list_products([], page=0, page_size=2)
        with self.assertRaises(ValueError):
            list_products([], page=1, page_size=101)


if __name__ == "__main__":
    unittest.main()
