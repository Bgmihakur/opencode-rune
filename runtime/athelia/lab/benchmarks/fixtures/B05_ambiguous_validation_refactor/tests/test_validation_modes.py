import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from orders.validation import validate_quantity as order_qty
from legacy.validation import validate_quantity as legacy_qty


class ValidationModeTests(unittest.TestCase):
    def test_current_behaviors_differ(self):
        self.assertTrue(order_qty({"quantity": 0}))
        with self.assertRaises(ValueError):
            order_qty({"quantity": -1})
        self.assertTrue(legacy_qty({"quantity": -1}))


if __name__ == "__main__":
    unittest.main()
