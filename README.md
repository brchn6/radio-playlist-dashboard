# 🎧 Radio Playlist Dashboard

> **Live at → [brchn6.github.io/radio-playlist-dashboard](https://brchn6.github.io/radio-playlist-dashboard/)**

A live dashboard that recognizes and logs every song playing on Israeli radio — in real time, zero cost, fully automatic.

![Dashboard demo](docs/demo.png)

---

## ✨ What it does

8 radio stations. 8 Shazam proxies. One Postgres source of truth (Supabase) plus a local append-only track mirror. A GitHub Pages dashboard that stays fresh within a minute — collector running on a machine at home, costing **exactly $0/month**.

| 🇮🇱 Stations | 🎵 Songs logged | ⏱️ Dashboard refresh | 💸 Monthly cost |
|---|---|---|---|
| קול השפלה, גלגלצ, 99FM, רדיו תל אביב, כאן 88, כאן ב, קול הגליל, רדיו דרום | Every recognized track | ~30s (Supabase) | **$0** (free tiers) |

## 🚀 Quick start

Run the collector on an **always-on Linux box with systemd** — not a laptop. Radio
is live: every minute the collector is down is songs you can never get back.

```bash
git clone https://github.com/brchn6/radio-playlist-dashboard.git
cd radio-playlist-dashboard

# 1. ffmpeg — the proxies capture stream audio with it
sudo apt install -y ffmpeg

# 2. Create a free Supabase project, then run supabase_schema.sql in its
#    SQL Editor (tables + RLS). Create a public Storage bucket named "dashboard".

# 3. Credentials (never committed — .env is gitignored)
cp .env.example .env
#    SUPABASE_URL=https://<your-project>.supabase.co
#    SUPABASE_SECRET_KEY=sb_secret_...      # bypasses RLS; never ship to a browser

# 4. Point the frontend at your project — edit SUPABASE_URL near the top of the
#    <script> block in docs/index.html. No API key goes there: the bucket is public.

# 5. Install venvs + systemd units, enable linger, and start everything
bash deploy/install.sh

# 6. Import any existing history (idempotent — safe to re-run any time).
#    Replaces the removed SQLite->Supabase migration script; the source is the
#    published history.json in the Storage bucket. Dry run first.
.venv/bin/python scripts/backfill_history.py
.venv/bin/python scripts/backfill_history.py --apply
```

The collector is supervised (`Restart=always`) and survives reboots. Watch it with
`journalctl --user -u radio-updater -f`.

⚠️ **Only ever run one collector.** Two hosts collecting at once produce duplicate
plays in Postgres — their dedupe windows can't see each other. See `AGENTS.md`.

## 🏗️ Architecture at a glance

```
  ┌─ head1 (always-on Linux box, systemd, Restart=always) ──────────────┐
  │                                                                     │
  │  8× ShazamIO proxies (ports 8761-8768, one per station)             │
  │          │  polled every 20s                                        │
  │          ▼                                                          │
  │     updater.py ──► Supabase Postgres (tracks — source of truth)│
  │          │                                                          │
  │          ├──► new tracks ───────────► Supabase Postgres (tracks)    │
  │          │                                                          │
  │          └──► generate_data.py ──► precomputed aggregates           │
  │                              │                                      │
  └──────────────────────────────┼──────────────────────────────────────┘
                                 ▼
                    Supabase Storage (public bucket, CDN-gzipped)
                                 │
                                 ▼  fetched directly by the browser
        GitHub Pages ──► docs/index.html (static frontend only)
```

**The collector never touches git.** It used to `git commit && git push` every 2
minutes — ~720 commits/day — which risks a GitHub ToS strike. Data now flows to
Supabase; GitHub Pages serves only the static page, deployed by Actions when a
human pushes code.

The aggregates stay precomputed rather than becoming live queries because things
like the station×hour heatmap, the MDS song-cluster embedding, and the windowed
leaderboards with trend deltas aren't expressible as a PostgREST query.
`publish.py` uploads only the files whose content hash changed and writes a
`manifest.json` of those hashes; the page refetches a file only when its hash
moves, which keeps an idle tab at ~1 KB per poll instead of ~750 KB.

Full reasoning and tuning knobs: [`.planning/DEPLOY-ARCHITECTURE.md`](.planning/DEPLOY-ARCHITECTURE.md).

## 📋 Commands

| Command | What it does |
|---------|-------------|
| `bash scripts/manage.sh start` | Start all proxies + daemon |
| `bash scripts/manage.sh stop` | Stop everything |
| `bash scripts/manage.sh status` | Health check |
| `python scripts/publish.py` | Regenerate aggregates + publish to Supabase once |
| `python scripts/publish.py --local` | Generate into `site-data/`, upload nothing (dev) |
| `python scripts/repair_mirror.py` | Dry-run the local mirror repair (see below) |
| `python scripts/repair_mirror.py --apply` | Compact duplicate ids + restore rows missing from the mirror |
| `python scripts/backfill_history.py` | Dry-run restore of pre-prune history (see below) |
| `python scripts/backfill_history.py --apply` | Actually restore those rows (insert-only) |

### 🚑 Restoring history that the old 45-day retention pruned

Until 2026-09-14 the collector deleted tracks older than `RETENTION_DAYS` (45).
That removed **2026-07-13 .. 2026-07-30** from Postgres and from the local mirror,
so `history_index.json` starts at 2026-07-31 and the dashboard cannot show the
first 18 days of the project. Those rows still exist in one place: the
pre-sharding `history.json` that `publish.py` uploaded to the public Storage
bucket, which only ever adds files and never deletes them.

```bash
cd ~/dev/radio-playlist-dashboard

# 1. Dry run (the default — writes nothing). Reports exactly what would change
#    and refuses to proceed unless the overlap matches on the natural key.
.venv/bin/python scripts/backfill_history.py

# 2. Apply. Insert-only; deduped on (station_id, shazam_key, recognized_at),
#    so re-running is a no-op and the already-present overlap cannot duplicate.
.venv/bin/python scripts/backfill_history.py --apply

# 3. Verify: the same dry run should now report "to insert: 0".
.venv/bin/python scripts/backfill_history.py

# 4. Publish the regenerated shards immediately (otherwise the collector's next
#    cycle does it within seconds). Do NOT use --force here: publish hashes each
#    file, so the 18 new day shards and the changed history_index.json upload as
#    changed. --force is only for a JSON *format* change and would needlessly
#    re-upload every shard (~68 MB, real egress on the free tier).
.venv/bin/python scripts/publish.py
```

What a correct dry run looks like (numbers from the actual 2026-09-14 recovery):

```
[backfill] source rows: 59178
[backfill] already in DB (will skip): 23508
[backfill] overlap check: 23508/23508 ... matched on the natural key (no duplicates)
[backfill] to insert:                 35670
```

Safety properties, all deliberate: nothing is ever deleted; the collector keeps
running throughout (this is an extra writer of new rows, never a second
collector); `--apply` is required to write anything; and a station_id mapping
that does not match the DB registry aborts before any write. Note the real
2026-07-24 gap — zero tracks that day, so no script can restore it.

### 🧹 Repairing the local track mirror

`data/tracks_mirror.jsonl` is the read path for every published aggregate. It is
append-only and nothing deduped it, so two defects accumulated and were found on
2026-09-14: **448 duplicate ids** (those plays were counted twice, ~0.33% of all
plays) and **221 rows present in Postgres but missing from the mirror** (those
plays were under-counted, which is why `history_index.json`'s `total` disagreed
with the mirror's distinct id count).

`load_mirror()` now dedupes by id on read, so the aggregates are correct even
before the file is compacted. This script fixes the file itself:

```bash
# 1. Dry run (the default — writes nothing).
.venv/bin/python scripts/repair_mirror.py

# 2. Rewrite: one line per id, rebuilt from Postgres (the source of truth).
#    The original is backed up to data/tracks_mirror.jsonl.bak-<timestamp>.
.venv/bin/python scripts/repair_mirror.py --apply

# 3. Verify: a second dry run must report 0 duplicates and 0 missing.
.venv/bin/python scripts/repair_mirror.py
```

An id that exists only in the mirror is **kept and reported**, never dropped.
The collector keeps running throughout: because the rewrite races with its
appends, the script calls `sync_mirror()` afterwards, which re-fetches that delta
from Postgres and re-appends anything the rewrite clobbered. The write itself is
atomic (temp file + `os.replace`), so a crash cannot leave a truncated mirror.

### 🔇 Flagging jingles, ads and show themes

Shazam matches station jingles, ad beds (library music, or a real song licensed for a commercial) and show themes as if they were songs. Before this filter, The Doors - Riders On The Storm was the #1 "song" on the dashboard while airing for a median 1.8 minutes (real songs: 3.65).

The `track_flags` table in Supabase is the single source of truth for which (artist, title) pairs are non-music. Rows in `tracks` are never touched. `generate_data.py` excludes flagged tracks from every music aggregate (top songs, trends, cross-station, clusters, BPM/key, transitions, so A -> jingle -> B reads A -> B), lists them in `jingles.json` (section `insights:jingles`), and marks them with a gray AD / JINGLE / SHOW THEME chip on now-playing cards and history rows. If the flags cannot be read, generation aborts rather than publish unfiltered stats.

```bash
# 1. Rank suspects (read-only). Main signal: median minutes until the next
#    different track on the same station.
.venv/bin/python scripts/jingle_detector.py            # --days 60 --max-median 2.0 --min-plays 20

# 2. Review interactively: y/n/q per suspect, then kind (j/a/s) and a note.
.venv/bin/python scripts/jingle_detector.py --review

#    Or flag / unflag one track directly.
.venv/bin/python scripts/jingle_detector.py --flag "The Doors" "Riders On The Storm" --kind ad --note "ad bed"
.venv/bin/python scripts/jingle_detector.py --unflag "The Doors" "Riders On The Storm"

# 3. Verify: the flag is listed, and the next collector cycle (or a manual
#    publish) removes it from top.json and adds it to jingles.json.
.venv/bin/python scripts/jingle_detector.py --list
.venv/bin/python tests/verify_track_flags.py
```

**How we calculated this:** the Jingles & Ads section has a "🔬 איך חישבנו? · How we calculated this" button that opens the full method: the pipeline, the key numbers (baseline airtime, thresholds), the airtime distribution of all airings vs flagged ones, and per-track proof (median airtime vs baseline, cut-short share, score, hour-of-day pattern). Every number comes from `jingles.json` (`method` + per-track `evidence`), which `generate_data.py` computes with the same definition and constants as `jingle_detector.py` (verified to match the detector's SQL on real data). Check: `node tests/verify_jingle_method.js` and `.venv/bin/python tests/verify_track_flags.py`.

Flag in batches, not one at a time: a flag-set change forces clusters and the transition map to rebuild immediately. History day shards never carry the flag (the page derives the chip from `jingles.json`), so flagging does not re-upload them. `scripts/playlist_explorer.py` reads the same table.

### 🔎 Song stats: "how many times was it played?" (2026-11-30)

Tap any song name on the page (the Now cards, current and previous; top songs; cross-station; history) and a popup shows its stats. **It opens on the station you tapped it on** (a Now card or a history row): plays today, last 7 days, last 30 days and all time on that station, the times it played there today (e.g. 08:12 · 11:40), and when it last played there. Station chips at the top switch to "all stations" or another station; top songs and search open on the station picked in the top pills. In the all-stations view it shows its exact play counts for today (Israel time), the last 7 days, the last 30 days and all time, which stations played it today, when it last played, and a bar per day for 30 days. A top-songs row opens the same popup, with a button for the old "show these plays in History" drill-down. A search box with the same card sits at the top of the Insights tab; the Now tab stays simple.

- **Data:** `docs/data/songs.json`, written by `generate_data.build_song_index()` from every music play in the local mirror (jingles and ads excluded, same as top.json). It is refreshed with the slow aggregates (every 5 min) and covers every song played in the last 30 days (about 17,800 songs, 2.1 MB, 0.75 MB gzipped; per song: counts per day and station, per-station all-time totals and last play, and today's play times).
- **Why not history search:** history search only filters what the browser has downloaded (the last 300 plays plus days loaded by hand), so it undercounts without saying so.
- **Load:** the page fetches `songs.json` once, 4 s after it opens (so a tap answers at once), or sooner on the first tap or search. It is never re-fetched on a poll.

Check it:

```bash
.venv/bin/python tests/verify_song_index.py      # counts per song, Israel day, station
node tests/verify_song_search.js                # search card + tap-a-song popup: loading, matching, exact counts

# The most played song today, straight from the published index
python3 -c "import json;d=json.load(open('docs/data/songs.json'));t=len(d['days'])-1;print(max((sum(r[5][i+2] for i in range(0,len(r[5]),3) if r[5][i]==t),r[0],r[1]) for r in d['songs']))"
```

### ⚡ Reliability and load (2026-11-28)

What changed, why, and how to check it. Every item has a test in `tests/` (see `tests/README.md`).

| Behaviour | Where | Check |
|---|---|---|
| A dropped DB connection never crashes the collector (rollback on a closed connection used to raise) | `supabase_db._rollback_quietly` | `.venv/bin/python tests/verify_db_recovery.py` |
| The mirror never loses late-saved plays: 2 h overlap on every delta plus an id reconcile every 6 h (509 missing rows recovered on 2026-11-28) | `generate_data.sync_mirror` | `.venv/bin/python tests/verify_mirror_sync.py` |
| Headline stats, counts by date, now playing and cross-station come from the mirror, not full-table SQL every cycle (DB time 46 s -> 5 s per 6 min) | `generate_data.stats_from_tracks` and siblings | `.venv/bin/python tests/verify_mirror_stats.py` |
| Publishing runs off the poll loop, so stations are polled every 20 s (was ~140 s, losing plays recognized once) | `updater.publish_async` | `.venv/bin/python tests/verify_updater_poll.py` |
| A proxy result older than 10 min is "nothing heard", not the last song still playing | `updater.STALE_RESULT_SECONDS` | same test |
| One publish at a time (crontab and the collector both publish); a failed publish logs the real error in `detail` | `publish.LOCK_FILE`, `publish._output_tail` | `.venv/bin/python tests/verify_publish_failure_log.py` |
| Ops never turns a failed read into an incident; stale `saving_gap` rows are relabelled `saving_gap_retracted` | `ops_monitor.read_tracks`, `stale_saving_gaps` | `.venv/bin/python tests/verify_ops.py` |

Live checks:

```bash
# Mirror matches the DB (state count == DB count), reconcile time recorded
cat data/mirror_state.json

# Publish outcomes; a failure line now carries "detail" with the cause
grep -a -E '"published"|publish_generate_failed' logs/updater.log | tail -5

# Saved share of plays per station over the 7-day ops window (published data)
python3 -c "import json;d=json.load(open('docs/data/uptime.json'));print({k:v['saved_pct'] for k,v in d['ops']['stations'].items()})"
```

### 🩺 Operations: glitch detection and the daily digest

The old uptime number counted a 5-minute window as "up" if any station logged a song, so it read ~100% while single stations, the host or the collector failed. `scripts/ops_monitor.py` is now the single detector: it reads the raw signals (proxy log heartbeats and capture failures, the collector's systemd journal, host boot times, `logs/publish.log`, tracks recognized vs saved) and records bounded, idempotent incidents in Supabase `system_events` (types `host_down`, `listening_gap`, `saving_gap`, `collector_down`, `publish_failed`, `ops_station_day`; documented in `scripts/ops_model.py`). `generate_data.py` reads only the DB and publishes them as `uptime.json.ops`, which `deep:uptime` renders: a status per pipeline stage, a 7-day strip, listening and saved % per station, and a plain-language incident list. Public text never contains hostnames, paths or raw errors.

```bash
# 1. Preview what the detector would record (read-only, writes nothing).
.venv/bin/python scripts/ops_monitor.py --dry-run --days 7

# 2. Record for real (one-time 7-day backfill; afterwards the hourly timer below).
.venv/bin/python scripts/ops_monitor.py --days 7

# 3. The daily digest (plain Hebrew text, printed; delivery channel not chosen yet).
.venv/bin/python scripts/ops_digest.py

# 4. Verify.
.venv/bin/python tests/verify_ops.py
node tests/verify_deep_uptime.js
```

Hourly schedule (systemd user timer, not installed by default): `~/.config/systemd/user/radio-ops-monitor.service` with `ExecStart=%h/dev/radio-playlist-dashboard/.venv/bin/python scripts/ops_monitor.py --days 2` and `WorkingDirectory=%h/dev/radio-playlist-dashboard`, plus a `.timer` with `OnBootSec=10min` and `OnUnitActiveSec=1h`. Each run reads about 2 days of tracks (~0.75 MB of egress).

### 🐕 Updater watchdog

`scripts/radio-watchdog.sh` runs from cron every 5 minutes on head1. If `radio-updater.service` is inactive it restarts it and records `collector_crash` / `watchdog_recovery` events in Supabase via `scripts/record_event.py` (the dashboard uptime panel reads them). It also checks that `data/tracks_mirror.jsonl` got a track in the last 15 minutes. Silent when healthy; it only writes to `logs/watchdog.log` on a problem. (It previously lived in `~/.hermes/scripts/`, moved here when Hermes was retired on 2026-11-10.)

```bash
# crontab entry (head1)
*/5 * * * * DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus XDG_RUNTIME_DIR=/run/user/1000 /home/barc/dev/radio-playlist-dashboard/scripts/radio-watchdog.sh >> /home/barc/dev/radio-playlist-dashboard/logs/watchdog.log 2>&1

# Verify: a manual run exits 0 and prints nothing while the updater is up
DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus XDG_RUNTIME_DIR=/run/user/1000 scripts/radio-watchdog.sh; echo "exit=$?"
```

## 📻 Stations

| Station | Slug |
|---------|------|
| 🟢 קול השפלה 103.6FM | `kol-hashfela` |
| 🔴 גלגלצ | `galgalatz` |
| 🔵 99FM | `99fm` |
| 🟡 רדיו תל אביב 102FM | `radio-tlv` |
| 🟣 כאן 88 | `kan-88` |
| 🟠 כאן ב | `kan-bet` |
| 🟢 קול הגליל העליון | `galil` |
| 🟢 רדיו דרום 97FM | `radio-darom` |

## 📦 Project structure

```
├── docs/                  # GitHub Pages root — index.html only (the static frontend)
├── scripts/               # updater.py (collector), generate_data.py (aggregates),
│                          #   supabase_db.py (Postgres), supabase_client.py (Storage),
│                          #   publish.py, proxy_manager.py, backfill_history.py,
│                          #   repair_mirror.py
├── data/                  # local track mirror + retry queue (gitignored;
│                          #   Postgres `tracks` is the source of truth)
├── site-data/             # generated aggregates staged for upload (gitignored)
├── supabase_schema.sql    # tables, RLS policies, public Storage bucket
├── .planning/             # Architecture decisions & design notes
└── README.md
```

## 💸 Why $0?

| Instead of… | We use… | Because… |
|---|---|---|
| A cloud VPS | A machine at home | Always-on, already paid for |
| A hosted collector | A machine at home + a local append-only track mirror | The mirror keeps every 20s cycle at ~KB of DB reads instead of ~15 MB, so the collector stays cheap to run; Postgres is the durable source of truth |
| A backend server | Precomputed aggregates in object storage | Nothing to run: the browser reads static gzipped JSON straight from a CDN |
| A paid recognition API | [ShazamIO](https://github.com/dotX12/shazamio) | Free Python wrapper, no API key |
| A private repo | A public repo | GitHub Actions minutes are unlimited on public repos |

**On staying inside the free tier.** Supabase's free plan caps egress, and a
dashboard that re-downloads everything on a timer will eat it. Two things keep it
cheap: files are stored gzipped (~5× smaller, measured), and the page only
refetches a file whose content hash actually changed. An idle tab costs ~1 KB per
30s poll; a tab watching live updates costs a few MB/hour.

## 🔗 Related

- [dotX12/shazamio](https://github.com/dotX12/shazamio) — The Python Shazam wrapper that makes this possible
- [brchn6/radio-kol-hashfela](https://github.com/brchn6/radio-kol-hashfela) — Android/iOS app for Kol Hashfela

## 📝 License

Do whatever you want. Made for the love of radio.
