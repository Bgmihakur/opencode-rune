import sqlite3


def init_db(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, balance INTEGER NOT NULL)")
    conn.commit()


def set_balance(conn, account_id, cents):
    conn.execute(
        "INSERT INTO accounts(id, balance) VALUES(?, ?) ON CONFLICT(id) DO UPDATE SET balance=excluded.balance",
        (account_id, cents),
    )
    conn.commit()


def transfer(conn, from_id, to_id, amount_cents):
    # BUG: commits after each statement, never checks sufficient funds or target existence.
    row = conn.execute("SELECT balance FROM accounts WHERE id=?", (from_id,)).fetchone()
    if row is None:
        return False
    conn.execute("UPDATE accounts SET balance=? WHERE id=?", (row[0] - amount_cents, from_id))
    conn.commit()
    conn.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (amount_cents, to_id))
    conn.commit()
    return True
