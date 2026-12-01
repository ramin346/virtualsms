import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "data")).resolve()
DB = DATA / "shop.db"
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS admins (uid INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS ledger (
  ref TEXT PRIMARY KEY, uid INTEGER NOT NULL, amount INTEGER NOT NULL,
  created INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS ledger_user ON ledger(uid, created);
CREATE TABLE IF NOT EXISTS invoices (
  id TEXT PRIMARY KEY, uid INTEGER NOT NULL, amount INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY, uid INTEGER NOT NULL, service INTEGER NOT NULL,
  country INTEGER NOT NULL, label TEXT NOT NULL, provider_price TEXT NOT NULL,
  amount INTEGER NOT NULL, state TEXT NOT NULL, provider_id TEXT,
  phone TEXT, sms TEXT, notified INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS orders_user ON orders(uid, created);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY, uid INTEGER, event TEXT, created INTEGER DEFAULT (unixepoch())
);
CREATE TABLE IF NOT EXISTS web_orders (
  id TEXT PRIMARY KEY, service INTEGER NOT NULL, country INTEGER NOT NULL,
  label TEXT NOT NULL, provider_price TEXT NOT NULL, amount TEXT NOT NULL,
  method TEXT NOT NULL, state TEXT NOT NULL, reference TEXT UNIQUE,
  provider_id TEXT, phone TEXT, sms TEXT, paid INTEGER, payment_target TEXT, created INTEGER DEFAULT (unixepoch())
);
PRAGMA user_version=1;
"""


@contextmanager
def connection(path=DB):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def init():
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connection() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)


def one(sql, args=()):
    with connection() as db:
        return db.execute(sql, args).fetchone()


def rows(sql, args=()):
    with connection() as db:
        return db.execute(sql, args).fetchall()


def write(sql, args=()):
    with connection() as db:
        return db.execute(sql, args).rowcount


def setting(key, default=""):
    row = one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def audit(db, uid, event):
    db.execute("INSERT INTO audit(uid,event) VALUES(?,?)", (uid, event))


def balance(db, uid):
    return db.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE uid=?", (uid,)).fetchone()[0]


def reserve(order, uid, service, country, label, price, amount):
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM orders WHERE id=?", (order,)).fetchone():
            return False
        if setting("paused") == "1" or balance(db, uid) < amount:
            return False
        count = db.execute(
            "SELECT count(*) FROM orders WHERE uid=? AND created>=? AND state!='failed'",
            (uid, int(time.time()) - 86400),
        ).fetchone()[0]
        if count >= int(setting("limit", "10")):
            return False
        db.execute(
            "INSERT INTO orders(id,uid,service,country,label,provider_price,amount,state) "
            "VALUES(?,?,?,?,?,?,?,'reserved')",
            (order, uid, service, country, label, str(price), amount),
        )
        db.execute("INSERT INTO ledger(ref,uid,amount) VALUES(?,?,?)", ("buy:" + order, uid, -amount))
        return True


def refund(order, state, allowed):
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM orders WHERE id=?", (order,)).fetchone()
        if not row or row["state"] not in allowed:
            return False
        db.execute("INSERT OR IGNORE INTO ledger(ref,uid,amount) VALUES(?,?,?)",
                   ("refund:" + order, row["uid"], row["amount"]))
        db.execute("UPDATE orders SET state=?,notified=0 WHERE id=?", (state, order))
        return True


def backup(path):
    with connection() as source, connection(path) as target:
        source.backup(target)


def restore(path):
    with connection(path) as source:
        if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Database integrity check failed")
        if source.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError("Unsupported database version")
        expected = {"admins", "settings", "orders", "ledger", "invoices", "audit", "web_orders"}
        actual = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not expected <= actual:
            raise ValueError("Missing tables")
        with connection() as target:
            source.backup(target)
