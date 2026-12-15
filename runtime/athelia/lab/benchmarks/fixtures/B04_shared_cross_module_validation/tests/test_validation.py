import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from orders.validation import validate_order
from payments.validation import validate_payment


class ValidationTests(unittest.TestCase):
    def test_valid(self):
        self.assertTrue(validate_order({"customer": "Ada", "amount": 10}))
        self.assertTrue(validate_payment({"customer": "Ada", "amount": 10}))

    def test_missing_customer_message(self):
        with self.assertRaisesRegex(ValueError, "customer required"):
            validate_order({"amount": 5})
        with self.assertRaisesRegex(ValueError, "customer required"):
            validate_payment({"amount": 5})

    def test_non_positive_amount_message(self):
        with self.assertRaisesRegex(ValueError, "amount must be positive"):
            validate_order({"customer": "Ada", "amount": 0})
        with self.assertRaisesRegex(ValueError, "amount must be positive"):
            validate_payment({"customer": "Ada", "amount": -2})


if __name__ == "__main__":
    unittest.main()
