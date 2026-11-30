#!/usr/bin/env python3
"""
verify_publish_failure_log.py - a failed generate run logs the real error.

generate_data.py prints DB errors ("[supabase_db] get_track_flags failed: ...")
to stdout, and publish.py used to log only stderr[:200], so 664 failures in
Nov 2026 said only "track_flags read failed" with the cause thrown away.

Drives the REAL publish.generate_and_publish() with subprocess.run replaced by
a fake (no generate run, no upload), and the REAL ops_monitor parser.

Checks:
  1. non-zero exit: the publish_generate_failed JSON line carries `detail`
     with the stdout error line, and the text line is unchanged
  2. timeout: same, with the partial stdout captured before the kill
  3. ops_monitor.parse_publish_runs still counts each failure as ONE failed run
  4. `detail` is bounded (a huge stdout cannot flood updater.log)

Run:  .venv/bin/python tests/verify_publish_failure_log.py      (exit 0 = pass)
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ops_monitor  # noqa: E402
import publish  # noqa: E402

FAILS: list[str] = []
DB_ERR = "[supabase_db] get_track_flags failed: SSL SYSCALL error: EOF detected"
GUARD = "[generate_data] track_flags read failed - refusing to publish unfiltered music stats"


def check(cond: bool, msg: str) -> None:
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


def run_with(fake) -> list[str]:
    real = publish.subprocess.run
    publish.subprocess.run = fake
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            publish.generate_and_publish()
    finally:
        publish.subprocess.run = real
    return buf.getvalue().splitlines()


def event_line(lines: list[str]) -> dict:
    for ln in lines:
        if ln.startswith('{"') and '"publish_generate_failed"' in ln:
            return json.loads(ln)
    return {}


def test_nonzero_exit() -> None:
    print("1. generate exits non-zero")
    stdout = "  [flags] loading\n" + DB_ERR + "\n"

    def fake(args, **kw):
        return subprocess.CompletedProcess(args, 1, stdout=stdout, stderr=GUARD + "\n")

    lines = run_with(fake)
    ev = event_line(lines)
    check(bool(ev), "publish_generate_failed JSON line present")
    check(DB_ERR in ev.get("detail", ""), "detail carries the DB error from stdout")
    check(any(ln.startswith("[publish] generate failed: " + GUARD) for ln in lines),
          "text failure line unchanged")
    runs = ops_monitor.parse_publish_runs(lines)
    check(len(runs) == 1 and runs[0]["ok"] is False and runs[0]["ts"] is not None,
          f"ops_monitor sees one dated failed run (got {runs})")


def test_timeout() -> None:
    print("2. generate times out")

    def fake(args, **kw):
        raise subprocess.TimeoutExpired(args, kw.get("timeout"), output=DB_ERR + "\n", stderr="")

    lines = run_with(fake)
    ev = event_line(lines)
    check("[publish] generate failed: timed out after 300 s" in lines, "timeout text line unchanged")
    check(DB_ERR in ev.get("detail", ""), "detail carries the partial stdout")
    runs = ops_monitor.parse_publish_runs(lines)
    check(len(runs) == 1 and runs[0]["ok"] is False, f"ops_monitor sees one failed run (got {runs})")

    def fake_bytes(args, **kw):
        raise subprocess.TimeoutExpired(args, kw.get("timeout"), output=DB_ERR.encode(), stderr=None)

    ev = event_line(run_with(fake_bytes))
    check(DB_ERR in ev.get("detail", ""), "bytes / None output from TimeoutExpired handled")


def test_bounded() -> None:
    print("3. detail is bounded")

    def fake(args, **kw):
        return subprocess.CompletedProcess(args, 1, stdout="x" * 50000 + "\n" + DB_ERR, stderr=GUARD)

    lines = run_with(fake)
    ev = event_line(lines)
    check(0 < len(ev.get("detail", "")) <= 800, f"detail length {len(ev.get('detail', ''))} <= 800")
    check(ev.get("detail", "").endswith(GUARD), "keeps the END of the output (where the error is)")
    check(len(lines) == 2, f"exactly 2 log lines per failure (got {len(lines)})")


def test_single_publisher() -> None:
    """Two publishers existed (crontab */5 publish.py + the collector's own),
    so generate runs could overlap and race on the mirror and docs/data."""
    print("4. only one publish at a time")
    import tempfile
    import threading
    import time
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow(args, **kw):
        calls.append(1)
        started.set()
        release.wait(5)
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="x")

    real_run, real_lock = publish.subprocess.run, publish.LOCK_FILE
    publish.LOCK_FILE = Path(tempfile.mkdtemp()) / ".publish.lock"
    publish.subprocess.run = slow
    try:
        t = threading.Thread(target=lambda: publish.generate_and_publish(), daemon=True)
        t.start()
        started.wait(5)
        buf = io.StringIO()
        t0 = time.monotonic()
        with contextlib.redirect_stdout(buf):
            out = publish.generate_and_publish()
        dt = time.monotonic() - t0
        release.set()
        t.join(5)
        lines = buf.getvalue().splitlines()
        check(len(calls) == 1, f"second run did not start generate (calls={len(calls)})")
        check(dt < 1 and out == {"changed": 0, "uploaded": 0, "bytes": 0}, f"second run skipped at once ({dt:.2f}s)")
        check(ops_monitor.parse_publish_runs(lines) == [], f"a skip is not a failed run for ops ({lines})")
        calls.clear()
        release.set()
        with contextlib.redirect_stdout(io.StringIO()):
            publish.generate_and_publish()
        check(len(calls) == 1, "lock released: the next run proceeds")
    finally:
        release.set()
        publish.subprocess.run, publish.LOCK_FILE = real_run, real_lock


if __name__ == "__main__":
    # Never the real data/.publish.lock: while the live collector publishes it
    # is held, and every run below would be skipped (seen 2026-11-30).
    import tempfile
    publish.LOCK_FILE = Path(tempfile.mkdtemp()) / ".publish.lock"
    test_single_publisher()
    test_nonzero_exit()
    test_timeout()
    test_bounded()
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    sys.exit(1 if FAILS else 0)
