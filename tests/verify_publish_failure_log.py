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


if __name__ == "__main__":
    test_nonzero_exit()
    test_timeout()
    test_bounded()
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    sys.exit(1 if FAILS else 0)
