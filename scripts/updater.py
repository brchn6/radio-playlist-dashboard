#!/usr/bin/env python3
"""
1036 Playlist Dashboard — Multi-Station Updater Daemon.

Polls ALL ShazamIO proxy instances, stores new tracks directly into Supabase
Postgres (source of truth), and publishes the precomputed aggregates to
Supabase Storage for the dashboard to read.

This daemon does NOT touch git. It used to `git commit && git push` docs/data
every 120s — ~720 commits/day — which is what put the GitHub account at risk.
The data layer now lives entirely in Supabase; GitHub Pages only serves the
static frontend, deployed by .github/workflows/deploy.yml on real code commits.

Reliability: if a Supabase write fails, the row goes into a local retry queue
(data/retry_queue.jsonl) and is retried on every cycle. No data is lost.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from supabase_db import SupabaseDB  # noqa: E402
from publish import generate_and_publish  # noqa: E402

RETRY_QUEUE_PATH = PROJECT_ROOT / "data" / "retry_queue.jsonl"

# ── defaults ───────────────────────────────────────────────────────────
DEFAULT_INTERVAL = 20
# Matches deploy/systemd/radio-updater.service. The old default (45) would
# delete every play older than 45 days on a manual run without the env var.
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "36500"))
# Every 4h at the default 20s poll: CLEANUP_INTERVAL 720 x DEFAULT_INTERVAL 20s = 14,400s.
# Scales linearly with the poll interval (e.g. ~6h at a 30s poll).
CLEANUP_INTERVAL = int(os.environ.get("CLEANUP_INTERVAL", "720"))
DEDUPE_WINDOW_MINUTES = int(os.environ.get("DEDUPE_WINDOW_MINUTES", "30"))
# A proxy keeps serving its LAST result when capture fails (galil's stream
# 404'd for 16 h on 2026-11-27/28 and the collector called it "playing").
# Proxies recognize every 60 s; a result older than this is not current.
STALE_RESULT_SECONDS = int(os.environ.get("STALE_RESULT_SECONDS", "600"))

running = True


def handle_signal(signum: int, frame) -> None:
    global running
    print(f"[updater] Signal {signum}, shutting down...", flush=True)
    running = False


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── retry queue ────────────────────────────────────────────────────────

def _queue_path() -> Path:
    RETRY_QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    return RETRY_QUEUE_PATH


def enqueue_failed_track(row: dict[str, Any]) -> None:
    """Append a failed track write to the retry queue."""
    try:
        with open(_queue_path(), "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except Exception as exc:
        print(f"[updater] retry queue write failed: {exc}", flush=True)


def flush_retry_queue(db: SupabaseDB) -> int:
    """Try to re-insert all queued tracks. Returns number flushed."""
    qp = _queue_path()
    if not qp.exists() or qp.stat().st_size == 0:
        return 0

    try:
        lines = qp.read_text("utf-8").strip().splitlines()
    except Exception as exc:
        print(f"[updater] retry queue read failed: {exc}", flush=True)
        return 0

    if not lines:
        return 0

    kept: list[str] = []
    flushed = 0
    for line in lines:
        try:
            row = json.loads(line)
            ok = db.insert_track(
                station_id=row["station_id"],
                artist=row["artist"],
                title=row["title"],
                text=row.get("text", ""),
                url=row.get("url", ""),
                shazam_key=row.get("shazam_key", ""),
                isrc=row.get("isrc", ""),
                bpm=row.get("bpm"),
                musical_key=row.get("musical_key"),
                recognized_at=row.get("recognized_at", now_iso()),
                station_slug=row.get("station_slug", ""),
            )
            if ok:
                flushed += 1
            else:
                kept.append(line)
        except Exception:
            kept.append(line)

    # Rewrite with only the still-failed lines
    try:
        qp.write_text("\n".join(kept) + ("\n" if kept else ""), "utf-8")
    except Exception as exc:
        print(f"[updater] retry queue rewrite failed: {exc}", flush=True)

    if flushed:
        print(json.dumps({"event": "retry_queue_flushed", "count": flushed}), flush=True)
    return flushed


# ── publishing ─────────────────────────────────────────────────────────

def publish() -> None:
    """Regenerate the aggregates and push the changed ones to Supabase Storage.

    Best-effort by contract: publishing is downstream of collection, so a
    Supabase or network failure logs and returns rather than killing the loop.
    publish.py only records a file's hash once its upload succeeds, so a failed
    file is simply retried on the next cycle.
    """
    try:
        generate_and_publish()
    except Exception as exc:  # noqa: BLE001
        print(f"[updater] publish failed (data is safe in Postgres): {exc}", flush=True)


_publish_thread: threading.Thread | None = None


def publish_async() -> bool:
    """Start publish() in a background thread unless one is already running.

    Publishing used to run inline in the poll loop. It takes ~2 min, so each
    station was polled every ~140 s while proxies replace their result every
    60 s: a play recognized once was overwritten unseen (1-5% of plays lost).
    publish() uses its own subprocess + HTTP uploads, never the loop's DB
    connection, so it is safe off-thread. Returns True if a run was started.
    """
    global _publish_thread
    if _publish_thread is not None and _publish_thread.is_alive():
        return False
    _publish_thread = threading.Thread(target=publish, name="publish", daemon=True)
    _publish_thread.start()
    return True


def wait_for_publish(timeout: float | None = None) -> None:
    """Block until the running publish (if any) ends."""
    if _publish_thread is not None:
        _publish_thread.join(timeout)


# ── proxy polling ──────────────────────────────────────────────────────

def fetch_proxy(port: int, timeout: int = 15) -> dict[str, Any] | None:
    """Fetch /current from a single proxy by port."""
    url = f"http://127.0.0.1:{port}/current"
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"[updater] proxy offline port={port}: {e}", flush=True)
        return None


def extract_track(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract recognized track from proxy state."""
    if not state:
        return None
    result = state.get("last_result")
    if not result or not isinstance(result, dict):
        return None
    if not result.get("found"):
        return None
    heard = result.get("recognized_at")
    if heard:
        try:
            age = (datetime.now(timezone.utc)
                   - datetime.fromisoformat(str(heard).replace("Z", "+00:00"))).total_seconds()
        except ValueError:
            age = 0
        if age > STALE_RESULT_SECONDS:
            return None   # station not currently heard: a stale result is no track
    return {
        "artist": (result.get("artist") or "").strip(),
        "title": (result.get("title") or "").strip(),
        "text": result.get("text") or "",
        "url": result.get("url") or "",
        "shazam_key": result.get("shazam_key") or "",
        "isrc": result.get("isrc") or "",
        "bpm": result.get("bpm"),
        "musical_key": result.get("musical_key"),
        "recognized_at": result.get("recognized_at") or now_iso(),
    }


