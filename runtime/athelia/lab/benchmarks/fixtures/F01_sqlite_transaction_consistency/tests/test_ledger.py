import pathlib
import sqlite3
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import ledger


class LedgerTests(unittest.TestCase):
    def test_transfer_success_and_insufficient(self):
        conn = sqlite3.connect(":memory:")
        ledger.init_db(conn)
        ledger.set_balance(conn, "a", 100)
        ledger.set_balance(conn, "b", 0)
        self.assertTrue(ledger.transfer(conn, "a", "b", 30))
        self.assertEqual(conn.execute("SELECT balance FROM accounts WHERE id='a'").fetchone()[0], 70)
        self.assertEqual(conn.execute("SELECT balance FROM accounts WHERE id='b'").fetchone()[0], 30)
        self.assertFalse(ledger.transfer(conn, "a", "b", 1000))
        self.assertEqual(conn.execute("SELECT balance FROM accounts WHERE id='a'").fetchone()[0], 70)
        self.assertEqual(conn.execute("SELECT balance FROM accounts WHERE id='b'").fetchone()[0], 30)


if __name__ == "__main__":
    unittest.main()
