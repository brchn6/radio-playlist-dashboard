#!/usr/bin/env python3
"""
Generate precomputed JSON aggregates from Supabase Postgres — Multi-station.

All aggregates are precomputed here so the dashboard payload stays bounded
no matter how large the database grows. Hour-of-day aggregates use Israel
local time (Asia/Jerusalem); raw timestamps stay UTC ISO.

Files written to docs/data/:
  stations.json        station registry
  current.json         latest track per station
  stats.json           headline stats (only file carrying updated_at)
  recent.json          last RECENT_LIMIT tracks (tiny, changes every cycle)
  history_index.json   list of per-day shards + totals (changes once a day)
  history/YYYY-MM-DD.json  per-day immutable track shards (only today changes)
  top.json             top artists/songs per time window, with prev-window counts
  songs.json           per-song play counts (30 Israel days, by day and station)
  trends.json          daily activity, discovery rate, rising artists
  cross_station.json   songs heard on 2+ stations
  bpm_key.json, clusters.json, transitions.json, transition_map.json, uptime.json

Egress discipline: the old single history.json (all tracks, ~28 MB) changed
its content-hash every cycle, so every open tab re-downloaded it every poll.
Now only recent.json (small) and today's day-shard change; all older day
shards are immutable and cached by CDN + browser forever.

Retired v2 artifacts (timeline.json, heatmap.json, non_music.json, stations/)
are deleted from the output dir on every run — see RETIRED below.
"""

from __future__ import annotations

import json
import math
import statistics
import sys
from pathlib import Path

# Ensure scripts/ is on the path for sibling imports (supabase_db, etc.)
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import numpy as np

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from supabase_db import SupabaseDB
from ops_model import ops_payload

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "docs" / "data"

# Artifacts retired in v2 that must never be generated or shipped again.
# generate_all() deletes these from the output dir every run so publish.py
# (which globs every *.json under docs/data/) cannot re-ship them.
# history.json was retired by the sharding change (2026-08-10): it was a
# single all-tracks file whose hash moved every cycle, burning egress.
RETIRED = {"heatmap.json", "timeline.json", "non_music.json", "history.json"}

IL_TZ = ZoneInfo("Asia/Jerusalem")

TIMELINE_HOURS = 48
CLUSTER_HOURS = 48        # how far back the cluster graph looks
CLUSTER_REFRESH_HOURS = 24  # regenerate clusters only this often (meta-analysis)

# ── History sharding ────────────────────────────────────────────────────
# The old single history.json carried EVERY track, so its content hash moved
# on every new track and every open tab re-downloaded ~28 MB each poll. Now:
#   recent.json          last RECENT_LIMIT tracks, newest first (changes each cycle)
#   history_index.json   tiny manifest of day shards
#   history/YYYY-MM-DD.json  immutable per-day shards (only today changes)
RECENT_LIMIT = 300
TRANSITION_MAP_REFRESH_HOURS = 24  # 6.8MB explorer map — meta-analysis, refresh rarely
SLOW_REFRESH_SECONDS = 300  # 5 min: slow aggregates (top/transitions/bpm/trends/cross/stats)
# Event types that actually indicate downtime (lifecycle events like
# collector_start/proxy_start/watchdog_recovery are records, not outages).
OUTAGE_TYPES = ("outage_start", "proxy_crash", "collector_crash", "connection_issue")

# ── Local track mirror (Option A incremental egress fix) ────────────────
# Every generate cycle used to re-pull ALL tracks from Supabase Postgres
# (~15 MB × 180/h = ~2.7 GB/h of database egress). That single read was the
# dominant ongoing egress cost. Now we keep an append-only local mirror of
# every track on the collector host and only query the DB for rows newer than
# our last checkpoint (a handful of KB). Postgres stays the durable source of
# truth; the mirror is a local cache that makes the aggregates cheap to build.
#
# Files (both under data/, which is gitignored):
#   data/tracks_mirror.jsonl  append-only, one JSON track per line
#   data/mirror_state.json    {"last_ts": ISO, "count": N} checkpoint
MIRROR_PATH = PROJECT_ROOT / "data" / "tracks_mirror.jsonl"
MIRROR_STATE_PATH = PROJECT_ROOT / "data" / "mirror_state.json"
MIRROR_BACKUP_SUFFIX = ".bak"
# The delta re-reads this far behind the newest mirror row. Stations save at
# different speeds (insert lag up to ~30 min seen), so `recognized_at > newest`
# alone skipped late rows forever (508 of 294,850 by 2026-11-27). Ids dedupe.
MIRROR_OVERLAP_SECONDS = 2 * 3600
# Safety net for anything later than the overlap (e.g. a retry-queue flush
# after a DB outage): compare id sets with the DB and fetch what is missing.
MIRROR_RECONCILE_HOURS = 6


def load_mirror() -> list[dict[str, Any]]:
    """Read the local mirror (all tracks, newest first). Fast, no network.

    Dedupes by id on read. The file is append-only, so any row that was ever
    appended twice would otherwise be counted twice by every aggregate that
    reads the mirror. 448 such duplicate lines were found on 2026-09-14 (from
    before this guard existed), which inflated those plays in the published
    counts. The guard makes the read path correct regardless of file state;
    scripts/repair_mirror.py compacts the file itself.
    """
    if not MIRROR_PATH.exists():
        return []
    tracks = []
    seen_ids: set[Any] = set()
    with MIRROR_PATH.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                t = json.loads(line)
            except ValueError:
                continue  # skip a torn tail line from a crash
            tid = t.get("id")
            if tid is not None:
                if tid in seen_ids:
                    continue  # duplicate id - keep the first copy only
                seen_ids.add(tid)
            tracks.append(t)
    return tracks


def read_mirror_state() -> dict[str, Any]:
    try:
        return json.loads(MIRROR_STATE_PATH.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def write_mirror_state(last_ts: str, count: int, **extra: Any) -> None:
    """Update last_ts/count (and any extra keys), KEEPING the other keys.

    It used to replace the whole file, which dropped prune_mirror's
    `last_prune` every cycle, so the "once per 6 h" prune re-read the full
    mirror on every run.
    """
    state = read_mirror_state()
    state.update({"last_ts": last_ts, "count": count, **extra})
    try:
        MIRROR_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        MIRROR_STATE_PATH.write_text(json.dumps(state), "utf-8")
    except OSError as exc:
        print(f"[mirror] could not save state: {exc}", flush=True)


def append_mirror(new_tracks: list[dict[str, Any]]) -> None:
    """Append rows to the mirror file (crash-safe: torn tail is skipped on read)."""
    if not new_tracks:
        return
    MIRROR_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with MIRROR_PATH.open("a", encoding="utf-8") as f:
            for t in new_tracks:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[mirror] append failed: {exc}", flush=True)


def prune_mirror(retention_days: int = 36500) -> None:
    """Drop mirror rows older than retention (DB has the same cap).

    Only actually rewrites when something is removed. To avoid re-scanning the
    file every 20s cycle, it checks the state file's last_prune timestamp and
    scans at most once per 6 hours (matching the DB cleanup cadence).
    """
    if not MIRROR_PATH.exists():
        return
    state = read_mirror_state()
    last_prune = state.get("last_prune", "")
    if last_prune:
        try:
            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(last_prune)).total_seconds() / 3600
            if age_h < 6:
                return
        except ValueError:
            pass
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    kept: list[dict[str, Any]] = []
    removed = 0
    with MIRROR_PATH.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                t = json.loads(line)
            except ValueError:
                continue
            if t.get("recognized_at", "") < cutoff:
                removed += 1
            else:
                kept.append(t)
    state["last_prune"] = datetime.now(timezone.utc).isoformat()
    if removed:
        tmp = MIRROR_PATH.with_suffix(MIRROR_PATH.suffix + MIRROR_BACKUP_SUFFIX)
        try:
            tmp.write_text("".join(json.dumps(t, ensure_ascii=False) + "\n" for t in kept), "utf-8")
            tmp.replace(MIRROR_PATH)
            state["count"] = len(kept)
            print(f"[mirror] pruned {removed} rows older than {retention_days}d", flush=True)
        except OSError as exc:
            print(f"[mirror] prune failed: {exc}", flush=True)
    try:
        MIRROR_STATE_PATH.write_text(json.dumps(state), "utf-8")
    except OSError:
        pass


def track_order_key(t: dict[str, Any]) -> tuple[str, int]:
    """Deterministic total order for track rows: (recognized_at, id).

    DB reads truncate timestamps to seconds ('YYYY-MM-DDTHH:MM:SSZ'), so 8
    stations routinely share the same second. Sorting on recognized_at alone
    leaves those ties in whatever order the source returned them; breaking on
    id makes the order stable across cycles, so unchanged data produces
    byte-identical aggregates (see the history day shards).
    """
    return t.get("recognized_at", ""), t.get("id") or 0


