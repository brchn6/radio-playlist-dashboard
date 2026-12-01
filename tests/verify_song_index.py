#!/usr/bin/env python3
"""
verify_song_index.py - songs.json answers "how many times was this song
played today?" exactly.

Why it exists (2026-11-30): at a family dinner the question "was this played
ten times today?" could not be answered from the dashboard. History search only
filters what the browser already downloaded (the last 300 plays plus any day
shards loaded by hand), so it undercounts silently. songs.json is a compact
per-song index built from every music play: the page reads its counts instead
of rebuilding them from partial history.

Drives the REAL generate_data.build_song_index() on a hand-built fixture.
Never touches the DB or data/.

Checks:
  1. "today" is the Israel calendar day: a play at 22:30 UTC counts on the
     next Israel day, not the UTC one
  2. per-day, per-station counts match the fixture exactly
  3. plays older than the window count toward the all-time total only
  4. songs with no play inside the window are left out (bounded file)
  5. artist/title case variants are one song (song_key, same as top.json), shown with the
     newest spelling; last play and its station are the newest play
  6. songs are ordered by plays in the window, most first
  7. unknown station slugs do not crash and are not counted per station
  8. per station: all-time plays and the last play on that station
     (Bar, 2026-12-01: "the same station is the most important thing")
  9. today's play times per station (Israel day), oldest first, so the page
     can list "08:12, 11:40" on the station it was opened from

Run:  .venv/bin/python tests/verify_song_index.py      (exit 0 = pass)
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


def play(ts: str, artist: str, title: str, slug: str) -> dict:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return {"recognized_at": ts, "artist": artist, "title": title, "station_slug": slug,
            "_dt": dt, "_il": dt.astimezone(gd.IL_TZ)}


# now = 2026-11-30 10:00 UTC = 12:00 Israel. Israel "today" = 2026-11-30.
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
SLUGS = ["galgalatz", "kan-88", "galil"]
TRACKS = [
    # Song A: 3 today (2 galgalatz, 1 kan-88), one of them at 22:30 UTC on
    # 11-29 which is 00:30 on 11-30 in Israel.
    play("2026-11-29T22:30:00Z", "Marina Maximilian", "Amok Batal", "galgalatz"),
    play("2026-11-30T08:00:00Z", "Marina Maximilian", "Amok Batal", "galgalatz"),
    play("2026-11-30T09:00:00Z", "marina maximilian", "amok batal", "kan-88"),
    # Song A yesterday (Israel 11-29) and 40 days ago (outside the window).
    play("2026-11-29T12:00:00Z", "Marina Maximilian", "Amok Batal", "galil"),
    play("2026-10-21T12:00:00Z", "Marina Maximilian", "Amok Batal", "galil"),
    # Song B: one play 5 days ago, newest spelling differs.
    play("2026-11-24T12:00:00Z", "Danny Sanderson", "Gan Eden", "kan-88"),
    play("2026-11-25T12:00:00Z", "Danny Sanderson", "GAN EDEN", "kan-88"),
    # Song C: only 40 days ago -> not in the index.
    play("2026-10-21T13:00:00Z", "Old", "Gone", "galgalatz"),
    # Song D: an unknown station slug.
    play("2026-11-30T07:00:00Z", "X", "Y", "removed-station"),
]


def counts(song: list, days: list[str]) -> dict[tuple[str, str], int]:
    """{(day, slug): n} decoded from the flat [day_i, station_i, n, ...] list."""
    p = song[5]
    return {(days[p[i]], SLUGS[p[i + 1]]): p[i + 2] for i in range(0, len(p), 3)}


def main() -> int:
    if not hasattr(gd, "build_song_index"):
        check(False, "generate_data.build_song_index exists")
        print("\n1 FAILED")
        return 1
    idx = gd.build_song_index(TRACKS, NOW, SLUGS, days=30)
    days = idx["days"]
    print("1. Israel calendar day")
    check(len(days) == 30 and days[-1] == "2026-11-30" and days[0] == "2026-11-01",
          f"30 Israel days ending today (got {days[0]}..{days[-1]}, {len(days)})")
    check(idx["stations"] == SLUGS, "station order published")
    by_title = {s[1].strip().lower(): s for s in idx["songs"]}
    a = by_title.get("amok batal")
    check(a is not None, "song A present")
    ca = counts(a, days) if a else {}
    today_a = sum(n for (d, _), n in ca.items() if d == "2026-11-30")
    check(today_a == 3, f"song A: 3 plays today incl. 22:30 UTC on 11-29 (got {today_a})")

    print("2. per-day, per-station")
    check(ca == {("2026-11-30", "galgalatz"): 2, ("2026-11-30", "kan-88"): 1,
                 ("2026-11-29", "galil"): 1}, f"song A cells exact (got {ca})")

    print("3. all-time total")
    check(a and a[2] == 5, f"song A all-time 5 incl. the 40-day-old play (got {a and a[2]})")

    print("4. bounded to the window")
    check("gone" not in by_title, "a song with no play in 30 days is left out")

    print("5. one song per song_key, newest spelling and last play")
    b = by_title.get("gan eden")
    check(b is not None and b[2] == 2, f"song B spelling variants merged (got {b})")
    check(b and b[1] == "GAN EDEN", "newest spelling shown")
    check(a and a[3] == int(datetime(2026, 11, 30, 9, tzinfo=timezone.utc).timestamp()) and SLUGS[a[4]] == "kan-88",
          f"last play and its station (got {a and a[3:5]})")

    print("6. ordered by plays in the window")
    n30 = [sum(s[5][i + 2] for i in range(0, len(s[5]), 3)) for s in idx["songs"]]
    check(n30 == sorted(n30, reverse=True), f"window plays descending (got {n30})")

    print("7. unknown station")
    d = by_title.get("y")
    check(d is not None and d[2] == 1 and d[5] == [] and d[4] is None and isinstance(d[3], int),
          f"unknown slug kept in totals, no station cell (got {d})")

    print("8. per-station totals and last play")
    ts = lambda iso: int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    per = {SLUGS[a[6][i]]: (a[6][i + 1], a[6][i + 2]) for i in range(0, len(a[6]), 3)} if a and len(a) > 6 else {}
    check(per == {"galgalatz": (2, ts("2026-11-30T08:00:00Z")), "kan-88": (1, ts("2026-11-30T09:00:00Z")),
                  "galil": (2, ts("2026-11-29T12:00:00Z"))},
          f"song A per station (all-time n, last) incl. the 40-day-old galil play (got {per})")
    check(d is not None and len(d) > 6 and d[6] == [], f"unknown slug: no per-station entry (got {d and d[6:]})")

    print("9. today's play times per station")
    tt = [(SLUGS[a[7][i]], a[7][i + 1]) for i in range(0, len(a[7]), 2)] if a and len(a) > 7 else None
    check(tt == [("galgalatz", ts("2026-11-29T22:30:00Z")), ("galgalatz", ts("2026-11-30T08:00:00Z")),
                 ("kan-88", ts("2026-11-30T09:00:00Z"))],
          f"song A today's times, Israel day, oldest first (got {tt})")
    check(b is not None and len(b) > 7 and b[7] == [], f"song B: no plays today -> empty (got {b and b[7:]})")

    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
