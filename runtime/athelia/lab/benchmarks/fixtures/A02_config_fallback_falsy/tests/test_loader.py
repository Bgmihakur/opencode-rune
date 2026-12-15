import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from loader import resolve_config


class LoaderTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(resolve_config({})["timeout"], 30)

    def test_explicit_zero_timeout(self):
        self.assertEqual(resolve_config({"timeout": 0})["timeout"], 0)


if __name__ == "__main__":
    unittest.main()
