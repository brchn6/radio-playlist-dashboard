#!/usr/bin/env python3
"""
verify_updater_poll.py - publishing never stalls proxy polling.

Real failure: updater.main() called publish() inline. A publish (generate +
upload) takes ~2 min, so each station was polled every ~140 s while proxies
replace their result every 60 s. A play recognized only once was overwritten
before the collector saw it: 1-5% of plays per station never saved.

Drives the REAL updater.main() and updater.publish_async() with a fake DB,
fake proxies and a slow fake generate_and_publish. Never touches the real DB,
proxies, retry queue or docs/data.

Checks:
  1. polling keeps its interval while a publish is running
  2. at most one publish runs at a time
  3. a new publish starts after the previous one finishes
  4. publish_async returns immediately
  5. RETENTION_DAYS default matches the service (36500), so a manual run
     without the env var cannot delete history

Run:  .venv/bin/python tests/verify_updater_poll.py      (exit 0 = pass)
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import updater  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeDB:
    def get_stations(self):
        return [{"id": 1, "slug": "st", "proxy_port": 1}]

    def record_system_event(self, *a, **k):
        return True

    def get_open_non_music_event(self, *a):
        return {"id": 1}

    def start_non_music_event(self, *a, **k):
        return 1

    def end_non_music_event(self, *a):
        return None

    def track_exists(self, **k):
        return True

    def cleanup_old_tracks(self, days):
        return 0

    def close(self):
        pass


def test_loop() -> None:
    print("1-3. poll loop vs slow publish")
    polls: list[float] = []
    active = 0
    max_active = 0
    publishes = 0
    lock = threading.Lock()

    def fake_fetch(port, timeout=15):
        polls.append(time.monotonic())
        if len(polls) >= 12:
            updater.running = False
        return None

    def slow_publish(*a, **k):
        nonlocal active, max_active, publishes
        with lock:
            active += 1
            publishes += 1
            max_active = max(max_active, active)
        time.sleep(0.8)                       # "2 minutes", scaled
        with lock:
            active -= 1
        return {"changed": 0, "uploaded": 0, "bytes": 0}

    orig = (updater.SupabaseDB, updater.fetch_proxy, updater.generate_and_publish,
            updater.flush_retry_queue, sys.argv)
    updater.SupabaseDB = FakeDB
    updater.fetch_proxy = fake_fetch
    updater.generate_and_publish = slow_publish
    updater.flush_retry_queue = lambda db: None
    sys.argv = ["updater.py", "--interval", "0"]   # 0 -> loop floor (0.5 s) paces polls
    updater.running = True
    try:
        t0 = time.monotonic()
        updater.main()
        took = time.monotonic() - t0
    finally:
        (updater.SupabaseDB, updater.fetch_proxy, updater.generate_and_publish,
         updater.flush_retry_queue, sys.argv) = orig
        updater.running = True
    gaps = [b - a for a, b in zip(polls, polls[1:])]
    check(len(polls) == 12, f"12 polls done (got {len(polls)})")
    check(max(gaps) < 0.7, f"max gap between polls {max(gaps):.2f}s < 0.7s while publishes take 0.8s")
    check(max_active == 1, f"at most one publish at a time (got {max_active})")
    check(publishes >= 3, f"publishes keep starting back to back (got {publishes} in {took:.1f}s)")


def test_async_returns() -> None:
    print("4. publish_async does not block")
    release = threading.Event()
    orig = updater.generate_and_publish
    updater.generate_and_publish = lambda *a, **k: release.wait(5)
    try:
        t0 = time.monotonic()
        first = updater.publish_async()
        second = updater.publish_async()
        dt = time.monotonic() - t0
        check(first is True and second is False, f"start once, skip while running (got {first}, {second})")
        check(dt < 0.2, f"returned in {dt:.3f}s")
        release.set()
        updater.wait_for_publish(5)
        check(updater.publish_async() is True, "starts again after the previous finished")
        updater.wait_for_publish(5)
    finally:
        release.set()
        updater.generate_and_publish = orig


def test_retention_default() -> None:
    print("5. retention default")
    import inspect
    src = inspect.getsource(updater)
    check('os.environ.get("RETENTION_DAYS", "36500")' in src,
          "RETENTION_DAYS defaults to 36500 like deploy/systemd/radio-updater.service")


def test_stale_result() -> None:
    """2026-11-28: galil's stream 404'd for 16 h; the proxy kept serving its
    last good result, so the collector treated a dead station as playing and
    printed new_track for the same song every poll."""
    print("6. stale proxy result")
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)

    def state(ago_s):
        ts = (now - timedelta(seconds=ago_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"last_result": {"found": True, "artist": "Meir Ariel", "title": "T",
                                "shazam_key": "1", "recognized_at": ts}}
    check(updater.extract_track(state(90)) is not None, "a 90 s old result is a track")
    check(updater.extract_track(state(updater.STALE_RESULT_SECONDS + 60)) is None,
          "a result older than STALE_RESULT_SECONDS is no track (station not heard)")
    check(updater.STALE_RESULT_SECONDS <= 900, f"stale limit {updater.STALE_RESULT_SECONDS}s <= 15 min")
    no_ts = {"last_result": {"found": True, "artist": "A", "title": "T"}}
    check(updater.extract_track(no_ts) is not None, "a result without a timestamp is still accepted")


if __name__ == "__main__":
    test_stale_result()
    test_loop()
    test_async_returns()
    test_retention_default()
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    sys.exit(1 if FAILS else 0)
