#!/usr/bin/env python3
"""
verify_mirror_stats.py - headline numbers computed from the mirror match the
SQL they replaced (2026-11-28: the full-table SQL every cycle stalled the DB).

Drives the REAL generate_data functions on a hand-built fixture whose expected
values are worked out by hand below. Never touches the DB or data/.

Checks:
  1. stats_from_tracks == get_stats(): case-folded distinct artists/songs,
     NULL artist/title skipped like SQL, first/last timestamps
  2. count_by_date_from_tracks == get_track_count_by_date(): UTC date, 45-day window
  3. current_from_tracks == get_all_current_tracks(): MAX(id) per station
     (not the newest timestamp), ordered by station id
  4. cross_station_from_tracks == get_cross_station_tracks(): grouped on exact
     (artist, title, text), >= 2 stations, ranked by stations then plays,
     ties broken deterministically, slugs/names sorted, limit honoured

Run:  .venv/bin/python tests/verify_mirror_stats.py      (exit 0 = pass)
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import generate_data as gd  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
STATIONS = [{"id": 1, "slug": "b-st", "name": "Bravo"},
            {"id": 2, "slug": "a-st", "name": "Alpha"},
            {"id": 3, "slug": "c-st", "name": "Charlie"}]


def t(tid, sid, artist, title, ts, text=None):
    return {"id": tid, "station_id": sid, "artist": artist, "title": title,
            "text": text if text is not None else f"{artist} - {title}", "recognized_at": ts}


TRACKS = [
    t(1, 1, "Queen", "Bohemian", "2026-11-27T23:30:00Z"),
    t(2, 2, "QUEEN", "bohemian", "2026-11-28T01:00:00Z"),   # same song case-folded
    t(3, 3, "Queen", "Bohemian", "2026-11-28T02:00:00Z"),
    t(4, 2, "Queen", "Bohemian", "2026-11-28T03:00:00Z"),
    t(5, 1, "Abba", "SOS", "2026-11-28T04:00:00Z"),
    t(6, 2, "Abba", "SOS", "2026-11-28T05:00:00Z"),
    t(7, 1, "Zed", "Zulu", "2026-11-28T06:00:00Z"),
    t(8, 3, "Zed", "Zulu", "2026-11-28T07:00:00Z"),
    t(9, 1, None, "Untitled", "2026-11-28T08:00:00Z"),       # NULL artist
    t(10, 3, "Solo", "Only", "2026-10-01T10:00:00Z"),        # outside 45 days? no: 58 days
    # id 11 is the newest id on station 1 but an OLDER timestamp (late save)
    t(11, 1, "Late", "Saver", "2026-11-28T07:59:00Z"),
]


def test_stats() -> None:
    print("1. stats")
    s = gd.stats_from_tracks(TRACKS)
    check(s["total_tracks"] == 11, f"total 11 (got {s['total_tracks']})")
    # artists (lower, non-NULL): queen, abba, zed, solo, late = 5
    check(s["unique_artists"] == 5, f"5 distinct artists (got {s['unique_artists']})")
    # songs: queen|bohemian, abba|sos, zed|zulu, solo|only, late|saver = 5 (NULL artist skipped)
    check(s["unique_tracks"] == 5, f"5 distinct songs (got {s['unique_tracks']})")
    check(s["first_track_at"] == "2026-10-01T10:00:00Z", "first_track_at")
    check(s["last_track_at"] == "2026-11-28T08:00:00Z", "last_track_at")


def test_dates() -> None:
    print("2. tracks by date")
    rows = gd.count_by_date_from_tracks(TRACKS, NOW)
    check(rows == [{"date": "2026-11-27", "count": 1}, {"date": "2026-11-28", "count": 9}],
          f"UTC dates, Oct 1 outside 45 days (got {rows})")


def test_current() -> None:
    print("3. current per station")
    cur = gd.current_from_tracks(TRACKS)
    check([c["id"] for c in cur] == [11, 6, 10],
          f"max id per station, ordered by station id (got {[c['id'] for c in cur]})")


def test_cross() -> None:
    print("4. cross-station")
    rows = gd.cross_station_from_tracks(TRACKS, STATIONS, limit=30)
    keys = [(r["artist"], r["title"]) for r in rows]
    # Exact-text groups: ("Queen","Bohemian") on 1,3,2 (ids 1,3,4) -> 3 stations, 3 plays;
    # ("QUEEN","bohemian") only station 2 -> excluded; Abba 2 st/2 plays; Zed 2 st/2 plays.
    check(keys == [("Queen", "Bohemian"), ("Abba", "SOS"), ("Zed", "Zulu")],
          f"rank: stations desc, plays desc, ties by artist (got {keys})")
    q = rows[0]
    check(q["station_count"] == 3 and q["total_plays"] == 3, "Queen 3 stations / 3 plays")
    check(q["station_slugs"] == "a-st, b-st, c-st", f"slugs sorted, ', ' joined (got {q['station_slugs']})")
    check(q["station_names"] == "Alpha, Bravo, Charlie", "names sorted")
    check(q["first_seen"] == "2026-11-27T23:30:00Z" and q["last_seen"] == "2026-11-28T03:00:00Z",
          "first/last seen")
    check(len(gd.cross_station_from_tracks(TRACKS, STATIONS, limit=2)) == 2, "limit honoured")
    again = gd.cross_station_from_tracks(list(reversed(TRACKS)), STATIONS, limit=30)
    check([(r["artist"], r["title"]) for r in again] == keys, "order independent of input order")


if __name__ == "__main__":
    test_stats()
    test_dates()
    test_current()
    test_cross()
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    sys.exit(1 if FAILS else 0)