# ── main loop ──────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-station updater daemon")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    db = SupabaseDB()
    stations = db.get_stations()
    station_map = {s["proxy_port"]: s["id"] for s in stations}

    print(json.dumps({
        "event": "updater_start",
        "stations": len(stations),
        "ports": list(station_map.keys()),
        "interval": args.interval,
        "source": "supabase",
    }), flush=True)

    # Record system event for uptime tracking
    try:
        db.record_system_event("collector_start", "collector", "Updater started")
    except Exception:
        pass  # best-effort

    iteration = 0

    while running:
        iteration += 1
        loop_start = time.time()

        # ── Flush any previously failed writes ──
        flush_retry_queue(db)

        # ── Poll each proxy ──
        for s in stations:
            port = s["proxy_port"]
            station_id = s["id"]

            proxy_state = fetch_proxy(port)
            track = extract_track(proxy_state)

            if not track:
                # No song detected — log as non-music. ONLY start when none is
                # open: continuous silence must extend one interval, not
                # flip-flop start/end on every poll (codebase review issue 5).
                open_event = db.get_open_non_music_event(station_id)
                if not open_event:
                    db.start_non_music_event(station_id, reason="unknown")
                continue

            # Song detected — close any open non-music interval
            db.end_non_music_event(station_id)

            # Dedup within window
            if db.track_exists(
                station_id=station_id,
                shazam_key=track.get("shazam_key", ""),
                artist=track["artist"],
                title=track["title"],
                within_minutes=DEDUPE_WINDOW_MINUTES,
            ):
                continue  # still the same play

            # New track!
            slug = s["slug"]
            print(json.dumps({
                "event": "new_track",
                "station": slug,
                "artist": track["artist"],
                "title": track["title"],
                "text": track.get("text", ""),
                "port": port,
            }), flush=True)

            recognized_at = track.get("recognized_at", now_iso())

            # Write directly to Supabase Postgres
            ok = db.insert_track(
                station_id=station_id,
                artist=track["artist"],
                title=track["title"],
                text=track.get("text", ""),
                url=track.get("url", ""),
                shazam_key=track.get("shazam_key", ""),
                isrc=track.get("isrc", ""),
                bpm=track.get("bpm"),
                musical_key=track.get("musical_key"),
                recognized_at=recognized_at,
                station_slug=slug,
            )

            if not ok:
                # Record supabase error event for uptime tracking
                try:
                    db.record_system_event("collector_supabase_error", "collector",
                                           "Supabase write failed for " + slug)
                except Exception:
                    pass  # best-effort

                # Supabase write failed — save to retry queue
                enqueue_failed_track({
                    "station_id": station_id,
                    "station_slug": slug,
                    "artist": track["artist"],
                    "title": track["title"],
                    "text": track.get("text", ""),
                    "url": track.get("url", ""),
                    "shazam_key": track.get("shazam_key", ""),
                    "isrc": track.get("isrc", ""),
                    "bpm": track.get("bpm"),
                    "musical_key": track.get("musical_key"),
                    "recognized_at": recognized_at,
                })
                print(json.dumps({
                    "event": "track_queued",
                    "station": slug,
                    "artist": track["artist"],
                    "title": track["title"],
                }), flush=True)

        # ── Regenerate + publish the aggregates (off the poll loop) ──
        publish_async()

        # ── Periodic cleanup ──
        if iteration % CLEANUP_INTERVAL == 0:
            deleted = db.cleanup_old_tracks(days=RETENTION_DAYS)
            if deleted:
                print(json.dumps({"event": "cleanup", "deleted": deleted}), flush=True)
                publish_async()   # skipped if one is running; the next cycle covers it

        if args.once:
            wait_for_publish()
            break

        elapsed = time.time() - loop_start
        time.sleep(max(0.5, args.interval - elapsed))

    # Record stop event for uptime tracking
    try:
        db.record_system_event("collector_stop", "collector", "Updater stopped")
    except Exception:
        pass  # best-effort

    db.close()
    print(json.dumps({"event": "updater_stopped"}), flush=True)


if __name__ == "__main__":
    main()
