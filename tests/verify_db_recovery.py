#!/usr/bin/env python3
"""
verify_db_recovery.py - a dropped DB connection must not crash the collector.

Real failure (logs/updater.log, 5 times in Nov 2026): Supabase dropped the SSL
connection mid-statement, `_execute` caught the OperationalError, then called
`self._conn.rollback()` on the now-closed connection. That raised
`InterfaceError: connection already closed` out of the except block, up through
`updater.py main()`, and the collector exited (systemd restarted it).

Drives the REAL SupabaseDB methods against fake connection objects. Never
touches the real database.

Checks:
  1. _execute on a connection that dies mid-statement returns None, no raise
  2. insert_tracks_bulk on a connection that dies mid-batch returns 0, no raise
  3. the next _execute reconnects and succeeds
  4. a failure on a LIVE connection (e.g. statement timeout) still rolls back

Run:  .venv/bin/python tests/verify_db_recovery.py      (exit 0 = pass)
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

import supabase_db  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if self.conn.mode == "drop":
            self.conn.closed = 2          # what psycopg2 reports after SSL EOF
            raise psycopg2.OperationalError("SSL SYSCALL error: EOF detected")
        if self.conn.mode == "timeout":
            raise psycopg2.errors.QueryCanceled(
                "canceling statement due to statement timeout")


class FakeConn:
    def __init__(self, mode: str):
        self.mode = mode
        self.closed = 0
        self.autocommit = True
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        if self.closed:
            raise psycopg2.InterfaceError("connection already closed")

    def rollback(self):
        if self.closed:
            raise psycopg2.InterfaceError("connection already closed")
        self.rollbacks += 1

    def close(self):
        self.closed = 1


def make_db(mode: str) -> supabase_db.SupabaseDB:
    db = supabase_db.SupabaseDB()
    db._conn = FakeConn(mode)
    db._connected = True
    return db


def no_raise(fn):
    try:
        return True, fn()
    except Exception as exc:  # noqa: BLE001
        return False, exc


def test_execute_drop() -> None:
    print("1. _execute on a dropped connection")
    db = make_db("drop")
    db._connect = lambda: None    # reconnect fails too: still must not raise
    ok, out = no_raise(lambda: db._execute("UPDATE x SET y = 1"))
    check(ok, f"_execute does not raise (got {out!r})")
    check(ok and out is None, "_execute returns None")


def test_bulk_drop() -> None:
    print("2. insert_tracks_bulk on a dropped connection")
    db = make_db("drop")
    db._connect = lambda: None

    def dying_execute_values(cur, sql, batch, page_size=None):
        cur.execute(sql)

    real = psycopg2.extras.execute_values
    psycopg2.extras.execute_values = dying_execute_values
    try:
        row = {"station_id": 1, "artist": "a", "title": "t",
               "recognized_at": "2026-11-23T00:00:00Z"}
        ok, out = no_raise(lambda: db.insert_tracks_bulk([row]))
    finally:
        psycopg2.extras.execute_values = real
    check(ok, f"insert_tracks_bulk does not raise (got {out!r})")
    check(ok and out == 0, "insert_tracks_bulk returns 0")


def test_reconnect() -> None:
    print("3. the next write reconnects")
    db = make_db("drop")

    def reconnect():
        db._conn = FakeConn("ok")
        db._connected = True

    db._connect = reconnect
    no_raise(lambda: db._execute("UPDATE x SET y = 1"))
    ok, out = no_raise(lambda: db._execute("UPDATE x SET y = 1"))
    check(ok and out == 1, f"second _execute succeeds on a new connection (got {out!r})")


def test_live_failure_rolls_back() -> None:
    print("4. failure on a live connection still rolls back")
    db = make_db("timeout")
    ok, out = no_raise(lambda: db._execute("UPDATE x SET y = 1"))
    check(ok and out is None, "_execute returns None on statement timeout")
    check(db._conn.rollbacks == 1, f"rollback called once (got {db._conn.rollbacks})")
    check(not db._conn.closed, "live connection kept open")


if __name__ == "__main__":
    test_execute_drop()
    test_bulk_drop()
    test_reconnect()
    test_live_failure_rolls_back()
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    sys.exit(1 if FAILS else 0)
