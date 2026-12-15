import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pricing


class PricingTests(unittest.TestCase):
    def test_round_half_up(self):
        self.assertEqual(str(pricing.round_money("2.345")), "2.35")
        self.assertEqual(str(pricing.round_money("1.005")), "1.01")

    def test_order_total(self):
        self.assertEqual(str(pricing.order_total([{"price": "10.00", "qty": 2}])), "21.65")


if __name__ == "__main__":
    unittest.main()