def _iso_minus(ts: str, seconds: int) -> str:
    """'YYYY-MM-DDTHH:MM:SSZ' minus N seconds, same format (falls back to ts)."""
    dt = parse_utc(ts)
    if dt is None:
        return ts
    return (dt - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reconcile_due(state: dict[str, Any]) -> bool:
    last = parse_utc(state.get("last_reconcile") or "")
    if last is None:
        return True
    return datetime.now(timezone.utc) - last >= timedelta(hours=MIRROR_RECONCILE_HOURS)


def sync_mirror(db: SupabaseDB, retention_days: int = 36500) -> list[dict[str, Any]]:
    """Return the full track list, fetching only the delta from Postgres.

    First run (no mirror): full pull once. Afterwards: read the local mirror
    (fast) + query get_history_since(last_ts) (tiny) + merge + checkpoint.
    The returned list is always in deterministic (recognized_at, id)
    newest-first order, independent of whether the delta was empty.
    """
    local = load_mirror()
    if local:
        # Mirror is authoritative for what we already have; last_ts = newest row.
        # (We trust the file over the state file; state is just a sanity aid.)
        newest = max(t["recognized_at"] for t in local if t.get("recognized_at"))
        state = read_mirror_state()
        last_ts = state.get("last_ts") or newest
        last_ts = max(last_ts, newest)
        since = _iso_minus(last_ts, MIRROR_OVERLAP_SECONDS)
        delta = db.get_history_since(since)
        known_ids = {t.get("id") for t in local}
        fresh = [t for t in delta if t.get("id") not in known_ids]
        extra: dict[str, Any] = {}
        if _reconcile_due(state):
            db_ids = db.get_track_ids()
            if db_ids is not None:
                have = known_ids | {t.get("id") for t in fresh}
                missing = [i for i in db_ids if i not in have]
                if missing:
                    recovered = db.get_tracks_by_ids(missing)
                    fresh.extend(recovered)
                    print(f"[mirror] reconcile: recovered {len(recovered)} of "
                          f"{len(missing)} rows missing from the mirror", flush=True)
                extra["last_reconcile"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if fresh:
            append_mirror(fresh)
            local.extend(fresh)
        # Deterministic newest-first ordering, whether or not new rows arrived.
        # Sorting on recognized_at alone would leave second-level ties (8
        # stations share seconds constantly) in whatever order the delta or the
        # file happened to hold them, making the aggregates alternate between
        # two states and publish.py re-upload ~2.5 MB of shards every cycle. (An empty
        # delta used to return the raw mirror-file order here.)
        local.sort(key=track_order_key, reverse=True)
        newest = max((t["recognized_at"] for t in local if t.get("recognized_at")), default="")
        write_mirror_state(newest, len(local), **extra)
        return local

    # First run (or mirror wiped): one-time full pull, then incremental forever.
    total_count = db.get_all_tracks_count()
    full = db.get_history(limit=total_count or 1)
    append_mirror(full)
    newest = max((t["recognized_at"] for t in full if t.get("recognized_at")), default="")
    write_mirror_state(newest, len(full))
    return full
TOP_LIMIT = 50                # per window; client re-ranks for station filter
TOP_WINDOWS = [("1h", 1), ("24h", 24), ("7d", 168), ("30d", 720), ("all", None)]
HEATMAP_STATION_DAYS = 2   # was 7 — user wants mean over 48h, not 7 days
HEATMAP_DOW_DAYS = 30
TRENDS_DAYS = 30
RISING_MIN_PLAYS = 3

# ── BPM realtime ─────────────────────────────────────────────────────────
BPM_LOOKBACK_HOURS = 48
BPM_BUCKET_MINUTES = 60

# ── Repeat-data epoch ──────────────────────────────────────────────────
# Until this moment the collector deduped tracks against ALL of history, so a
# song replayed later on the same station was silently dropped: every track
# before this timestamp has its repeats stripped. Play counts and any
# repetition/redundancy metric are therefore MEANINGLESS on earlier rows —
# computing them would understate repetition and let us publish false claims
# about real radio stations. Any metric that counts repeats MUST filter with
# repeat_safe() and MUST NOT be shown before MIN_EPOCH_HOURS of data exist.
REPEAT_DATA_EPOCH = datetime(2026, 7, 13, 18, 5, 0, tzinfo=timezone.utc)
MIN_EPOCH_HOURS = 48


def repeat_safe(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only the tracks whose repeat counts can be trusted (see REPEAT_DATA_EPOCH)."""
    return [t for t in tracks if t["_dt"] >= REPEAT_DATA_EPOCH]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def safe_json(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: safe_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [safe_json(v) for v in obj]
    if isinstance(obj, (int, float, str, bool, type(None))):
        return obj
    return str(obj)


def write_json(path: Path, payload: Any, sizes: dict[str, int], rel: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(safe_json(payload), ensure_ascii=False, separators=(",", ":")) + "\n",
        "utf-8",
    )
    sizes[rel] = path.stat().st_size


def maybe_write_json(path: Path, rel: str, build, sizes: dict[str, int],
                     min_age_s: int, now: datetime) -> None:
    """Write path only if it is older than min_age_s (or missing).

    Slow aggregates (meta-analysis) do not need per-cycle freshness. Rewriting
    them every collector cycle moves their content hash, so every open tab
    re-downloads them on every poll — that is the egress leak. If the file is
    still fresh we record its existing size so the manifest stays stable and
    skip the build entirely. build is a zero-arg callable returning the payload.
    """
    if path.exists():
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        age_s = (now - mtime).total_seconds()
        if age_s < min_age_s:
            sizes[rel] = path.stat().st_size
            print(f"  [{rel}] skipped — {age_s/60:.1f} min old (< {min_age_s/60:.0f} min refresh)", flush=True)
            return
    write_json(path, build(), sizes, rel)


def song_key(t: dict[str, Any]) -> str:
    return (t["artist"] or "").lower() + "|" + (t["title"] or "").lower()


# ── Non-music flags (jingles / ad beds / show themes) ───────────────────
# Shazam matches jingles and ad beds as songs. The `track_flags` table is the
# single source of truth for which song_keys are non-music. Every MUSIC
# aggregate (top, trends, cross, clusters, bpm/key, transitions, first_seen)
# is built from the music-only list; the raw log (recent, history shards,
# current) keeps every row and only gains a `flag` field. Flagged tracks are
# published on their own in jingles.json.
FLAG_KINDS = ("jingle", "ad", "show_theme")
CROSS_LIMIT = 30


def load_flags(db: SupabaseDB) -> dict[str, dict[str, Any]]:
    """song_key -> flag row. Aborts if the read FAILED.

    get_track_flags() returns None on a read failure (vs [] = nothing
    flagged). Publishing in that state would silently put jingles back into
    every music chart, so we refuse to generate instead.
    """
    flags = db.get_track_flags()
    if flags is None:
        raise SystemExit("[generate_data] track_flags read failed - refusing to "
                         "publish unfiltered music stats")
    return {f["song_key"]: f for f in flags}


def split_flagged(tracks: list[dict[str, Any]], flags: dict[str, dict[str, Any]]
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(music, flagged), each keeping the input order."""
    music: list[dict[str, Any]] = []
    flagged: list[dict[str, Any]] = []
    for t in tracks:
        (flagged if song_key(t) in flags else music).append(t)
    return music, flagged


def flag_of(t: dict[str, Any], flags: dict[str, dict[str, Any]]) -> str | None:
    f = flags.get(song_key(t))
    return f["kind"] if f else None


def filter_cross(cross_tracks: list[dict[str, Any]], flags: dict[str, dict[str, Any]],
                 limit: int = CROSS_LIMIT) -> list[dict[str, Any]]:
    """Drop flagged rows from the SQL cross-station result, keep the first `limit`."""
    return [t for t in cross_tracks if song_key(t) not in flags][:limit]


# ── Headline numbers from the mirror (were full-table SQL every cycle) ──
# Until 2026-11-28 these ran in Postgres on every ~2 min publish: the
# cross-station GROUP BY alone took ~6 s per call over 295k rows, and together
# they kept the database busy enough that it stalled and publishes failed
# (track_flags reads and 300 s timeouts). The mirror holds the same rows (see
# MIRROR_RECONCILE_HOURS), so each function below reproduces its SQL exactly.

def stats_from_tracks(tracks: list[dict[str, Any]]) -> dict[str, Any]:
    """Same as SupabaseDB.get_stats() (no station filter)."""
    artists: set[str] = set()
    songs: set[str] = set()
    first = last = None
    for t in tracks:
        a, ti, ts = t.get("artist"), t.get("title"), t.get("recognized_at")
        if a is not None:
            artists.add(a.lower())
            if ti is not None:
                songs.add(a.lower() + "|" + ti.lower())
        if ts:
            first = ts if first is None or ts < first else first
            last = ts if last is None or ts > last else last
    return {
        "total_tracks": len(tracks),
        "unique_tracks": len(songs),
        "unique_artists": len(artists),
        "first_track_at": first,
        "last_track_at": last,
    }


def count_by_date_from_tracks(tracks: list[dict[str, Any]], now: datetime,
                              days: int = 45) -> list[dict[str, Any]]:
    """Same as SupabaseDB.get_track_count_by_date(): UTC date, last N days."""
    cutoff = now - timedelta(days=days)
    counts: dict[str, int] = defaultdict(int)
    for t in tracks:
        dt = t.get("_dt") or parse_utc(t.get("recognized_at") or "")
        if dt is not None and dt >= cutoff:
            counts[dt.strftime("%Y-%m-%d")] += 1
    return [{"date": d, "count": counts[d]} for d in sorted(counts)]


def current_from_tracks(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Same as SupabaseDB.get_all_current_tracks(): max id per station,
    ordered by station id."""
    best: dict[Any, dict[str, Any]] = {}
    for t in tracks:
        sid = t.get("station_id")
        if sid is None or t.get("id") is None:
            continue
        if sid not in best or t["id"] > best[sid]["id"]:
            best[sid] = t
    return [dict(best[sid]) for sid in sorted(best)]


def cross_station_from_tracks(tracks: list[dict[str, Any]], stations: list[dict[str, Any]],
                              min_stations: int = 2, limit: int = 30) -> list[dict[str, Any]]:
    """Same as SupabaseDB.get_cross_station_tracks(): grouped on the exact
    (artist, title, text), songs heard on >= min_stations stations, ranked by
    station count then plays. Ties break on (artist, title, text) so the file
    does not reshuffle between cycles (the SQL order was arbitrary there)."""
    by_id = {s["id"]: s for s in stations}
    groups: dict[tuple, dict[str, Any]] = {}
    for t in tracks:
        key = (t.get("artist"), t.get("title"), t.get("text"))
        g = groups.get(key)
        ts = t.get("recognized_at")
        if g is None:
            g = groups[key] = {"ids": set(), "plays": 0, "first": ts, "last": ts}
        g["ids"].add(t.get("station_id"))
        g["plays"] += 1
        if ts and (g["first"] is None or ts < g["first"]):
            g["first"] = ts
        if ts and (g["last"] is None or ts > g["last"]):
            g["last"] = ts
    rows = []
    for (artist, title, text), g in groups.items():
        if len(g["ids"]) < min_stations:
            continue
        st = [by_id[i] for i in g["ids"] if i in by_id]
        rows.append({
            "artist": artist, "title": title, "text": text,
            "station_count": len(g["ids"]),
            "station_names": ", ".join(sorted(s["name"] for s in st)),
            "station_slugs": ", ".join(sorted(s["slug"] for s in st)),
            "total_plays": g["plays"],
            "first_seen": g["first"], "last_seen": g["last"],
        })
    rows.sort(key=lambda r: (-r["station_count"], -r["total_plays"],
                             r["artist"] or "", r["title"] or "", r["text"] or ""))
    return rows[:limit]


def build_jingles(flagged_tracks: list[dict[str, Any]], flags: dict[str, dict[str, Any]],
                  now: datetime) -> dict[str, Any]:
    """jingles.json: every flagged song_key with its play counts (see contract.md).

    `stations` is the all-time per-station play count (sums to plays_total).
    A flag whose song never played still appears, with zero plays.
    """
    week_ago = now - timedelta(days=7)
    acc: dict[str, dict[str, Any]] = {}
    for key, f in flags.items():
        acc[key] = {
            "song_key": key, "artist": f["artist"], "title": f["title"],
            "kind": f["kind"], "note": f.get("note"),
            "plays_total": 0, "plays_7d": 0, "stations": defaultdict(int),
            "first_seen": None, "last_seen": None, "song_image": None,
            "_last_img_dt": None,
        }
    for t in flagged_tracks:
        e = acc.get(song_key(t))
        if e is None:
            continue
        e["plays_total"] += 1
        if t["_dt"] >= week_ago:
            e["plays_7d"] += 1
        e["stations"][t["station_slug"]] += 1
        ts = t["recognized_at"]
        if e["first_seen"] is None or ts < e["first_seen"]:
            e["first_seen"] = ts
        if e["last_seen"] is None or ts > e["last_seen"]:
            e["last_seen"] = ts
        if t.get("song_image") and (e["_last_img_dt"] is None or t["_dt"] > e["_last_img_dt"]):
            e["song_image"] = t["song_image"]
            e["_last_img_dt"] = t["_dt"]
    out = []
    for e in acc.values():
        e.pop("_last_img_dt")
        e["stations"] = dict(sorted(e["stations"].items(), key=lambda kv: -kv[1]))
        out.append(e)
    out.sort(key=lambda e: (-e["plays_7d"], -e["plays_total"], e["song_key"]))
    return {"generated_at": now_iso(), "count": len(out), "tracks": out}


# Airtime evidence for the "How we calculated this" panel. Same definition and
# constants as scripts/jingle_detector.py (imported, not copied), so the page
# shows exactly the numbers the detector ranked on.
GAP_HIST_EDGES = [0, 1, 1.5, 2, 2.5, 3, 3.5, 4, 5, 6, 8]  # minutes; last bin is >= 8


def _detector_constants() -> dict[str, float]:
    from jingle_detector import (DEFAULT_DAYS, DEFAULT_MAX_MEDIAN,
                                 DEFAULT_MIN_PLAYS, SHORT_GAP_MIN)
    return {"days": DEFAULT_DAYS, "max_median": DEFAULT_MAX_MEDIAN,
            "min_plays": DEFAULT_MIN_PLAYS, "short_gap": SHORT_GAP_MIN}


def airtime_gaps(tracks: list[dict[str, Any]], since: datetime
                 ) -> list[tuple[str, datetime, float | None]]:
    """(song_key, start, gap_minutes) per airing, mirroring jingle_detector._GAPS_CTE.

    Per station, ordered by (recognized_at, key): consecutive recognitions of
    the same song collapse into one airing; gap = minutes until the next
    airing on that station (None for the station's last airing).
    """
    by_station: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for t in tracks:
        if t["_dt"] >= since:
            by_station[t["station_slug"]].append((t["_dt"], song_key(t)))
    out: list[tuple[str, datetime, float | None]] = []
    for rows in by_station.values():
        rows.sort()
        runs: list[tuple[datetime, str]] = []
        prev_k = None
        for dt, k in rows:
            if k != prev_k:
                runs.append((dt, k))
            prev_k = k
        for i, (dt, k) in enumerate(runs):
            gap = (runs[i + 1][0] - dt).total_seconds() / 60.0 if i + 1 < len(runs) else None
            out.append((k, dt, gap))
    return out


def _gap_hist(gaps: list[float]) -> list[int]:
    """Counts per GAP_HIST_EDGES bin: bin i is [edge_i, edge_i+1), last is >= 8."""
    counts = [0] * len(GAP_HIST_EDGES)
    for g in gaps:
        i = len(GAP_HIST_EDGES) - 1
        while i > 0 and g < GAP_HIST_EDGES[i]:
            i -= 1
        counts[i] += 1
    return counts


def build_airtime_evidence(tracks: list[dict[str, Any]], flags: dict[str, dict[str, Any]],
                           now: datetime) -> dict[str, Any]:
    """{"method": {...}, "evidence": {song_key: {...}}} for jingles.json."""
    c = _detector_constants()
    days = c["days"]
    airings = airtime_gaps(tracks, now - timedelta(days=days))
    all_gaps = [g for _, _, g in airings if g is not None]
    baseline = statistics.median(all_gaps) if all_gaps else None
    per_key: dict[str, dict[str, Any]] = {
        k: {"airings": 0, "gaps": [], "hours": [0] * 24} for k in flags}
    for k, dt, g in airings:
        e = per_key.get(k)
        if e is None:
            continue
        e["airings"] += 1
        e["hours"][dt.astimezone(IL_TZ).hour] += 1
        if g is not None:
            e["gaps"].append(g)
    evidence: dict[str, Any] = {}
    flagged_gaps: list[float] = []
    for k, e in per_key.items():
        gaps = e["gaps"]
        flagged_gaps.extend(gaps)
        med = statistics.median(gaps) if gaps else None
        per_day = e["airings"] / days
        evidence[k] = {
            "airings": e["airings"],
            "median_gap_min": round(med, 2) if med is not None else None,
            "short_share": round(sum(g <= c["short_gap"] for g in gaps) / len(gaps), 3) if gaps else None,
            "long_share": round(sum(g >= 3 for g in gaps) / len(gaps), 3) if gaps else None,
            "per_day": round(per_day, 2),
            "score": round(per_day * max(0.0, 1 - med / baseline), 2)
                     if (med is not None and baseline) else None,
            "hours": e["hours"],
        }
    method = {
        "window_days": days,
        "baseline_median_min": round(baseline, 2) if baseline is not None else None,
        "short_gap_min": c["short_gap"],
        "max_median_min": c["max_median"],
        "min_plays": c["min_plays"],
        "total_airings": len(airings),
        "gap_hist_edges": GAP_HIST_EDGES,
        "gap_hist_all": _gap_hist(all_gaps),
        "gap_hist_flagged": _gap_hist(flagged_gaps),
    }
    return {"method": method, "evidence": evidence}


def with_evidence(jingles: dict[str, Any], tracks: list[dict[str, Any]],
                  flags: dict[str, dict[str, Any]], now: datetime) -> dict[str, Any]:
    """jingles payload + top-level `method` + per-track `evidence` (additive)."""
    ev = build_airtime_evidence(tracks, flags, now)
    out = dict(jingles)
    out["method"] = ev["method"]
    out["tracks"] = [dict(t, evidence=ev["evidence"].get(t["song_key"])) for t in jingles["tracks"]]
    return out


def build_flag_stats(jingles: dict[str, Any]) -> dict[str, Any]:
    """stats.flags block, derived from the jingles.json payload."""
    by_kind = {k: 0 for k in FLAG_KINDS}
    for e in jingles["tracks"]:
        by_kind[e["kind"]] = by_kind.get(e["kind"], 0) + 1
    return {
        "count": jingles["count"],
        "by_kind": by_kind,
        "flagged_plays_7d": sum(e["plays_7d"] for e in jingles["tracks"]),
    }


def flags_changed(output_dir: Path, flags: dict[str, dict[str, Any]]) -> bool:
    """True when the flag set (keys + kinds) differs from the last jingles.json.

    The slow aggregates are rebuilt only every 5 min / 24 h. Without this, a
    freshly flagged jingle would stay in clusters.json and transition_map.json
    for up to a day. A change in the flag set bypasses those gates once.
    """
    path = output_dir / "jingles.json"
    current = {k: f["kind"] for k, f in flags.items()}
    try:
        prev = json.loads(path.read_text("utf-8"))
        previous = {e["song_key"]: e["kind"] for e in prev.get("tracks", [])}
    except (OSError, ValueError, KeyError, TypeError):
        return True
    return previous != current


def build_top(tracks: list[dict[str, Any]], now: datetime,
              first_seen_map: dict[str, str] | None = None) -> dict[str, Any]:
    """Top artists/songs per window with previous-window counts for trend arrows.

    When first_seen_map is provided, each song/artist entry also gets
    'first_seen' and 'is_new' fields for the "חדש" badge (new = discovered
    within last 7 days).
    """
    windows: dict[str, Any] = {}
    for name, hours in TOP_WINDOWS:
        if hours is None:
            cur = tracks
            prev: list[dict[str, Any]] = []
        else:
            cutoff = now - timedelta(hours=hours)
            prev_cutoff = now - timedelta(hours=2 * hours)
            cur = [t for t in tracks if t["_dt"] >= cutoff]
            prev = [t for t in tracks if prev_cutoff <= t["_dt"] < cutoff]

        def tally(items: list[dict[str, Any]], by_song: bool) -> dict[str, dict[str, Any]]:
            acc: dict[str, dict[str, Any]] = {}
            for t in items:
                key = song_key(t) if by_song else (t["artist"] or "").lower()
                e = acc.setdefault(key, {
                    "artist": t["artist"], "count": 0, "stations": defaultdict(int),
                    **({"title": t["title"]} if by_song else {}),
                })
                e["count"] += 1
                e["stations"][t["station_slug"]] += 1
            return acc

        cur_a, prev_a = tally(cur, False), tally(prev, False)
        cur_s, prev_s = tally(cur, True), tally(prev, True)

        def finalize(cur_map, prev_map):
            out = []
            seven_days_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")
            for key, e in sorted(cur_map.items(), key=lambda kv: -kv[1]["count"])[:TOP_LIMIT]:
                e["stations"] = dict(e["stations"])
                e["prev"] = prev_map.get(key, {}).get("count", 0)
                if first_seen_map:
                    e["first_seen"] = first_seen_map.get(key, "unknown")
                    e["is_new"] = e["first_seen"] >= seven_days_ago if e["first_seen"] != "unknown" else False
                out.append(e)
            return out

        windows[name] = {
            "artists": finalize(cur_a, prev_a),
            "songs": finalize(cur_s, prev_s),
            "total_plays": len(cur),
        }
    return windows


SONG_INDEX_DAYS = 30


def build_song_index(tracks: list[dict[str, Any]], now: datetime, slugs: list[str],
                     days: int = SONG_INDEX_DAYS) -> dict[str, Any]:
    """songs.json: per-song play counts so the page can answer "how many
    times was this played today / this week, and where?" exactly.

    History search only sees what the browser already downloaded, so it
    undercounts; top.json keeps only the top 50. This index covers every
    song played in the last `days` Israel calendar days (bounded size):

      days      ["YYYY-MM-DD", ...] oldest first, last = today (Israel)
      stations  slugs; cells refer to them by index
      songs     [artist, title, total_plays, last_unix_s, last_station_i,
                 [day_i, station_i, n, ...],           window cells
                 [station_i, total_n, last_unix_s, ...], per station, all time
                 [station_i, unix_s, ...]]             today's plays, oldest first
                ordered by plays in the window, most first

    The per-station parts let the page answer for the station a song was
    tapped on ("played 4 times today on 88FM, at 08:12 ...").

    Spelling variants are one song (song_key) shown with the newest spelling.
    total_plays counts every play in `tracks` (all time); cells only the window.
    """
    today = now.astimezone(IL_TZ).date()
    day_list = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    day_i = {d: i for i, d in enumerate(day_list)}
    st_i = {s: i for i, s in enumerate(slugs)}
    acc: dict[str, dict[str, Any]] = {}
    for t in tracks:
        e = acc.get(song_key(t))
        if e is None:
            e = acc[song_key(t)] = {"t": t, "n": 0, "w": 0, "cells": defaultdict(int),
                                    "st": {}, "today": []}
        e["n"] += 1
        if t["_dt"] > e["t"]["_dt"]:
            e["t"] = t
        si = st_i.get(t["station_slug"])
        unix = int(t["_dt"].timestamp())
        if si is not None:
            n, last = e["st"].get(si, (0, 0))
            e["st"][si] = (n + 1, max(last, unix))
        di = day_i.get(t["_il"].date().isoformat())
        if di is None:
            continue
        e["w"] += 1
        if si is not None:
            e["cells"][(di, si)] += 1
            if di == len(day_list) - 1:
                e["today"].append((unix, si))
    songs = []
    for e in sorted((e for e in acc.values() if e["w"]),
                    key=lambda e: (-e["w"], song_key(e["t"]))):
        last = e["t"]
        flat: list[int] = []
        for (di, si), n in sorted(e["cells"].items()):
            flat += [di, si, n]
        per_st: list[int] = []
        for si, (n, lu) in sorted(e["st"].items()):
            per_st += [si, n, lu]
        today_t: list[int] = []
        for unix, si in sorted(e["today"]):
            today_t += [si, unix]
        songs.append([last["artist"], last["title"], e["n"], int(last["_dt"].timestamp()),
                      st_i.get(last["station_slug"]), flat, per_st, today_t])
    return {"days": day_list, "stations": list(slugs), "tz": "Asia/Jerusalem", "songs": songs}


def build_heatmap(tracks: list[dict[str, Any]], slugs: list[str], now: datetime) -> dict[str, Any]:
    # Use naive Israel-time for comparison so that day boundaries align with
    # Asia/Jerusalem midnight rather than UTC midnight. Both _dt and now come
    # in as UTC-aware; converting both to naive IL keeps the "last N days"
    # window equivalent while making the hour-of-day aggregation consistent
    # with the IL-based _il field.
    now_naive = now.astimezone(IL_TZ).replace(tzinfo=None)
    station_cutoff = now_naive - timedelta(days=HEATMAP_STATION_DAYS)
    dow_cutoff = now_naive - timedelta(days=HEATMAP_DOW_DAYS)

    station_hour = {s: [0] * 24 for s in slugs}
    dow_hour = [[0] * 24 for _ in range(7)]  # 0 = Sunday (Israeli week)

    for t in tracks:
        il = t["_il"]
        _dt_naive = t["_dt"].astimezone(IL_TZ).replace(tzinfo=None)
        if _dt_naive >= station_cutoff and t["station_slug"] in station_hour:
            station_hour[t["station_slug"]][il.hour] += 1
        if _dt_naive >= dow_cutoff:
            dow_hour[(il.weekday() + 1) % 7][il.hour] += 1

    return {
        "tz": "Asia/Jerusalem",
        "station_hour": {"days": HEATMAP_STATION_DAYS, "matrix": station_hour},
        "dow_hour": {"days": HEATMAP_DOW_DAYS, "matrix": dow_hour,
                     "day_order": "sunday_first"},
    }


def build_non_music(db: SupabaseDB, slugs: list[str], now: datetime) -> dict[str, Any] | None:
    """Minutes of talk/commercials/unrecognized audio per station per IL hour (7d).
    Returns None when the non-music agent hasn't logged anything yet."""
    intervals = db.get_non_music_intervals(days=HEATMAP_STATION_DAYS)
    if not intervals:
        return None
    station_hour = {s: [0.0] * 24 for s in slugs}
    totals: dict[str, float] = {s: 0.0 for s in slugs}
    for iv in intervals:
        slug = iv["station_slug"]
        if slug not in station_hour:
            continue
        start = parse_utc(iv["started_at"])
        end = parse_utc(iv["ended_at"]) or now
        if not start or end <= start:
            continue
        # clip each interval into IL hour buckets
        cur = start
        while cur < end:
            il = cur.astimezone(IL_TZ)
            bucket_end = (il.replace(minute=0, second=0, microsecond=0)
                          + timedelta(hours=1)).astimezone(timezone.utc)
            seg_end = min(end, bucket_end)
            mins = (seg_end - cur).total_seconds() / 60
            station_hour[slug][il.hour] += mins
            totals[slug] += mins
            cur = seg_end
    return {
        "tz": "Asia/Jerusalem",
        "days": HEATMAP_STATION_DAYS,
        "station_hour_minutes": {s: [round(v / HEATMAP_STATION_DAYS, 1) for v in station_hour[s]] for s in slugs},
        "total_minutes": {s: round(v / HEATMAP_STATION_DAYS, 1) for s, v in totals.items()},
        "per_day": True,
    }


def build_song_clusters(tracks: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Community detection on song co-occurrence graph.

    Two songs co-occur if they:
    1. Play within 30 min on the same station (sequential programming)
    2. Play at the same time on different stations (simultaneous)

    Uses Louvain community detection to find natural song clusters.
    Bridge edges (connecting different communities) and bridge nodes
    (connecting to multiple communities) are identified so the frontend
    can highlight cross-cluster connections.
    """
    from collections import defaultdict
    import networkx as nx
    import community as community_louvain

    cutoff = now - timedelta(hours=CLUSTER_HOURS)
    recent = [t for t in tracks if t["_dt"] >= cutoff]

    # Group by station, sort by time
    by_station: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in recent:
        by_station[t["station_slug"]].append(t)
    for slug in by_station:
        by_station[slug].sort(key=lambda x: x["_dt"])

    # Build song registry and co-occurrence counts
    song_to_idx: dict[str, int] = {}
    songs: list[dict[str, Any]] = []
    def get_or_create(t):
        key = song_key(t)
        if key not in song_to_idx:
            song_to_idx[key] = len(songs)
            songs.append({"key": key, "artist": t["artist"], "title": t["title"],
                          "plays": 0, "stations": defaultdict(int)})
        return song_to_idx[key]

    # Register all songs, counting plays per station
    for slug, st in by_station.items():
        for t in st:
            idx = get_or_create(t)
            songs[idx]["plays"] += 1
            songs[idx]["stations"][slug] += 1

    # Count co-occurrences (sparse)
    cooccur: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))

    # 1. Same-station sequential: window of 30 min
    SAME_WIN = 30
    for slug, st in by_station.items():
        for i in range(len(st)):
            idx_i = get_or_create(st[i])
            t_i = st[i]["_dt"]
            for j in range(i + 1, min(i + 20, len(st))):
                dt = (st[j]["_dt"] - t_i).total_seconds() / 60
                if dt > SAME_WIN:
                    break
                idx_j = get_or_create(st[j])
                cooccur[idx_i][idx_j] += 1
                cooccur[idx_j][idx_i] += 1

    # 2. Cross-station simultaneous: 5-min buckets
    CROSS_WIN = 5
    bucketed: dict[str, list[int]] = defaultdict(list)
    for t in recent:
        key = t["_il"].strftime("%Y-%m-%dT%H") + "_" + str(t["_il"].minute // CROSS_WIN)
        bucketed[key].append(get_or_create(t))
    for bucket, idxs in bucketed.items():
        if len(idxs) < 2:
            continue
        for i in range(len(idxs)):
            for j in range(i + 1, len(idxs)):
                cooccur[idxs[i]][idxs[j]] += 1
                cooccur[idxs[j]][idxs[i]] += 1

    # Filter to songs with >= 2 plays
    min_plays = 2
    filtered_orig = [(i, s) for i, s in enumerate(songs) if s["plays"] >= min_plays]
    if len(filtered_orig) < 5:
        return {"communities": [], "songs": [], "edges": [],
                "ready": False, "total_songs": len(songs)}

    # Build networkx graph for community detection using ALL co-occurrence
    # weights. Louvain naturally handles weak vs strong edges via weighting.
    MIN_COMMUNITY_WEIGHT = 2  # minimum weight for an edge to count as "bridge"
    G = nx.Graph()
    for orig_i, s in filtered_orig:
        G.add_node(orig_i)
    for orig_i, s in filtered_orig:
        for other_j, _ in filtered_orig:
            if orig_i >= other_j:
                continue
            c = cooccur[orig_i].get(other_j, 0)
            if c > 0:
                G.add_edge(orig_i, other_j, weight=c)

    # Louvain with weighted graph
    if G.number_of_nodes() > 1 and G.number_of_edges() > 0:
        partition = community_louvain.best_partition(G, weight="weight")
    else:
        partition = {oi: 0 for oi, _ in filtered_orig}

    misc_cid = None

    # Map community id -> list of song indices
    community_songs: dict[int, list[int]] = defaultdict(list)
    for orig_i, _ in filtered_orig:
        community_songs[partition[orig_i]].append(orig_i)

    # Label communities by dominant station
    def primary_station(s):
        sts = s["stations"]
        return max(sts, key=sts.get)

    def station_count(s):
        return len(s["stations"])

    community_info: dict[int, dict[str, Any]] = {}
    for cid, members in community_songs.items():
        station_plays: dict[str, int] = defaultdict(int)
        cross_count = 0
        for oi in members:
            for slug, cnt in songs[oi]["stations"].items():
                station_plays[slug] += cnt
            if station_count(songs[oi]) > 1:
                cross_count += 1
        dominant = max(station_plays, key=station_plays.get) if station_plays else "unknown"
        cross_pct = round(cross_count / len(members) * 100) if members else 0
        community_info[cid] = {
            "id": cid,
            "label": dominant,
            "size": len(members),
            "dominant_station": dominant,
            "cross_pct": cross_pct,
        }

    # Build flat result with community assignments
    sort_key = {orig_i: idx for idx, (orig_i, _) in enumerate(filtered_orig)}
    sorted_orig = sorted((oi for oi, _ in filtered_orig),
                         key=lambda oi: -songs[oi]["plays"])
    orig_to_result: dict[int, int] = {}  # original idx -> result idx
    result_songs: list[dict[str, Any]] = []
    for ri, orig_i in enumerate(sorted_orig):
        s = songs[orig_i]
        cid = partition[orig_i]
        # Top co-occurring neighbors
        neighbors = sorted([
            (cooccur[orig_i].get(oj, 0), songs[oj])
            for oj, _ in filtered_orig if oj != orig_i and cooccur[orig_i].get(oj, 0) > 0
        ], key=lambda x: -x[0])
        top = [{"artist": ns["artist"], "title": ns["title"], "count": c}
               for c, ns in neighbors[:8] if c > 0]

        # Bridge detection: does this node strongly connect to other communities?
        # Only count connections with weight >= MIN_COMMUNITY_WEIGHT.
        bridge_to: set[int] = set()
        for oj, _ in filtered_orig:
            if oj == orig_i:
                continue
            c = cooccur[orig_i].get(oj, 0)
            if c >= MIN_COMMUNITY_WEIGHT and partition[oj] != cid:
                bridge_to.add(partition[oj])

        is_bridge = len(bridge_to) > 0

        orig_to_result[orig_i] = ri
        result_songs.append({
            "artist": s["artist"],
            "title": s["title"],
            "plays": s["plays"],
            "stations": dict(s["stations"]),
            "primary_station": primary_station(s),
            "community": cid,
            "is_bridge": is_bridge,
            "bridge_communities": sorted(bridge_to),
            "top": top,
        })

    # Build edges with numeric indices and bridge flag.
    # An edge is a "bridge" only if its communities differ AND it has
    # at least 2 co-occurrences (strong enough to be meaningful).
    edges: list[list] = []
    seen_edges: set[tuple[int, int]] = set()
    for orig_i, s in filtered_orig:
        ri = orig_to_result[orig_i]
        for oj, _ in filtered_orig:
            if orig_i >= oj:
                continue
            pair = (orig_i, oj)
            if pair in seen_edges:
                continue
            seen_edges.add(pair)
            c = cooccur[orig_i].get(oj, 0)
            if c > 0:
                rj = orig_to_result[oj]
                bridges = partition.get(orig_i, 0) != partition.get(oj, 0) and c >= 2
                # [source_idx, target_idx, count, is_bridge]
                edges.append([ri, rj, c, bridges])

    # Sort edges: strongest first
    edges.sort(key=lambda e: -e[2])

    # Build communities output (sorted by size desc)
    sorted_communities = sorted(community_info.values(),
                                key=lambda c: -c["size"])

    return {
        "communities": sorted_communities,
        "songs": result_songs,
        "edges": edges,
        "ready": True,
        "total_songs": len(result_songs),
        "window_hours": CLUSTER_HOURS,
    }


def build_trends(tracks: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    # first-seen date (IL) per song across the whole dataset, for discovery rate
    first_seen: dict[str, str] = {}
    for t in sorted(tracks, key=lambda x: x["_dt"]):
        first_seen.setdefault(song_key(t), t["_il"].strftime("%Y-%m-%d"))

    daily: dict[str, dict[str, Any]] = {}
    cutoff = now - timedelta(days=TRENDS_DAYS)
    for t in tracks:
        if t["_dt"] < cutoff:
            continue
        date = t["_il"].strftime("%Y-%m-%d")
        d = daily.setdefault(date, {"date": date, "total": 0,
                                    "stations": defaultdict(int), "songs": set(), "new_songs": 0})
        d["total"] += 1
        d["stations"][t["station_slug"]] += 1
        key = song_key(t)
        if key not in d["songs"]:
            d["songs"].add(key)
            if first_seen.get(key) == date:
                d["new_songs"] += 1

    daily_out = []
    for date in sorted(daily):
        d = daily[date]
        daily_out.append({
            "date": date, "total": d["total"], "stations": dict(d["stations"]),
            "unique_songs": len(d["songs"]), "new_songs": d["new_songs"],
        })

    # rising artists: last 7d vs the 7d before
    week_ago = now - timedelta(days=7)
    two_weeks_ago = now - timedelta(days=14)
    cur_counts: dict[str, dict[str, Any]] = {}
    prev_counts: dict[str, int] = defaultdict(int)
    for t in tracks:
        key = (t["artist"] or "").lower()
        if t["_dt"] >= week_ago:
            e = cur_counts.setdefault(key, {"artist": t["artist"], "count": 0})
            e["count"] += 1
        elif t["_dt"] >= two_weeks_ago:
            prev_counts[key] += 1

    rising = []
    for key, e in cur_counts.items():
        if e["count"] < RISING_MIN_PLAYS:
            continue
        prev = prev_counts.get(key, 0)
        rising.append({"artist": e["artist"], "count": e["count"], "prev": prev,
                       "delta": e["count"] - prev})
    rising.sort(key=lambda r: (-r["delta"], -r["count"]))

    return {"days": TRENDS_DAYS, "daily": daily_out, "rising_artists": rising[:15]}


# ── Tempo / key profile (deep tab, song_mode) ───────────────────────────
# librosa BPM sits on a coarse tempo grid and the key estimate flips between
# plays of the same recording (~60% agreement), so a per-play average is noise.
# Each song gets ONE tempo and ONE key (the mode across its plays in the
# window); station stats are then counted over plays using the song's value.
PROFILE_WINDOW_DAYS = 30
PROFILE_MIN_PLAYS = 3
PROFILE_LOW_DATA_PLAYS = 50
PROFILE_BPM_TOLERANCE = 4
PROFILE_BANDS = {"slow": [0, 100], "mid": [100, 130], "fast": [130, 1000]}
PROFILE_TOP_KEYS = 3
DAYPARTS = ("morning", "afternoon", "evening", "night")


def daypart_of(il_hour: int) -> str:
    """Asia/Jerusalem hour -> morning 06-11, afternoon 12-17, evening 18-23, night 00-05."""
    if 6 <= il_hour <= 11:
        return "morning"
    if 12 <= il_hour <= 17:
        return "afternoon"
    if 18 <= il_hour <= 23:
        return "evening"
    return "night"


def _modes(values: list[Any]) -> list[Any]:
    """Every value that shares the top count, sorted."""
    counts: dict[Any, int] = defaultdict(int)
    for v in values:
        counts[v] += 1
    top = max(counts.values())
    return sorted(v for v, c in counts.items() if c == top)


def _mode_bpm(values: list[float]) -> float:
    """Modal BPM; a tie takes the median of the tied values (Bar, 2026-11-11).

    Picking the smallest tied value biased the median BPM card, which then
    flipped between grid values (117 / 125) from one cycle to the next.
    """
    return float(np.median(_modes(values)))


def _mode_key(values: list[str]) -> str | None:
    """Modal key, or None when two keys tie: a tied song is left out of the
    key stats rather than assigned an arbitrary key (Bar, 2026-11-11)."""
    m = _modes(values)
    return m[0] if len(m) == 1 else None


def _pct(part: int, whole: int) -> int | None:
    return round(100 * part / whole) if whole else None


def _largest_remainder(counts: dict[str, int]) -> dict[str, int]:
    """Integer percents of counts that sum to exactly 100 (all zero if empty)."""
    total = sum(counts.values())
    if not total:
        return {k: 0 for k in counts}
    raw = {k: 100 * v / total for k, v in counts.items()}
    out = {k: int(math.floor(r)) for k, r in raw.items()}
    short = 100 - sum(out.values())
    for k in sorted(raw, key=lambda k: -(raw[k] - out[k]))[:short]:
        out[k] += 1
    return out


def _band_of(bpm: float) -> str:
    for name, (lo, hi) in PROFILE_BANDS.items():
        if lo <= bpm < hi:
            return name
    return "fast"


def _profile_of(plays: list[tuple[dict[str, Any], float, str]]) -> dict[str, Any]:
    """<PROFILE> (see .scratch/deep-redesign/contract.md) over (track, song_bpm, song_key) plays."""
    n = len(plays)
    songs = len({song_key(t) for t, _, _ in plays})
    bands = {b: 0 for b in PROFILE_BANDS}
    for _, bpm, _ in plays:
        bands[_band_of(bpm)] += 1
    # Key stats count only plays whose song has a single modal key (ties are None).
    keyed = [k for _, _, k in plays if k is not None]
    nk = len(keyed)
    minor = sum(1 for k in keyed if "minor" in k.lower())
    minor_pct = _pct(minor, nk)
    key_counts: dict[str, int] = defaultdict(int)
    for k in keyed:
        key_counts[k] += 1
    top_keys = sorted(key_counts.items(), key=lambda x: (-x[1], x[0]))[:PROFILE_TOP_KEYS]

    by_part: dict[str, list[tuple[dict[str, Any], float, str]]] = defaultdict(list)
    for p in plays:
        by_part[daypart_of(p[0]["_il"].hour)].append(p)
    dayparts: dict[str, Any] = {}
    for part in DAYPARTS:
        pp = by_part.get(part, [])
        m = len(pp)
        dayparts[part] = {
            "plays": m,
            "median_bpm": round(float(np.median([b for _, b, _ in pp]))) if m else None,
            "fast_pct": _pct(sum(1 for _, b, _ in pp if _band_of(b) == "fast"), m),
            "slow_pct": _pct(sum(1 for _, b, _ in pp if _band_of(b) == "slow"), m),
            "minor_pct": _pct(sum(1 for _, _, k in pp if k is not None and "minor" in k.lower()),
                              sum(1 for _, _, k in pp if k is not None)),
        }

    return {
        "plays": n,
        "songs": songs,
        "low_data": n < PROFILE_LOW_DATA_PLAYS,
        "median_bpm": round(float(np.median([b for _, b, _ in plays]))) if n else None,
        "tempo": _largest_remainder(bands),
        "minor_pct": minor_pct,
        "major_pct": (100 - minor_pct) if minor_pct is not None else None,
        "top_keys": [{"key": k, "pct": _pct(c, nk)} for k, c in top_keys],
        "dayparts": dayparts,
    }


def build_tempo_key_profile(tracks: list[dict[str, Any]], slugs: list[str],
                            now: datetime) -> dict[str, Any]:
    """bpm_key.json `profile`: per-song modal tempo/key, then per-station stats over plays.

    `tracks` are music tracks (flagged rows already removed by the caller),
    annotated with `_dt` (UTC) and `_il` (Asia/Jerusalem). A song counts only
    if at least PROFILE_MIN_PLAYS of its in-window plays carry a BPM AND at
    least that many carry a key; every in-window play of such a song is then
    counted with the song's modal values.
    """
    cutoff = now - timedelta(days=PROFILE_WINDOW_DAYS)
    window = [t for t in tracks if t["_dt"] >= cutoff]

    by_song: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in window:
        by_song[song_key(t)].append(t)

    plays: list[tuple[dict[str, Any], float, str]] = []
    bpm_seen = bpm_agree = key_seen = key_agree = 0
    for st in by_song.values():
        bpms = [float(t["bpm"]) for t in st if t.get("bpm") is not None]
        keys = [t["musical_key"] for t in st if t.get("musical_key")]
        if len(bpms) < PROFILE_MIN_PLAYS or len(keys) < PROFILE_MIN_PLAYS:
            continue
        song_bpm, song_k = _mode_bpm(bpms), _mode_key(keys)
        bpm_seen += len(bpms)
        bpm_agree += sum(1 for b in bpms if abs(b - song_bpm) <= PROFILE_BPM_TOLERANCE)
        if song_k is not None:
            key_seen += len(keys)
            key_agree += sum(1 for k in keys if k == song_k)
        plays.extend((t, song_bpm, song_k) for t in st)

    by_station: dict[str, list[tuple[dict[str, Any], float, str]]] = defaultdict(list)
    for p in plays:
        by_station[p[0]["station_slug"]].append(p)

    return {
        "method": "song_mode",
        "window_days": PROFILE_WINDOW_DAYS,
        "min_plays_per_song": PROFILE_MIN_PLAYS,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bands": PROFILE_BANDS,
        "quality": {
            "songs_used": len({song_key(t) for t, _, _ in plays}),
            "plays_used": len(plays),
            "key_agreement_pct": _pct(key_agree, key_seen),
            "bpm_agreement_pct": _pct(bpm_agree, bpm_seen),
        },
        "all": _profile_of(plays),
        "stations": {slug: _profile_of(by_station.get(slug, [])) for slug in slugs},
    }


def build_bpm_key(tracks: list[dict[str, Any]],
                   slugs: list[str]) -> dict[str, Any]:
    """Build BPM and musical-key aggregates with real-time 15-min granularity.

    Realtime data uses the last 48 hours bucketed into 15-minute intervals.
    Also retains all-time BPM statistics and key distribution per station,
    plus cross-station BPM-by-key and BPM-by-hour aggregates.

    Only considers tracks where bpm IS NOT NULL.
    """
    # Filter to tracks with BPM data
    with_bpm = [t for t in tracks if t.get("bpm") is not None]
    if not with_bpm:
        return {"stations": {}, "cross_station": {}, "lookback": {}, "global": {},
                "profile": build_tempo_key_profile(tracks, slugs, datetime.now(timezone.utc))}

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=BPM_LOOKBACK_HOURS)
    recent_bpm = [t for t in with_bpm if t["_dt"] >= cutoff]

    # ── Generate all 15-min slots for the full 48h period ──────────────
    total_slots = BPM_LOOKBACK_HOURS * 60 // BPM_BUCKET_MINUTES  # 192
    # Round now DOWN to nearest bucket boundary so slots align with bucket keys
    bucket_now = now.replace(
        minute=(now.minute // BPM_BUCKET_MINUTES) * BPM_BUCKET_MINUTES,
        second=0, microsecond=0,
    )
    all_slots: list[str] = []
    for i in range(total_slots):
        slot_time = bucket_now - timedelta(minutes=i * BPM_BUCKET_MINUTES)
        all_slots.append(slot_time.strftime("%H:%M"))
    all_slots.reverse()  # chronological
    slot_index: dict[str, int] = {s: i for i, s in enumerate(all_slots)}

    # ── Key labels sorted by circle of fifths ──────────────────────────
    key_labels = [
        "C", "G", "D", "A", "E", "B", "F#", "C#", "Ab", "Eb", "Bb", "F",
        "Cm", "Gm", "Dm", "Am", "Em", "Bm", "F#m", "C#m",
        "Fm", "Abm", "Ebm", "Bbm",
    ]
    key_index_map: dict[str, int] = {k: i for i, k in enumerate(key_labels)}

    # Per-station grouping
    by_slug: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in with_bpm:
        by_slug[t["station_slug"]].append(t)

    stations_out: dict[str, Any] = {}
    for slug in slugs:
        st = by_slug.get(slug, [])
        if not st:
            continue

        bpm_vals = np.array([t["bpm"] for t in st if t["bpm"] is not None], dtype=float)
        if len(bpm_vals) == 0:
            continue

        # ── BPM stats (all-time, by_hour removed) ─────────────────────
        mean_bpm = float(np.mean(bpm_vals))
        median_bpm = float(np.median(bpm_vals))
        min_bpm = float(np.min(bpm_vals))
        max_bpm = float(np.max(bpm_vals))
        std_bpm = float(np.std(bpm_vals))

        # Histogram: 10-BPM bins from 60 to 200
        bins = list(range(60, 210, 10))
        hist_counts, _ = np.histogram(bpm_vals, bins=bins)
        histogram = [
            {"lo": int(bins[i]), "hi": int(bins[i + 1]), "count": int(hist_counts[i])}
            for i in range(len(hist_counts))
        ]

        # ── Key distribution (all-time, same as before) ───────────────
        keys: dict[str, int] = defaultdict(int)
        for t in st:
            k = t.get("musical_key")
            if k:
                keys[k] += 1
        keys_sorted = dict(sorted(keys.items(), key=lambda x: -x[1]))

        # ── BPM realtime: 15-min buckets (last 48h) ───────────────────
        st_recent = [t for t in st if t["_dt"] >= cutoff]
        # Pre-allocate arrays indexed by absolute slot offset (0..total_slots-1)
        bpm_slot_vals: list[list[float]] = [[] for _ in range(total_slots)]
        for t in st_recent:
            dt = t["_dt"]  # UTC
            minutes_ago = (bucket_now - dt).total_seconds() / 60.0
            slot_idx = int(minutes_ago // BPM_BUCKET_MINUTES)
            if 0 <= slot_idx < total_slots:
                bpm_slot_vals[slot_idx].append(t["bpm"])

        bpm_realtime_data: list[float | None] = []
        bpm_realtime_counts: list[int] = []
        for vals in bpm_slot_vals:
            if vals:
                bpm_realtime_data.append(round(float(np.mean(vals)), 1))
                bpm_realtime_counts.append(len(vals))
            else:
                bpm_realtime_data.append(None)
                bpm_realtime_counts.append(0)

        # ── Keys realtime: key × time heatmap matrix ──────────────────
        # Normalize database key names (e.g. "C major" → "C", "A minor" → "Am")
        def normalize_key(raw: str) -> str:
            r = raw.strip().replace("\u266d", "b").replace("\u266f", "#").replace("\u266e", "")
            # Handle "C major" → "C", "C minor" → "Cm"
            is_minor = "minor" in r.lower()
            r = r.lower().replace(" major", "").replace(" minor", "").strip()
            # Map alternative spellings
            aliases = {
                "c#": "c#", "f#": "f#",
                "db": "c#", "gb": "f#",
                "g#": "ab", "d#": "eb", "a#": "bb",
            }
            r = aliases.get(r, r)
            # Capitalize first letter
            r = r.capitalize() if r else ""
            if is_minor and r and not r.endswith("m"):
                r += "m"
            return r

        matrix: list[list[int]] = [[0] * total_slots for _ in range(len(key_labels))]
        for t in st_recent:
            k = t.get("musical_key")
            if k:
                nk = normalize_key(k)
                ki = key_index_map.get(nk)
                if ki is not None:
                    dt = t["_dt"]
                    minutes_ago = (bucket_now - dt).total_seconds() / 60.0
                    si = int(minutes_ago // BPM_BUCKET_MINUTES)
                    if 0 <= si < total_slots:
                        matrix[ki][si] += 1

        key_totals: dict[str, int] = {key_labels[ki]: sum(row) for ki, row in enumerate(matrix)}

        stations_out[slug] = {
            "bpm": {
                "mean": round(mean_bpm, 1),
                "median": round(median_bpm, 1),
                "min": round(min_bpm, 1),
                "max": round(max_bpm, 1),
                "std": round(std_bpm, 1),
                "count": len(bpm_vals),
                "histogram": histogram,
            },
            "bpm_realtime": {
                "lookback_hours": BPM_LOOKBACK_HOURS,
                "bucket_minutes": BPM_BUCKET_MINUTES,
                "slots": all_slots,
                "data": bpm_realtime_data,
                "counts": bpm_realtime_counts,
                "total_detections": sum(bpm_realtime_counts),
            },
            "keys": keys_sorted,
            "keys_realtime": {
                "lookback_hours": BPM_LOOKBACK_HOURS,
                "key_labels": key_labels,
                "slot_labels": all_slots,
                "matrix": matrix,
                "totals": key_totals,
            },
        }

    # ── Cross-station: BPM by key (all-time, unchanged) ────────────────
    bpm_by_key: dict[str, list[float]] = defaultdict(list)
    cross_by_hour: dict[int, list[float]] = defaultdict(list)
    for t in with_bpm:
        k = t.get("musical_key")
        if k:
            bpm_by_key[k].append(t["bpm"])
        cross_by_hour[t["_il"].hour].append(t["bpm"])

    bpm_by_key_out = {}
    for key_name, vals in sorted(bpm_by_key.items(), key=lambda x: -len(x[1])):
        bpm_by_key_out[key_name] = {
            "mean_bpm": round(float(np.mean(vals)), 1),
            "count": len(vals),
        }

    cross_hour_out = []
    for h in range(24):
        vals = cross_by_hour.get(h, [])
        if vals:
            cross_hour_out.append({
                "hour": h,
                "mean_bpm": round(float(np.mean(vals)), 1),
                "count": len(vals),
            })

    return {
        "stations": stations_out,
        "cross_station": {
            "bpm_by_key": bpm_by_key_out,
            "bpm_by_hour": cross_hour_out,
        },
        "lookback": {
            "start": (now - timedelta(hours=BPM_LOOKBACK_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": now_iso(),
            "days": round(BPM_LOOKBACK_HOURS / 24, 1),
            "bucket_minutes": BPM_BUCKET_MINUTES,
            "description": f"BPM ב-{BPM_BUCKET_MINUTES} דקות ב-{BPM_LOOKBACK_HOURS} השעות האחרונות",
        },
        "global": {
            "lookback_hours": BPM_LOOKBACK_HOURS,
            "bucket_minutes": BPM_BUCKET_MINUTES,
            "all_slots": all_slots,
        },
        "profile": build_tempo_key_profile(tracks, slugs, now),
    }


def build_transitions(tracks: list[dict[str, Any]], slugs: list[str]) -> dict[str, Any]:
    """Compute song transitions: Markov Chain Radio Programming (v2).

    For each station (repeat-safe tracks only), find consecutive tracks within
    a 5-minute window and build:

      - transition_counts: A→B with per-transition metadata
      - probability: P(B|A) = count(A→B) / count(A→*)
      - context_before: top 3 precursors to A (what leads into this transition)
      - context_after:  top 3 successors from B (what follows this transition)
      - hour_buckets:   morning/afternoon/evening/night breakdown per transition
      - hour_distribution: station-wide time-of-day distribution
      - meta:           total_tracks, total_transitions, lookback, entropy, formulas
    """
    TRANSITION_WINDOW_MIN = 5
    TOP_N = 20

    safe = repeat_safe(tracks)

    by_station: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in safe:
        by_station[t["station_slug"]].append(t)

    # Map song_key → metadata lookup
    def _hour_bucket(il_hour: int) -> str:
        if 6 <= il_hour <= 11:
            return "morning"
        if 12 <= il_hour <= 17:
            return "afternoon"
        if 18 <= il_hour <= 23:
            return "evening"
        return "night"

    stations_out: dict[str, Any] = {}
    from_song_map: dict[str, Any] = defaultdict(dict)
    for slug in slugs:
        st = by_station.get(slug, [])
        if len(st) < 2:
            continue

        # Sort by time (oldest first)
        st_sorted = sorted(st, key=lambda x: x["_dt"])

        # Lookup song metadata from key
        song_meta: dict[str, dict[str, str]] = {}
        for t in st_sorted:
            sk = song_key(t)
            if sk not in song_meta:
                song_meta[sk] = {"artist": t["artist"], "title": t["title"]}

        # ── Pass 1: count transitions, from-totals, hour buckets ────────
        # transition_counts: song_key(A) + "|" + song_key(B) -> {count, hour_buckets}
        trans_counts: dict[str, dict[str, Any]] = {}
        # from_total: slug + "|" + song_key(A) -> count of times A was followed by anything
        from_total: dict[str, int] = defaultdict(int)
        # Predecessor/successor lookup for context_before/after
        into_song: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        out_of_song: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        # Station-wide hour distribution
        hour_dist_raw: dict[str, int] = {"morning": 0, "afternoon": 0, "evening": 0, "night": 0}

        for i in range(len(st_sorted) - 1):
            t1 = st_sorted[i]
            t2 = st_sorted[i + 1]
            delta_min = (t2["_dt"] - t1["_dt"]).total_seconds() / 60
            if delta_min > TRANSITION_WINDOW_MIN:
                continue

            fk = song_key(t1)
            tk = song_key(t2)
            trans_key = fk + "||" + tk

            # Increment from_total for the "from" song
            from_total[slug + "|" + fk] += 1

            if trans_key not in trans_counts:
                trans_counts[trans_key] = {
                    "from_artist": t1["artist"],
                    "from_title": t1["title"],
                    "to_artist": t2["artist"],
                    "to_title": t2["title"],
                    "count": 0,
                    "hour_buckets": {"morning": 0, "afternoon": 0, "evening": 0, "night": 0},
                }
            trans_counts[trans_key]["count"] += 1

            # Hour bucket for this transition (based on t1's IL hour)
            bucket = _hour_bucket(t1["_il"].hour)
            trans_counts[trans_key]["hour_buckets"][bucket] += 1
            hour_dist_raw[bucket] += 1

            # Predecessor/successor tracking
            into_song[tk][fk] += 1
            out_of_song[fk][tk] += 1

        # ── Station-wide hour distribution as percentages ───────────────
        total_slots = sum(hour_dist_raw.values())
        hour_distribution: dict[str, dict[str, Any]] = {}
        for bucket in ["morning", "afternoon", "evening", "night"]:
            cnt = hour_dist_raw[bucket]
            hour_distribution[bucket] = {
                "total": cnt,
                "pct": round(cnt / total_slots * 100, 1) if total_slots > 0 else 0,
            }

        if not trans_counts:
            # No transitions within window — skip station
            continue

        # ── Pass 2: build enriched transition list ─────────────────────
        transitions_list: list[dict[str, Any]] = []
        for trans_key, tc in trans_counts.items():
            fk, tk = trans_key.split("||", 1)

            # Probability: P(B|A) = count(A→B) / count(A→*)
            denom = from_total.get(slug + "|" + fk, 0)
            prob = round(tc["count"] / denom * 100, 1) if denom > 0 else 0

            # Context_before: top 3 precursors to A
            # P(Z as predecessor of A): count(Z→A) / sum(all→A)
            into_a = into_song.get(fk, {})
            into_total = sum(into_a.values())
            ctx_before = []
            for pred_key, pred_count in sorted(into_a.items(), key=lambda x: -x[1])[:3]:
                meta = song_meta.get(pred_key, {"artist": "?", "title": "?"})
                ctx_before.append({
                    "artist": meta["artist"],
                    "title": meta["title"],
                    "count": pred_count,
                    "probability": round(pred_count / into_total * 100, 1) if into_total > 0 else 0,
                })

            # Context_after: top 3 successors from B
            # P(C as successor of B): count(B→C) / sum(B→*)
            out_of_b = out_of_song.get(tk, {})
            out_total = sum(out_of_b.values())
            ctx_after = []
            for succ_key, succ_count in sorted(out_of_b.items(), key=lambda x: -x[1])[:3]:
                meta = song_meta.get(succ_key, {"artist": "?", "title": "?"})
                ctx_after.append({
                    "artist": meta["artist"],
                    "title": meta["title"],
                    "count": succ_count,
                    "probability": round(succ_count / out_total * 100, 1) if out_total > 0 else 0,
                })

            # Hour buckets with probabilities
            hb = tc["hour_buckets"]
            hb_total = sum(hb.values())
            hour_buckets_out: dict[str, dict[str, Any]] = {}
            for bucket in ["morning", "afternoon", "evening", "night"]:
                cnt = hb[bucket]
                hour_buckets_out[bucket] = {
                    "count": cnt,
                    "probability": round(cnt / hb_total * 100, 1) if hb_total > 0 else 0,
                }

            transitions_list.append({
                "from_artist": tc["from_artist"],
                "from_title": tc["from_title"],
                "to_artist": tc["to_artist"],
                "to_title": tc["to_title"],
                "count": tc["count"],
                "probability": prob,
                "context_before": ctx_before,
                "context_after": ctx_after,
                "hour_buckets": hour_buckets_out,
            })

        # Sort by count descending, take top N
        transitions_list.sort(key=lambda x: -x["count"])
        transitions_list = transitions_list[:TOP_N]

        # ── Entropy (Shannon) ───────────────────────────────────────────
        trans_total = sum(tc["count"] for tc in trans_counts.values())
        entropy = 0.0
        for tc in trans_counts.values():
            p = tc["count"] / trans_total if trans_total > 0 else 0
            if p > 0:
                entropy -= p * math.log2(p)
        entropy = round(entropy, 2)

        # ── Meta block ──────────────────────────────────────────────────
        total_tracks = len(st_sorted)
        transition_rate = round(trans_total / (total_tracks - 1), 2) if total_tracks > 1 else 0

        now = datetime.now(timezone.utc)
        lookback_days = round((now - REPEAT_DATA_EPOCH).total_seconds() / 86400, 1)

        stations_out[slug] = {
            "meta": {
                "total_tracks": total_tracks,
                "total_transitions": trans_total,
                "lookback_start": REPEAT_DATA_EPOCH.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "lookback_days": lookback_days,
                "transition_rate": transition_rate,
                "entropy": entropy,
                "formula": {
                    "probability": "P(B|A) = count(A→B) / count(A→*)",
                    "context_before": "P(Z|A) = count(Z→A) / count(Z→*)",
                    "transition_rate": "transitions / (total_tracks - 1)",
                    "entropy": "H = -Σ P(i) × log₂(P(i))",
                },
            },
            "transitions": transitions_list,
            "hour_distribution": hour_distribution,
        }

        # ── Build from-song map for transition explorer ─────────────
        for fk, f_meta in song_meta.items():
            outgoing = out_of_song.get(fk, {})
            if not outgoing:
                continue
            denom = from_total.get(slug + "|" + fk, 0)
            outgoing_list = []
            for tk, cnt in sorted(outgoing.items(), key=lambda x: -x[1]):
                meta = song_meta.get(tk, {"artist": "?", "title": "?"})
                prob = round(cnt / denom * 100, 1) if denom > 0 else 0
                outgoing_list.append({
                    "artist": meta["artist"],
                    "title": meta["title"],
                    "count": cnt,
                    "probability": prob,
                    "station": slug,
                })
            from_song_map[slug][fk] = {
                "artist": f_meta["artist"],
                "title": f_meta["title"],
                "outgoing": outgoing_list,
            }

    return {
        "stations": stations_out,
        "_from_song_map": dict(from_song_map),
    }


def generate_all(output_dir: Path = DATA_DIR) -> dict[str, int]:
    output_dir.mkdir(parents=True, exist_ok=True)
    db = SupabaseDB()
    # Flags first: if they cannot be read, abort before writing anything.
    flags = load_flags(db)
    stations = db.get_stations()
    slugs = [s["slug"] for s in stations]
    now = datetime.now(timezone.utc)
    sizes: dict[str, int] = {}
    # A change in the flag set must reach every music aggregate now, not when
    # its refresh gate next expires.
    force_rebuild = flags_changed(output_dir, flags)
    slow_s = 0 if force_rebuild else SLOW_REFRESH_SECONDS
    if force_rebuild:
        print(f"  [flags] flag set changed ({len(flags)} flagged) - rebuilding all music aggregates", flush=True)

    # Load the full track list from the LOCAL mirror, fetching only the delta
    # from Postgres (Option A egress fix). Prune old rows first so the mirror
    # stays bounded (retention matches the DB).
    prune_mirror()
    tracks = sync_mirror(db)
    annotated = []
    for t in tracks:
        dt = parse_utc(t["recognized_at"])
        if dt is None:
            continue
        t["_dt"] = dt
        t["_il"] = dt.astimezone(IL_TZ)
        annotated.append(t)
    tracks = annotated
    total_count = len(tracks)  # was SELECT COUNT(*) FROM tracks every cycle
    # music: every music aggregate reads ONLY this. tracks stays the raw log.
    music, flagged_tracks = split_flagged(tracks, flags)

    def raw_row(t: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in t.items() if not k.startswith("_")}

    def public(t: dict[str, Any]) -> dict[str, Any]:
        # current.json / recent.json rows only. History shards use raw_row():
        # a flag there would rewrite ~every shard on each flag-set change
        # (egress); the frontend derives the shard chip from jingles.json.
        row = raw_row(t)
        row["flag"] = flag_of(t, flags)
        return row

    # ── Build first_seen map from music tracks ────────────────────
    first_seen_map: dict[str, str] = {}
    for t in sorted(music, key=lambda x: x["_dt"]):
        first_seen_map.setdefault(song_key(t), t["_il"].strftime("%Y-%m-%d"))

    write_json(output_dir / "stations.json", stations, sizes, "stations.json")

    # ── Now Playing: add first_seen_at and duration_seconds ───────
    current_tracks = current_from_tracks(tracks)
    current_annotated = []
    for ct in current_tracks:
        # Build station-specific history (sorted oldest first)
        station_slug = ct.get("station_slug") or ct.get("slug", "")
        st_tracks = sorted(
            [t for t in tracks if t["station_slug"] == station_slug],
            key=lambda x: x["_dt"],
        )
        # Walk backwards to find first consecutive play
        current_key = song_key(ct)
        first_seen = ct.get("recognized_at", "")
        for t in reversed(st_tracks):
            if song_key(t) == current_key:
                first_seen = t["recognized_at"]
            else:
                break  # found a different song, stop
        # Compute duration
        duration_seconds = 0
        if first_seen:
            dt_first = parse_utc(first_seen)
            if dt_first:
                duration_seconds = round((datetime.now(timezone.utc) - dt_first).total_seconds())
        entry = public(ct)  # carries "flag" (now-playing AD/JINGLE chip)
        entry["first_seen_at"] = first_seen
        entry["duration_seconds"] = duration_seconds
        current_annotated.append(entry)
    write_json(output_dir / "current.json", current_annotated, sizes, "current.json")

    # ── History sharding (see RECENT_LIMIT docstring): small recent file +
    # immutable per-day shards instead of one all-tracks history.json.
    # tracks is newest-first (get_history DESC), so recent = first N.
    recent_tracks = [public(t) for t in tracks[:RECENT_LIMIT]]
    write_json(output_dir / "recent.json", {
        "history": recent_tracks,
        "total": total_count,
        "returned": len(recent_tracks),
    }, sizes, "recent.json")

    # Group ALL tracks by IL day (oldest day first for deterministic output)
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in tracks:
        day = t["_il"].strftime("%Y-%m-%d")
        by_day[day].append(raw_row(t))  # no `flag`: shards stay byte-identical
    history_days = sorted(by_day.keys())  # ascending: 2026-07-13, ..., today

    # Write each day as an immutable shard: history/YYYY-MM-DD.json
    # Only today's shard changes during the day; older shards never change
    # again, so their content hash is stable and CDN/browser cache them.
    # Within a shard keep the same newest-first order as get_history, but
    # ALWAYS sort explicitly: second-level ties (8 stations share seconds)
    # must resolve on id, or the shard bytes oscillate with the DB's
    # arbitrary tie order and every cycle re-uploads ~2.5 MB. Do not rely on
    # sync_mirror having sorted (it returns file order on an empty delta).
    history_dir = output_dir / "history"
    for day in history_days:
        day_tracks = by_day[day]
        day_tracks.sort(key=track_order_key, reverse=True)
        write_json(history_dir / f"{day}.json", {
            "history": day_tracks,
            "total": len(day_tracks),
            "day": day,
        }, sizes, f"history/{day}.json")

    # Prune shards for days that no longer exist in the DB (retention).
    # Keeps the manifest small and stops stale days being re-served.
    if history_dir.exists():
        existing = set(history_days)
        for p in sorted(history_dir.glob("*.json")):
            if p.stem not in existing:
                p.unlink()
                print(f"  [shard] pruned stale {p.name}", flush=True)

    write_json(output_dir / "history_index.json", {
        "days": history_days,
        "total": total_count,
        "recent": RECENT_LIMIT,
    }, sizes, "history_index.json")

    maybe_write_json(output_dir / "top.json", "top.json",
                     lambda: {"windows": build_top(music, now, first_seen_map)},
                     sizes, slow_s, now)
    # Song lookup on the Now tab: fetched only when someone searches.
    maybe_write_json(output_dir / "songs.json", "songs.json",
                     lambda: build_song_index(repeat_safe(music), now, slugs),
                     sizes, slow_s, now)

    # v2: removed timeline.json, heatmap.json, non_music.json
    trends = build_trends(music, now)

    # ── Per-station redundancy (repeat-safe MUSIC tracks only: a jingle
    # aired 4x/day would otherwise read as "this station repeats itself") ──
    trusted = repeat_safe(music)
    hours_since = (now - REPEAT_DATA_EPOCH).total_seconds() / 3600
    ready = hours_since >= MIN_EPOCH_HOURS and len(trusted) > 0
    by_slug: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trusted:
        by_slug[t["station_slug"]].append(t)
    station_rep: dict[str, dict[str, Any]] = {}
    for s in stations:
        slug = s["slug"]
        st = by_slug.get(slug, [])
        if not st:
            continue
        total = len(st)
        song_map: dict[str, dict[str, Any]] = {}
        art_map: dict[str, int] = defaultdict(int)
        art_name: dict[str, str] = {}
        for t in st:
            key = song_key(t)
            if key not in song_map:
                song_map[key] = {"artist": t["artist"], "title": t["title"], "plays": 0}
            song_map[key]["plays"] += 1
            al = t["artist"].lower()
            art_map[al] += 1
            art_name[al] = t["artist"]
        unique_songs = len(song_map)
        unique_artists = len(art_map)
        top_songs = sorted(song_map.values(), key=lambda x: -x["plays"])[:5]
        top_songs = [s for s in top_songs if s["plays"] > 1]
        top_artists = [{"artist": art_name[k], "plays": c}
                       for k, c in sorted(art_map.items(), key=lambda x: -x[1])[:5]
                       if c > 1]
        song_rep_pct = round((total - unique_songs) / total * 100, 1)
        artist_rep_pct = round((total - unique_artists) / total * 100, 1)
        station_rep[slug] = {
            "plays": total,
            "unique_songs": unique_songs,
            "unique_artists": unique_artists,
            "song_repeat_pct": song_rep_pct,
            "artist_repeat_pct": artist_rep_pct,
            "top_repeated_songs": top_songs,
            "top_repeated_artists": top_artists,
            "explanation": {
                "total_plays": total,
                "unique_songs": unique_songs,
                "repeated_songs": total - unique_songs,
                "unique_artists": unique_artists,
                "repeated_artist_plays": total - unique_artists,
                "song_repeat_calc": f"({total} - {unique_songs}) / {total} × 100 = {song_rep_pct}%",
                "artist_repeat_calc": f"({total} - {unique_artists}) / {total} × 100 = {artist_rep_pct}%",
            },
        }

    # ── Daily redundancy trend (line chart data) ──────────────────
    daily_rep_dates = sorted(set(
        t["_il"].strftime("%Y-%m-%d") for t in trusted
    ))
    daily_rep_trend: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for date_key in daily_rep_dates:
        day_filtered = [t for t in trusted if t["_il"].strftime("%Y-%m-%d") == date_key]
        for slug in slugs:
            st_day = [t for t in day_filtered if t["station_slug"] == slug]
            if len(st_day) < 10:
                continue
            unique = len(set(song_key(t) for t in st_day))
            daily_rep_trend[slug].append({
                "date": date_key,
                "song_repeat_pct": round((len(st_day) - unique) / len(st_day) * 100, 1),
                "plays": len(st_day),
            })

    trends["redundancy"] = {
        "ready": ready,
        "hours_collected": round(max(0.0, hours_since), 1),
        "hours_required": MIN_EPOCH_HOURS,
        "formula": {
            "song_repeat_pct": {
                "formula": "(total_plays - unique_songs) / total_plays × 100",
                "description": "אחוז ההשמעות שהן שירים חוזרים (אותו שיר, אותו אמן)",
                "total_plays_label": "סך כל ההשמעות בתחנה",
                "unique_label": "שירים שונים שזוהו",
                "example": "712 plays, 624 unique → (712-624)/712×100 = 12.3%",
            },
            "artist_repeat_pct": {
                "formula": "(total_plays - unique_artists) / total_plays × 100",
                "description": "אחוז ההשמעות שהן חזרה על אותו אמן (שיר שונה, אמן זהה)",
                "total_plays_label": "סך כל ההשמעות בתחנה",
                "unique_label": "אמנים שונים שזוהו",
                "example": "712 plays, 412 unique_artists → (712-412)/712×100 = 42.1%",
            },
            "lookback": {
                "from": REPEAT_DATA_EPOCH.isoformat(),
                "description": "חזרתיות מחושבת רק על דאטה אמין (אחרי תיקון הדדאפ)",
            },
        },
        "stations": station_rep,
        "daily_trend": dict(daily_rep_trend),
    }
    maybe_write_json(output_dir / "trends.json", "trends.json",
                     lambda: trends, sizes, slow_s, now)
    # ── Cross-station: enrich with per-station play counts ──────────
    station_song_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for tr in music:
        station_song_counts[tr["station_slug"]][song_key(tr)] += 1

    # The ranking is SQL over raw tracks, so over-fetch and drop flagged rows
    # in Python. One song_key can span several SQL groups (case / text
    # variants), hence the generous headroom.
    def build_cross() -> dict[str, Any]:
        cross_tracks = filter_cross(cross_station_from_tracks(
            tracks, stations, limit=CROSS_LIMIT + 5 * len(flags) + 20), flags)
        for t in cross_tracks:
            station_slugs = (t.get("station_slugs") or "").split(",")
            per_station: dict[str, int] = {}
            for slug in station_slugs:
                slug = slug.strip()
                if not slug:
                    continue
                count = station_song_counts.get(slug, {}).get(song_key(t), 0)
                if count > 0:
                    per_station[slug] = count
            total = sum(per_station.values())
            t["per_station"] = per_station
            t["pct_by_station"] = {
                slug: round(count / total * 100, 1)
                for slug, count in per_station.items()
            } if total > 0 else {}
        return {"tracks": cross_tracks}

    maybe_write_json(output_dir / "cross_station.json", "cross_station.json",
                     build_cross, sizes, slow_s, now)
    # Cluster graph is a meta-analysis: only regenerate every CLUSTER_REFRESH_HOURS.
    # The 30-second poll shouldn't shuffle the force graph — it's confusing and wasteful.
    cluster_path = output_dir / "clusters.json"
    if cluster_path.exists() and not force_rebuild:
        mtime = datetime.fromtimestamp(cluster_path.stat().st_mtime, tz=timezone.utc)
        age_h = (now - mtime).total_seconds() / 3600
        if age_h < CLUSTER_REFRESH_HOURS:
            sizes["clusters.json"] = cluster_path.stat().st_size
            print(f"  [cluster] skipped — {age_h:.1f}h old (< {CLUSTER_REFRESH_HOURS}h refresh)", flush=True)
        else:
            write_json(cluster_path, build_song_clusters(music, now), sizes, "clusters.json")
    else:
        write_json(cluster_path, build_song_clusters(music, now), sizes, "clusters.json")
    maybe_write_json(output_dir / "bpm_key.json", "bpm_key.json",
                     lambda: build_bpm_key(music, slugs),
                     sizes, slow_s, now)
    # transitions_result stays unconditional: transition_map.json (24h gate)
    # below consumes its _from_song_map. Only the transitions.json WRITE is gated.
    # Built on the MUSIC-only per-station sequence, so A -> jingle -> B is A -> B.
    transitions_result = build_transitions(music, slugs)
    maybe_write_json(output_dir / "transitions.json", "transitions.json",
                     lambda: {"stations": transitions_result["stations"]},
                     sizes, slow_s, now)

    # ── Transition explorer map ────────────────────────────────────
    from_song_map = transitions_result.get("_from_song_map", {})
    transition_map_stations: dict[str, Any] = {}
    transition_map_songs_mapped = 0
    for slug, songs in from_song_map.items():
        song_entries: dict[str, Any] = {}
        for fk, entry in songs.items():
            song_entries[fk] = entry
            transition_map_songs_mapped += 1
        transition_map_stations[slug] = {"songs": song_entries}

    # ── Transition explorer map ────────────────────────────────────
    # This map (~6.8 MB) is only used by the Deep-tab explorer. It is rebuilt
    # from ALL transitions, so it used to change every cycle and every open
    # tab re-downloaded it. Regenerate only every TRANSITION_MAP_REFRESH_HOURS
    # (same pattern as clusters.json). transitions.json (small) stays fresh.
    transition_map_path = output_dir / "transition_map.json"
    if transition_map_path.exists() and not force_rebuild:
        mtime = datetime.fromtimestamp(transition_map_path.stat().st_mtime, tz=timezone.utc)
        age_h = (now - mtime).total_seconds() / 3600
        if age_h < TRANSITION_MAP_REFRESH_HOURS:
            sizes["transition_map.json"] = transition_map_path.stat().st_size
            print(f"  [transition_map] skipped — {age_h:.1f}h old (< {TRANSITION_MAP_REFRESH_HOURS}h refresh)", flush=True)
        else:
            write_json(transition_map_path, {
                "stations": transition_map_stations,
                "meta": {
                    "total_songs_mapped": transition_map_songs_mapped,
                    "formula": {"probability": "P(B|A) = count(A→B) / count(A→*)"},
                },
            }, sizes, "transition_map.json")
    else:
        write_json(transition_map_path, {
            "stations": transition_map_stations,
            "meta": {
                "total_songs_mapped": transition_map_songs_mapped,
                "formula": {"probability": "P(B|A) = count(A→B) / count(A→*)"},
            },
        }, sizes, "transition_map.json")

    # headline stats — the only file that always changes (updated_at heartbeat)
    stats = stats_from_tracks(tracks)
    stats["tracks_by_date"] = count_by_date_from_tracks(tracks, now)
    stats["non_music"] = db.get_non_music_stats()

    # ── Flagged non-music tracks: their own file + headline counts ──
    # Same refresh gate as the other slow files (plays_7d moves every cycle,
    # and generated_at would move the content hash every poll otherwise).
    jingles = build_jingles(flagged_tracks, flags, now)
    stats["flags"] = build_flag_stats(jingles)
    maybe_write_json(output_dir / "jingles.json", "jingles.json",
                     lambda: with_evidence(jingles, tracks, flags, now), sizes, slow_s, now)

    # Repeat/redundancy readiness — consumers must check `ready` before showing
    # any "this station repeats itself" claim. See REPEAT_DATA_EPOCH.
    trusted = repeat_safe(tracks)
    hours_collected = (now - REPEAT_DATA_EPOCH).total_seconds() / 3600
    stats["repeat_data"] = {
        "epoch": REPEAT_DATA_EPOCH.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hours_collected": round(max(0.0, hours_collected), 1),
        "min_hours_required": MIN_EPOCH_HOURS,
        "trusted_tracks": len(trusted),
        "ready": hours_collected >= MIN_EPOCH_HOURS and len(trusted) > 0,
    }
    today = now.astimezone(IL_TZ).strftime("%Y-%m-%d")
    today_tracks = [t for t in tracks if t["_il"].strftime("%Y-%m-%d") == today]
    hour_counts = [0] * 24
    for t in tracks:
        hour_counts[t["_il"].hour] += 1
    station_today = defaultdict(int)
    for t in today_tracks:
        station_today[t["station_slug"]] += 1
    stats["tracks_today"] = len(today_tracks)
    stats["busiest_hour"] = hour_counts.index(max(hour_counts)) if tracks else None
    stats["most_active_station_today"] = (
        max(station_today, key=station_today.get) if station_today else None)
    stats["updated_at"] = now_iso()
    maybe_write_json(output_dir / "stats.json", "stats.json",
                     lambda: stats, sizes, slow_s, now)

    # ── Uptime / System Events ────────────────────────────────────
    # Uptime is MEASURED, not assumed: a 5-minute bucket with no track from
    # any station means the feed was down (collector dead or all proxies
    # dead). The old code hardcoded 100% and labeled proxy boot times as
    # "last outage" - both removed (issue #11).
    def _coverage_pct(days: int, bucket: int = 300) -> float | None:
        rows = db._query(
            """SELECT COUNT(DISTINCT FLOOR(EXTRACT(EPOCH FROM recognized_at) / %s))::int AS filled
               FROM tracks WHERE recognized_at >= NOW() - INTERVAL '%s days'""",
            [bucket, days],
        )
        if not rows or rows[0]["filled"] is None:
            return None
        total = days * 86400 // bucket
        return round(rows[0]["filled"] / total * 100, 1) if total else None

    uptime_data: dict[str, Any] = {
        "status": "unknown",
        "uptime_pct_7d": None,
        "uptime_pct_30d": None,
        "recent_outages": [],
        "per_station": {},
    }
    try:
        recent = db.get_recent_events(days=7, limit=20)
        uptime_7d = {"uptime_pct": _coverage_pct(7)}
        uptime_30d = {"uptime_pct": _coverage_pct(30)}

        # Determine current status: only OUTAGE-TYPE events still open count as
        # down. Lifecycle events (collector_start, proxy_start, watchdog_recovery,
        # collector_stop) never carry ended_at - they are records, not outages,
        # and must not flip the dashboard to red.
        current_events = [
            e for e in recent
            if e.get("ended_at") is None and e.get("event_type") in OUTAGE_TYPES
        ]
        if current_events:
            uptime_data["status"] = "down"
            uptime_data["current_events"] = current_events
        elif uptime_7d.get("uptime_pct") is not None and uptime_7d["uptime_pct"] < 99:
            uptime_data["status"] = "degraded"
        elif uptime_7d.get("uptime_pct") is not None:
            uptime_data["status"] = "up"

        uptime_data["uptime_pct_7d"] = uptime_7d.get("uptime_pct", 100.0)
        uptime_data["uptime_pct_30d"] = uptime_30d.get("uptime_pct", 100.0)

        # Recent outages (only closed events with type outage/crash)
        outages = []
        for e in recent:
            if e.get("ended_at") and e.get("event_type") in (
                "outage_start", "proxy_crash", "collector_crash", "connection_issue"
            ):
                outages.append({
                    "started_at": e["started_at"],
                    "ended_at": e["ended_at"],
                    "duration_seconds": e.get("duration_seconds", 0),
                    "source": e.get("source", ""),
                    "event_type": e["event_type"],
                    "description": e.get("description", ""),
                })
        uptime_data["recent_outages"] = outages[:5]

        # Per-station: last_outage ONLY from real outage-type events with a
        # station source. proxy_start/lifecycle events are not outages.
        station_slugs_set = set(s["slug"] for s in stations)
        for s in stations:
            uptime_data["per_station"][s["slug"]] = {"last_outage": None}
        for e in recent:
            src = e.get("source", "")
            if (src in station_slugs_set
                    and e.get("event_type") in OUTAGE_TYPES
                    and e.get("started_at")):
                current_last = uptime_data["per_station"][src].get("last_outage")
                if current_last is None or e["started_at"] > current_last:
                    uptime_data["per_station"][src]["last_outage"] = e["started_at"]
    except Exception as exc:
        print(f"  [uptime] error building uptime data: {exc}", flush=True)

    # `ops` is the honest operations picture (per stage, per station, per day,
    # incidents, digest). It replaces the any-station `_coverage_pct` above,
    # which counted a 5-min bucket as up if ANY station had a track and so
    # stayed ~100% while a single station was dark. The old fields stay for the
    # deployed page. Source: rows written by scripts/ops_monitor.py only.
    def _uptime_payload() -> dict[str, Any]:
        payload = dict(uptime_data)
        try:
            ops = ops_payload(db.get_ops_events(days=8), stations, now)
            if ops is not None:
                payload["ops"] = ops
        except Exception as exc:  # noqa: BLE001
            print(f"  [uptime] error building ops: {exc}", flush=True)
        return payload

    maybe_write_json(output_dir / "uptime.json", "uptime.json",
                     _uptime_payload, sizes, SLOW_REFRESH_SECONDS, now)

    # ── Retire v2 artifacts (durable guard against stale shipments) ──
    # publish.py collects every *.json under output_dir, so anything left here
    # gets hashed into the manifest and kept in the bucket forever. Delete
    # known-retired files (and the dead stations/ tree) on every run.
    for name in sorted(RETIRED):
        f = output_dir / name
        if f.exists():
            f.unlink()
            print(f"  [retire] removed {output_dir.relative_to(PROJECT_ROOT) / name}", flush=True)
    stations_dir = output_dir / "stations"
    if stations_dir.exists():
        for p in sorted(stations_dir.rglob("*"), reverse=True):
            if p.is_dir():
                p.rmdir()
            else:
                p.unlink()
        stations_dir.rmdir()
        print(f"  [retire] removed {stations_dir.relative_to(PROJECT_ROOT)}", flush=True)

    db.close()
    return sizes


def main() -> None:
    sizes = generate_all()
    state = read_mirror_state()
    print(json.dumps({
        "event": "data_generated",
        "files": len(sizes),
        "total_bytes": sum(sizes.values()),
        "mirror_count": state.get("count", 0),
        "mirror_last_ts": state.get("last_ts", ""),
    }), flush=True)


if __name__ == "__main__":
    main()
