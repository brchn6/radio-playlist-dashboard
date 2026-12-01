# Tests

Verification for `docs/index.html` (the dashboard frontend) **and** for the
collector-side proxy engine (`scripts/proxy_manager.py`,
`shazamio/shazamio_proxy.py`).

## Why these exist

head1 has **no browser installed**, so the visual pass that the `web-ui-audit`
skill normally does cannot be run here. These harnesses check everything
that *is* objectively measurable from source, and they caught real regressions
during the 2026-09-14 redesign - most importantly **25 inline font-sizes at
9.6-11.5px that silently bypassed a 12px type scale**, which a CSS-only check
could not see.

They drive the real functions from `docs/index.html` inside a Node VM with a DOM
stub, so they test the code that actually ships, not a copy of it.

## Run everything

```bash
cd ~/dev/radio-playlist-dashboard

python3 tests/ui_audit.py                       # source-level UI audit
node tests/verify_nobulk.js                     # search must not bulk-download
node tests/verify_drilldown.js                  # drill-down keeps its filter
node tests/verify_theme.js "" system-light       # theme system, light OS
node tests/verify_theme.js "" system-dark        # theme system, dark OS
node tests/verify_section_tags.js               # section tags vs docs/SECTIONS.md
.venv/bin/python tests/verify_bpm_profile.py    # bpm_key.json profile (song-mode tempo/key)
node tests/verify_deep_clusters.js              # deep:clusters overview + drill-down
node tests/verify_deep_bpmkeys.js               # deep:bpm / deep:keys profile view + fallback
node tests/verify_deep_transitions.js           # deep:transitions sticky station + scoped random/search
node tests/verify_deep_uptime.js                # deep:uptime ops view + legacy fallback
node tests/verify_no_dashes.js                  # no em/en dashes on the page, data dashes normalised
node tests/verify_tooltips.js                   # "?" bubbles stay hidden until opened, in any container
.venv/bin/python tests/verify_ops.py            # ops detector + uptime.json ops block
.venv/bin/python tests/verify_db_recovery.py    # dropped DB connection cannot crash the collector
.venv/bin/python tests/verify_publish_failure_log.py  # failed generate run logs the real error
.venv/bin/python tests/verify_mirror_sync.py     # local track mirror never silently loses rows
.venv/bin/python tests/verify_mirror_stats.py    # headline numbers from the mirror == the SQL they replaced
.venv/bin/python tests/verify_updater_poll.py    # publishing never stalls proxy polling
.venv/bin/python tests/verify_song_index.py      # songs.json counts per song, Israel day, station
node tests/verify_song_search.js                # song stats: search card + tap-a-song popup

# proxy engine (lower-level interpreters, see notes in each file)
.venv/bin/python tests/verify_proxy_healing.py          # frozen proxy is detected + healed
shazamio/.venv/bin/python tests/verify_capture_timeout.py --live   # stalled stream cannot freeze a proxy
```

Every harness exits non-zero on failure, so they chain:

```bash
python3 tests/ui_audit.py && \
node tests/verify_nobulk.js && \
node tests/verify_drilldown.js && \
node tests/verify_theme.js "" system-light && \
node tests/verify_theme.js "" system-dark && \
node tests/verify_section_tags.js && \
.venv/bin/python tests/verify_bpm_profile.py && \
node tests/verify_deep_clusters.js && \
node tests/verify_deep_bpmkeys.js && \
node tests/verify_deep_transitions.js && \
node tests/verify_deep_uptime.js && \
node tests/verify_no_dashes.js && \
node tests/verify_tooltips.js && \
.venv/bin/python tests/verify_ops.py && \
.venv/bin/python tests/verify_db_recovery.py && \
.venv/bin/python tests/verify_publish_failure_log.py && \
.venv/bin/python tests/verify_mirror_sync.py && \
.venv/bin/python tests/verify_mirror_stats.py && \
.venv/bin/python tests/verify_updater_poll.py && \
.venv/bin/python tests/verify_song_index.py && \
node tests/verify_song_search.js && \
.venv/bin/python tests/verify_proxy_healing.py && \
shazamio/.venv/bin/python tests/verify_capture_timeout.py --live && \
echo "ALL SUITES PASSED"
```

`verify_capture_timeout.py` needs the shazamio venv (it imports the real proxy
module, which imports shazamio + librosa). `verify_proxy_healing.py` needs the
repo venv (it imports proxy_manager, which imports supabase_db). Both use their
own scratch ports and never touch a production station or the collector.

