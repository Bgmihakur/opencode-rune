import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from config import load_config
from fetcher import fetch_plan


class FetcherConfigTests(unittest.TestCase):
    def test_env_retry_limit(self):
        cfg = load_config({"APP_MAX_RETRIES": "4"})
        self.assertEqual(cfg["max_retries"], 4)

    def test_fetch_plan_uses_config(self):
        plan = fetch_plan("orders", {"APP_MAX_RETRIES": "0"})
        self.assertEqual(plan["max_retries"], 0)
        self.assertEqual(plan["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
