import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import journal


class JournalTests(unittest.TestCase):
    def test_append_and_recover(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "log.jsonl"
            journal.append_record(str(p), {"id": 1, "amount": 10})
            p.write_text(p.read_text() + '{"id": 2, "amo', encoding="utf-8")
            self.assertEqual(journal.recover(str(p)), [{"id": 1, "amount": 10}])
            journal.append_record(str(p), {"id": 3, "amount": 30})
            self.assertEqual(journal.recover(str(p)), [{"id": 1, "amount": 10}, {"id": 3, "amount": 30}])


if __name__ == "__main__":
    unittest.main()