## Strongest check: run them against the DEPLOYED file

The suites accept a path, which catches anything lost in the deploy (a stale
build, a failed workflow, a wrong artifact):

```bash
curl -s "https://brchn6.github.io/radio-playlist-dashboard/?cb=$RANDOM" -o /tmp/live.html
python3 tests/ui_audit.py /tmp/live.html
node tests/verify_nobulk.js /tmp/live.html
node tests/verify_drilldown.js /tmp/live.html
node tests/verify_theme.js /tmp/live.html system-dark
node tests/verify_section_tags.js /tmp/live.html
node tests/verify_deep_clusters.js /tmp/live.html
node tests/verify_deep_bpmkeys.js /tmp/live.html
node tests/verify_deep_transitions.js /tmp/live.html
node tests/verify_deep_uptime.js /tmp/live.html
node tests/verify_no_dashes.js /tmp/live.html
```

Also worth checking that the deploy actually shipped what you committed:

```bash
git show main:docs/index.html > /tmp/committed.html
diff -q /tmp/live.html /tmp/committed.html && echo "live == main"
```

## What each one covers

| Suite | Verifies |
|---|---|
| `ui_audit.py` | Every `var(--x)` used is defined (an undefined var invalidates the whole declaration and silently drops styling). Type floor of 12px across CSS, canvas chart fonts **and** inline styles, resolving `rem`/`var(--fs-*)` and taking the last declaration per selector. WCAG contrast for both themes, including text on tinted backgrounds (usage-driven) and on accent fills. Breakpoints at 480/768/1024. Hit areas >= 24px (WCAG 2.5.8) with a warning below 44px, plus a strict 24px check for small affordances (`.sec-tag`) where the 44px comfort target does not apply. Dead CSS classes. Brace balance. Leftovers of the old dark-only palette. |
| `verify_nobulk.js` | A keystroke in the History search downloads **zero** day shards (it once downloaded all of them: ~46 MB, growing ~1 MB/day, and it was the in-flight load the freeze re-entered). Partial results are stated, not implied. `הצג עוד` still loads exactly one older day. No microtask loop (bounded renders). |
| `verify_drilldown.js` | Tapping a top song keeps its filter: the banner renders with the station breakdown and window label, and the time window is actually applied (only the in-window play is listed). ✕ clears it. |
| `verify_theme.js` | Toggle sets and persists the theme; an explicit choice beats the OS; the canvas palette refreshes; the icon offers the opposite theme; and all 8 station colours reach 4.5:1 as text in **both** themes. Run once per OS scenario. |
| `verify_section_tags.js` | The section tags (the English `subject:thing` ids in the corner of every region) match `docs/SECTIONS.md` in both directions, follow the shape, are unique, and sit on the card they name. Drives the real `secTag()`, `renderPills()` and `renderNowPlaying()`, then fires the real click handler to prove id -> clipboard -> toast, including the insecure-context (plain http) fallback. |
| `verify_bpm_profile.py` | The `profile` block of `bpm_key.json` (deep tab): each song resolves to its modal BPM and modal key across its plays (min 3), station stats count plays with the song's values, tempo bands sum to 100 by largest remainder, day parts split at 06/12/18/00 Asia/Jerusalem, 30-day window, `low_data` below 50 plays, and every pre-existing `bpm_key.json` field is still present. Calls the real `build_tempo_key_profile()` and `build_bpm_key()`. |
| `verify_deep_clusters.js` | `deep:clusters` lands on an overview with no click: hero, stat cards, one card per song group with its top songs and a cross-station share bar. Groups that share a dominant station (three were all `radio-tlv`) get distinct names (station + signature artists by plays, escalating to a third artist when the top two tie). Tapping a group opens the drill-down for that group, a refresh keeps it, back returns to the overview; song rows, search and the empty state still work. Synthetic clusters.json fixture. |
| `verify_deep_bpmkeys.js` | `deep:bpm` and `deep:keys` render `bpm_key.json.profile` (per-song modal BPM/key): the hero names the station with the highest fast share / minor share computed from the data, rows are sorted, every 100% bar sums to 100, `low_data` stations get a gray chip, a muted bar and never headline, empty day parts render gray, and with no `profile` the legacy chart and key bars still render. A third argument runs it against a real file: `node tests/verify_deep_bpmkeys.js docs/index.html path/to/bpm_key.json`. |
| `verify_deep_transitions.js` | The Transition Explorer keeps the station the user picked: random (x10 + x50) stays on it and every pick has outgoing transitions there; search is scoped to it and offers one tap to widen; selecting a result, hopping, breadcrumb, back, reset and a refresh all keep it; in 'all' mode a hop keeps 'all'; a song with no transitions on the station shows a plain message and a switch button without switching; no inline onclick; data escaped. Synthetic transition_map.json. |
| `verify_deep_uptime.js` | `deep:uptime` renders `uptime.json.ops`: banner chip matches `ops.overall`, one row per stage with a 7-cell day strip, one card per station, incidents newest first collapsed to 5, an all-station incident reads "all stations", raw event `description` never rendered, unknown statuses gray, an open incident counts up to now; with no `ops` the legacy card renders unchanged. Optional real file: `node tests/verify_deep_uptime.js docs/index.html path/to/uptime.json`. |
| `verify_no_dashes.js` | No em/en dash anywhere in `docs/index.html`; the real `esc()` turns dashes in data text into a hyphen while `escAttr()` keeps the raw value so artist/title lookups still match. |
| `verify_tooltips.js` | The `.help-bubble` / `.tip-pop` hide and show rules are `!important`, so a container rule such as `.bpm-legend span{display:inline-flex}` cannot pin a tooltip bubble open on the page. |
| `verify_ops.py` | The ops detector and `uptime.json.ops`: a reboot is not a station outage (stale pid file / thread id / another station's proxy), a heartbeat gap becomes a listening incident, incidents are bounded and idempotent, a single dark station is visible (the old any-station metric hid it), public text has no hostnames or paths. Round 3 (2026-11-28): an unreadable collector journal makes those days gray `unknown` instead of green; a failed tracks read aborts the run instead of recording every play as lost; a `saving_gap` no longer detected while its plays are still in the logs is relabelled `saving_gap_retracted` (never when the log is gone); a lost minute in a week reads 99.9, never a rounded 100. 69 checks. |
| `verify_db_recovery.py` | A DB connection that drops mid-statement (SSL SYSCALL EOF) makes `_execute` return None and `insert_tracks_bulk` return 0 instead of raising, the next write reconnects, and a failure on a live connection (statement timeout) still rolls back. Before the fix, rollback on the closed connection raised `InterfaceError` and crashed the collector 5 times in Nov 2026. Fake connections, never touches the real DB. |
| `verify_publish_failure_log.py` | A failed `generate_data.py` run (non-zero exit or the 300 s timeout) writes the end of its stdout + stderr into a bounded `detail` field on the `publish_generate_failed` JSON line, so the DB error behind 'track_flags read failed' is visible in `logs/updater.log`; the text failure lines are unchanged and `ops_monitor.parse_publish_runs` still counts one failed run each; a second publish while one holds `data/.publish.lock` is skipped at once and not counted as a failure. |
| `verify_mirror_sync.py` | `sync_mirror` re-reads a 2 h overlap so a late-saved play is not skipped, a periodic id reconcile (every 6 h) recovers anything later, a failed id read drops nothing and is retried, repeated syncs never duplicate lines, and the state file keeps `last_prune` / `last_reconcile` (it used to be overwritten every cycle, so prune re-read the full mirror each run). Fake DB, temp mirror. |
| `verify_mirror_stats.py` | The headline stats, 45-day counts by date, now-playing per station and the cross-station ranking are computed from the mirror and reproduce the SQL they replaced: case-folded distinct counts with NULLs skipped, UTC dates, MAX(id) per station, exact-text groups ranked by stations then plays with stable tie order. Checked once against live SQL on 2026-11-28: identical except the order of tied cross-station rows. |
| `verify_updater_poll.py` | Runs the real `updater.main()` with fake proxies and a slow fake publish: polling keeps its interval while a publish runs, only one publish runs at a time and the next starts when it ends, `publish_async()` returns at once, and `RETENTION_DAYS` defaults to 36500 like the service; a proxy result older than `STALE_RESULT_SECONDS` (10 min) counts as nothing heard (a dead stream used to read as the last song playing for 16 h). Before, the inline publish (~2 min) stretched polls to ~140 s against proxies that replace their result every 60 s, losing 1-5% of plays. |
| `verify_song_index.py` | Runs the real `generate_data.build_song_index()` that writes `songs.json`: "today" is the Israel calendar day (22:30 UTC counts on the next day), per-day and per-station counts are exact, plays older than 30 days count only toward the all-time total, songs with no play in 30 days are left out, case variants are one song (same `song_key` as top.json) shown with the newest spelling, rows are ordered by plays, and an unknown station slug cannot crash it. Per station it also checks all-time plays, the last play on that station, and today's play times (Israel day, oldest first). |
| `verify_song_search.js` | Drives the real song-stats functions with a fetch spy. Search card (`insights:song-search`, first card of Insights; the Now tab has no search box): `songs.json` is never fetched on a poll; every query word must match (case, Hebrew niqqud and punctuation ignored); one match opens the card with exact today / 7 / 30 / all-time counts and today's station split; an index built yesterday shows 0 today and shifts the week; at most 8 rows plus "and N more"; no match and a failed load each say so (never a fake 0); Shazam text is escaped. Popup (`song:card`): song names on the Now cards (current and previous) are buttons carrying the raw artist/title; a tap opens that song's counts (case-insensitive `song_key` lookup); unknown, jingle and not-loaded songs say so; ✕, backdrop and Escape close it; a top-songs row opens it and its history button runs the old drill-down with the row's time window. Same station first (2026-12-01): a song tapped on a Now card or history row opens filtered to that station (today / 7 / 30 / all-time on that station, its last play there, today's play times there, its bar strip); station chips switch to all stations and back; a song never played there says so; top songs and search follow the top station pills. The fixture ends on the real Israel date, so rendered cards are deterministic on any day. |
| `verify_capture_timeout.py` | A stalled stream (accepts the connection, then goes silent) cannot freeze a station loop: ffmpeg gives up on its own via `-rw_timeout`; if it will not, the Python `CAPTURE_TIMEOUT` kills it; a cancelled capture leaves no orphan ffmpeg; and a healthy stream still captures exactly the expected WAV. This is the bug that cost radio-darom 5h19m of airtime on 2026-09-15. |
| `verify_proxy_healing.py` | `_loop_verdict()` tells frozen from mid-backoff from never-started; a genuinely frozen proxy (bounds disabled, stalled stream) is reported stale even though its HTTP server answers; `start_one()` restarts it (not `already_running`), the restart is bounded by the cooldown, it is recorded as a **bounded outage** for the uptime panel, and a healthy proxy is left alone. |

