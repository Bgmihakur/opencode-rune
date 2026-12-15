import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import checkout
import pricing


class CheckoutTotalTests(unittest.TestCase):
    def test_default_tax_rate_from_settings(self):
        total = pricing.order_total([{"price": "100.00", "qty": 1}])
        self.assertEqual(str(total), "118.00")

    def test_explicit_tax_rate_override(self):
        total = pricing.order_total([{"price": "100.00", "qty": 1}], tax_rate="0.05")
        self.assertEqual(str(total), "105.00")

    def test_half_up_rounding(self):
        total = pricing.order_total([{"price": "99.99", "qty": 1}])
        self.assertEqual(str(total), "117.99")

    def test_multi_item_quantity(self):
        items = [{"price": "50.00", "qty": 2}, {"price": "25.00"}]
        self.assertEqual(str(pricing.order_total(items)), "147.50")

    def test_checkout_summary_uses_default_tax(self):
        self.assertTrue(checkout.checkout_summary([{"price": "10.00"}]) == "11.80 INR")


if __name__ == "__main__":
    unittest.main()
