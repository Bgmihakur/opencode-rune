import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from cart import Cart


class CartTests(unittest.TestCase):
    def test_update_and_remove(self):
        c = Cart()
        c.add_item("a", 250, 2)
        c.add_item("b", 100, 1)
        self.assertEqual(c.total_cents(), 600)
        c.update_quantity("a", 1)
        self.assertEqual(c.total_cents(), 350)
        c.remove_item("b")
        self.assertEqual(c.total_cents(), 250)
        c.update_quantity("a", 0)
        self.assertEqual(c.items(), {})
        self.assertEqual(c.total_cents(), 0)


if __name__ == "__main__":
    unittest.main()