## Proxy engine specifics (what these two protect)

`proxy_manager.py health` and the 2-minute `radio-proxies-heal.timer` used to
prove only that a PID existed and a port answered. On 2026-09-15 radio-darom's
station loop blocked inside a stalled ffmpeg read for 5h19m: `/health` returned
`ok` the whole time, and the heal sweep kept logging `already_running`. Two
things now prevent that class of failure:

1. **Bounds in the proxy** (`shazamio/shazamio_proxy.py`): `-rw_timeout` on ffmpeg's
   socket, a `CAPTURE_TIMEOUT` backstop that kills the child, a `CYCLE_TIMEOUT`
   on the whole iteration, and a `last_loop_at` heartbeat in `/current`.
2. **A staleness net in the manager** (`proxy_manager.py`): `loop_status()`
   reads the heartbeat, `start_one()` restarts a proxy whose loop has been
   silent for `RADIO_PROXY_STALL_SECONDS` (default 420s, i.e. 7 minutes, one
   restart per `RADIO_PROXY_RESTART_COOLDOWN` = 600s), and records a bounded
   `proxy_crash` so the frozen window appears as dead air on the dashboard.
   Because both heal paths (the 2-minute timer and the 15-minute
   `health_check.py`) shell out to a fresh `proxy_manager`, this net is live as
   soon as the file is on disk, with no restart of the running fleet.

## What these CANNOT check

They are source-level, not rendering. They cannot tell you whether the result
**looks** good: spacing rhythm, whether light mode is too bright, whether a chart
feels crowded, hover feel, or how any of it reads on a phone. That needs human
eyes on a real device:

- public: <https://brchn6.github.io/radio-playlist-dashboard/>
- Tailscale preview from head1: `python3 -m http.server 8099 --directory docs`
  then open `http://100.93.8.110:8099/`

Two specific blind spots, both visual-only:

- **Section tags on a phone.** The suites prove the tags exist, are labelled and
  copy correctly, but not that a tag clears the Hebrew title it sits next to at
  a real viewport width. At or below 768px every tag becomes a flow line (that
  rule is in the stylesheet), which is the mitigation; confirm it on a device.
- **Tag overlap inside the sticky bar.** `shell:stations` rides in the pill row,
  so on a desktop width where the pills exactly fill the row it adds one wrap.
  Nothing in a source-level audit can see that.

The token system means a change to one value (say `--sp-4`) moves everywhere
consistently, so tuning after a look-and-feel review is cheap.
