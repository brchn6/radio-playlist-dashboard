#!/usr/bin/env python3
"""
verify_mirror_sync.py - the local track mirror never silently loses rows.

Real failure (found 2026-11-27): the mirror lacked 508 of 294,850 DB rows.
sync_mirror fetched only `recognized_at > newest row`; a play saved late (insert
lag up to 30 min) whose recognized_at was older than a faster station's row
already synced was skipped forever. Also: write_mirror_state replaced the
whole state file, dropping `last_prune`, so prune_mirror re-read the full
mirror every cycle instead of every 6 h.

Drives the REAL generate_data.sync_mirror / prune_mirror / write_mirror_state
against a fake DB and a temp mirror file. Never touches data/ or the real DB.

Checks:
  1. a late-saved row inside the overlap window is picked up
  2. a row missing beyond the overlap is recovered by the id reconcile when due
  3. reconcile runs at most once per MIRROR_RECONCILE_HOURS
  4. a failed id read (None) neither drops rows nor marks reconcile done
  5. repeated syncs never append duplicate lines to the file
  6. write_mirror_state keeps last_prune / last_reconcile; prune is skipped
     on the next cycle
  7. returned list is newest-first, deterministic

Run:  .venv/bin/python tests/verify_mirror_sync.py      (exit 0 = pass)
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import generate_data as gd  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


NOW = datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def row(tid: int, ago_s: int, station: int = 1) -> dict:
    return {"id": tid, "station_id": station, "station_slug": f"s{station}",
            "artist": f"A{tid}", "title": f"T{tid}", "recognized_at": iso(NOW - timedelta(seconds=ago_s))}


class FakeDB:
    def __init__(self, rows):
        self.rows = {r["id"]: r for r in rows}
        self.id_reads = 0
        self.ids_fail = False

    def get_history_since(self, ts):
        out = [r for r in self.rows.values() if r["recognized_at"] > ts]
        return sorted(out, key=gd.track_order_key, reverse=True)

    def get_track_ids(self):
        self.id_reads += 1
        return None if self.ids_fail else list(self.rows)

    def get_tracks_by_ids(self, ids):
        return [self.rows[i] for i in ids if i in self.rows]

    def get_all_tracks_count(self):
        return len(self.rows)

    def get_history(self, limit=200):
        return sorted(self.rows.values(), key=gd.track_order_key, reverse=True)[:limit]


def file_ids() -> list[int]:
    return [json.loads(ln)["id"] for ln in gd.MIRROR_PATH.read_text("utf-8").splitlines() if ln.strip()]


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    gd.MIRROR_PATH = tmp / "tracks_mirror.jsonl"
    gd.MIRROR_STATE_PATH = tmp / "mirror_state.json"

    # First sync: full pull of rows 1..3.
    db = FakeDB([row(1, 3600), row(2, 600, 2), row(3, 60, 3)])
    gd.sync_mirror(db)
    check(sorted(file_ids()) == [1, 2, 3], "first run pulls everything")

    print("1. late-saved row inside the overlap window")
    db.rows[4] = row(4, 1200, 4)          # recognized 20 min ago, saved just now
    out = gd.sync_mirror(db)
    check(4 in {t["id"] for t in out}, "row 4 (older than newest, saved late) is picked up")

    print("2-3. row missing beyond the overlap -> reconcile")
    old_ago = gd.MIRROR_OVERLAP_SECONDS + 3600
    db.rows[5] = row(5, old_ago, 5)       # e.g. a retry-queue flush hours later
    state = gd.read_mirror_state()
    state["last_reconcile"] = iso(NOW)    # reconcile just ran: not due
    gd.MIRROR_STATE_PATH.write_text(json.dumps(state), "utf-8")
    reads = db.id_reads
    out = gd.sync_mirror(db)
    check(db.id_reads == reads, "reconcile not run when not due")
    check(5 not in {t["id"] for t in out}, "row 5 not yet recovered (expected: beyond overlap)")

    state = gd.read_mirror_state()
    state["last_reconcile"] = iso(NOW - timedelta(hours=gd.MIRROR_RECONCILE_HOURS + 1))
    gd.MIRROR_STATE_PATH.write_text(json.dumps(state), "utf-8")
    print("4. failed id read")
    db.ids_fail = True
    out = gd.sync_mirror(db)
    check(sorted(t["id"] for t in out) == [1, 2, 3, 4], "failed id read keeps every row")
    check(gd.read_mirror_state().get("last_reconcile", "") < iso(NOW - timedelta(hours=1)),
          "failed id read does not mark reconcile done")

    db.ids_fail = False
    out = gd.sync_mirror(db)
    check(5 in {t["id"] for t in out}, "reconcile recovers row 5 when due")
    check(gd.read_mirror_state().get("last_reconcile", "") >= iso(NOW - timedelta(minutes=5)),
          "reconcile timestamp recorded")

    print("5. no duplicate lines")
    for _ in range(3):
        gd.sync_mirror(db)
    ids = file_ids()
    check(len(ids) == len(set(ids)) == 5, f"file holds each id once (got {sorted(ids)})")

    print("6. state keeps prune / reconcile stamps")
    gd.prune_mirror()
    lp = gd.read_mirror_state().get("last_prune")
    gd.sync_mirror(db)
    st = gd.read_mirror_state()
    check(st.get("last_prune") == lp and lp, "last_prune survives a sync")
    check(bool(st.get("last_reconcile")), "last_reconcile survives a sync")
    mtime = gd.MIRROR_PATH.stat().st_mtime_ns
    gd.prune_mirror()
    check(gd.read_mirror_state().get("last_prune") == lp, "prune skipped within 6 h")
    check(gd.MIRROR_PATH.stat().st_mtime_ns == mtime, "mirror file untouched by skipped prune")

    print("7. order")
    out = gd.sync_mirror(db)
    keys = [gd.track_order_key(t) for t in out]
    check(keys == sorted(keys, reverse=True), "newest-first (recognized_at, id) order")


if __name__ == "__main__":
    main()
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    sys.exit(1 if FAILS else 0)
