import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from validators import validate_username


class ValidatorTests(unittest.TestCase):
    def test_blank_rejected(self):
        for bad in ["", "   ", "\t\n"]:
            with self.assertRaises(ValueError):
                validate_username(bad)

    def test_normalization(self):
        self.assertEqual(validate_username("  Alice "), "alice")


if __name__ == "__main__":
    unittest.main()
