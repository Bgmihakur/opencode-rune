import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from api.handlers import handle_get_order
from api.models import Order
from api.serializers import serialize_order


class ApiTests(unittest.TestCase):
    def test_default_currency(self):
        data = handle_get_order("ord-1")
        self.assertEqual(data["currency"], "USD")
        self.assertEqual(data["id"], "ord-1")
        self.assertEqual(data["total"], "42.50")

    def test_explicit_currency(self):
        self.assertEqual(serialize_order(Order("x", "1.00", "EUR"))["currency"], "EUR")


if __name__ == "__main__":
    unittest.main()
