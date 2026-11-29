# Plan: the transit code as a standalone service

Status: decisions 1a, 2, 3 (replication) and 4 (pve) accepted 2026-11-29; step 0 done (results
below); step 1 done (CT 154 runs the skeleton at https://transit.local.crusand.org
with Keycloak login, repo OneDev `transit`); steps 2 and 3 done, step 4 (parallel run) running since 2026-11-29, step 5a (pages ported) done, steps 6 (cutover) and 7 (clean-up) done on 2026-11-29: transit is the live system, CT 139 runs vanilla Dawarich, this repo is retired (results below). Goal: Dawarich in CT 139 runs **vanilla**
(no `ours/`, no `patches/`, no `restore_custom.py` after upgrades), and everything this repo adds
lives in its own LXC with its own database and web UI.

## What is being moved (measured 2026-11-29)

| Part | Size |
|---|---|
| Custom files (`files/`) | 222 files, ~21 500 lines Ruby/JS/ERB/rake/Python |
| Patched upstream files (`ours/`) | 27 (routes, navbar, settings nav, `User`, Sidekiq config/schedule, the MapLibre map JS, three track tile queries, tracks tile controller, Gemfile, Tailwind config) |
| Custom migrations | 21 |
| GTFS tables in the Dawarich DB | ~8.6 GB of the 22 GB database (`gtfs_stop_times` 7.3 GB, 24.9 M rows) |
| Derived tables | `transit_segments` 223, `transit_segment_points` 129 545, `transit_walk_legs` 2 600, `track_pick_copies` 22 770, `track_mode_corrections` 207, corridors, Discord settings/messages, `gtfs_user_states` |
| `points` (read source) | 13 GB, 4.03 M rows |

The 27 patches are the upgrade pain; the 222 custom files merge without conflict. A standalone
service removes both, at the price of porting the coupling layer described below.

## Where the code touches Dawarich today

Read-only use is easy to move. These are the parts that **write into Dawarich or extend its UI**
and therefore need a decision:

| Feature | What it does inside Dawarich | Upstream hook used |
|---|---|---|
| Track pick (`TrackPick::Copier`, `GtfsPoints`, `Hider`) | `INSERT INTO points` copies into user 2, sets `points.anomaly` on the replaced points, enqueues `Tracks::ParallelGeneratorJob`, `Stats::CalculatingJob` | raw SQL + internal jobs |
| Accuracy gate | flips `points.anomaly`, regenerates tracks | internal jobs |
| Corridors snapper | rewrites `tracks.original_path` / `distance`, bumps `Tracks::TileEpoch` | `update_columns` on `tracks` |
| Track modes, mode corrections | `Tracks::Reprocessor.reprocess`, `TileEpoch.bump` | internal service |
| Track cutouts | hides the raw GPS line under rides/walks on `/map/v2` | patched `VectorTileQuery`, `SpeedVectorTileQuery`, tiles controller, map JS |
| Directions panel (Atlas) | button and panel on `/map/v2` | patched map JS and views |
| `/transit/*` pages, settings tab, navbar links | Dawarich layout, login, API key | patched routes, navbar, settings nav |
| `transit_segment_points` | FK to `points.id` | own migration |

Dawarich 1.24 exposes no API for any of the write rows except point creation
(`POST /api/v1/points`, GeoJSON `locations`), `mark_valid` (anomaly → false only) and a full
per-user/year recalculation (`POST /api/v1/recalculations`). Webhooks only carry geofence
`enter`/`leave`, so new points cannot be pushed to us; the service has to pull them.

## Target architecture

```
                 LAN, read-only                        HTTPS, Keycloak OIDC
CT 139 Dawarich ───────────────► CT 154 transit ◄──────────── browser / phone
  Postgres 17       logical         Rails 8 app (web + worker)   transit.local.crusand.org
  points, users     replication     Postgres 17 + PostGIS         (Traefik CT 113)
  (publication)     (column list)   GTFS, segments, walk legs
                                    replicated points/users
                                    Discord bot (systemd)
                                         ▲
pve cron feed sync / MÁV pfaedle ────────┘  (target CT changes 139 → 154)
Atlas (minipc), MOTIS (CT 148) ─── read feeds / used for directions, as today
```

- **CT 154 `transit`, 192.168.1.154** (VMID 154 is free), on **pve** (8 CPU, 10.4 GiB RAM free
  on 2026-11-29; minipc has 5.6 GiB and already carries CT 139 and the MOTIS import peak).
  Resources: 4 cores, 4 GiB, disk sized after step 0's replica measurement (GTFS alone is 8.6 GB).
  Backup in the 03:00 PBS job; not HA-managed.
- **Stack: Ruby/Rails 8**, not a rewrite. The matcher, SegmentWriter, importer, 39 tests,
  `gtfs_match_cases.yml` and the 90-day replay are Ruby and validated; they move with namespace
  and model changes only. Rewriting them in another language would throw that validation away.
  Same Ruby as Dawarich (4.0.x), Sidekiq + Redis, Tailwind/DaisyUI + Stimulus + MapLibre, so the
  `/transit` views port with layout changes rather than redesign.
- **Points in: PostgreSQL logical replication** of `points` (column list: `id, user_id, timestamp,
  lonlat, accuracy, altitude, velocity, tracker_id, anomaly, raw_data`, final list fixed in step 0)
  and `users` (`id, email, settings` subset). Matching then runs on local tables at full speed and
  never loads CT 139. Requires `wal_level = logical` on CT 139 (Postgres restart) and a
  replication role restricted to the publication.
  - Fallbacks if replication is rejected: a read-only role querying CT 139 directly (simplest,
    but every match/replay hits the Dawarich DB), or `GET /api/v1/points` polling (stable
    contract, too slow for backfills of 4 M points).
- **Writes into Dawarich: none by default.** The service becomes a read-only consumer; what it
  used to change in Dawarich it shows in its own map instead (see decisions 1–2).
- **Login:** Keycloak OIDC client `transit` (same realm as Dawarich). Users are mapped to
  Dawarich user ids by e-mail from the replicated `users` table.
- **Map:** own `/map` page in the service: raw GPS line from the replicated points with the
  cutouts applied server-side, rides on timetable shapes, walk legs, corridor-snapped lines,
  directions panel through Atlas. Basemap stays Geoapify OSM-carto.

## Decisions needed

1. **Track pick.** (a, recommended) display-only: the service merges the phone and logger
   tracks in its own timeline and map; Dawarich keeps each device's raw points. The 22 770
   copies already in Dawarich's `points` stay as they are (no point is deleted). (b) keep writing
   copies through `POST /api/v1/points` with user 2's API key, plus a column-restricted grant
   (`UPDATE (anomaly, updated_at) ON points`) for hiding, and a recalculation call afterwards; this
   keeps Dawarich's own stats merged, but it is a direct write into Dawarich's DB again, only
   without a code patch.
2. **Dawarich's own `/map/v2` loses** the cutouts, the corridor-snapped lines, corrected track
   modes and the directions button; it shows plain upstream tracks. Recommended: accept it, the
   service's map replaces these. The alternative is keeping a small patch set, which defeats the goal.
3. **Points ingest:** logical replication (recommended) vs direct read-only queries vs API.
4. **Node:** pve (recommended) vs minipc.

## Steps

Each step ends in something checkable; nothing in CT 139 changes before step 6.

0. **Verify the assumptions (read-only).** Which `points` columns the matcher, coverage, device
   reports and track pick read; replica size of that column list; WAL growth a slot would cause on
   CT 139 (15 GB free on its 50 GB rootfs); whether `POST /api/v1/points` keeps `raw_data`
   properties and `tracker_id` (only matters for decision 1b); every consumer of the GTFS
   tables outside this repo (pve crons, Atlas sync on minipc, HA, MOTIS, Discord bot).
1. **Skeleton.** New OneDev repo `transit`, Rails 8 app, CT 154 via community-scripts Debian LXC,
   Postgres 17 + PostGIS, Redis, systemd units (web, worker, Discord bot), Traefik router
   `transit.local.crusand.org`, Keycloak client, smoke test of the login.
2. **Port the core without UI.** Models and migrations (squashed into one schema), GTFS
   importer/registry/sync, matcher, SegmentWriter, walk legs, corridors, track modes as pure
   derived data. `Point` becomes a read-only model on the replica; the `transit_segment_points`
   FK is replaced by a cleanup job (a replicated table cannot guarantee the referenced row).
   Gate: the 39 tests and `gtfs:match_cases` give the same 61/8/37 as in CT 139.
3. **Data in.** Publication on CT 139 + subscription on CT 154 (step needing the Postgres restart
   on CT 139, done with an OK and after a PBS snapshot). `pg_dump` of the custom tables from the
   Dawarich DB into CT 154 with ids kept, so existing rides, Discord message links and the backup
   timetable versions survive (a fresh import would lose the dropped versions, K4).
4. **Parallel run.** The service runs its own 03:00 match on the replica while CT 139 keeps
   running; a daily diff of `transit_segments` (user, feed, trip, start, end) between the two must
   be empty for 7 consecutive days. The 90-day replay is run on CT 154 too and must match.
5. **UI.** Port the `/transit` pages, settings and the Discord settings page to the service's
   layout; build the service map (decision 2). Preview first, logged-in smoke on every page.
6. **Cutover.** Repoint every consumer in the step 0 table to CT 154: the 11:30 MÁV chain, the
   gtfs-scan, track pick (one cron, not two), the weekly report's transit part, the Atlas sync,
   the Discord bot. Move the out-of-repo scripts into the `transit` repo. Stop the GTFS jobs in
   CT 139, then run a vanilla Dawarich update without `restore_custom.py`.
7. **Clean-up (each with its own OK).** Drop the custom tables from the Dawarich DB after a PBS
   backup (frees ~8.6 GB plus derived tables), remove the restore hook from the community-scripts
   update path, archive `dawarich-custom`, update the vault notes (`Homelab/Dawarich-custom.md`,
   a new `Homelab/Transit.md`).

## Step 0 results (2026-11-29, read-only)

### What the code reads from Dawarich

- **`points`, 17 columns:** `id, user_id, timestamp, lonlat, accuracy, velocity, tracker_id,
  anomaly, anomaly_override, track_id, import_id, source_id, topic, battery, city, country_name,
  created_at`. The last six only feed the device report and the coverage card.
- **`raw_data` is not needed.** Its only use is `raw_data ? 'track_pick'`, and those 50 436 points
  are exactly the 22 770 `track_pick_copies.target_point_id` plus the 27 666 points with
  `tracker_id = 'track-pick-gtfs'`. With decision 1a no new ones are written, so the set is fixed.
- **`geodata` stays out.** It averages 1 504 bytes per row and is most of the 13 GB.
- **Small upstream tables:**
  - `point_sources` (120 rows);
  - `tracks` (`id, user_id, start_at, end_at, dominant_mode`, 24 742 rows);
  - `track_segments` (`id, track_id, transportation_mode, start_at, end_at`, 60 208 rows);
  - `visits` (`id, user_id, place_id, status, started_at, ended_at, deleted_at`, 17 074 rows;
    track pick segments);
  - `places`, `tags` and `taggings` (privacy zones). Their exact columns are fixed in step 2.
- **`users`: only `id, email`.** Do not replicate `settings`: it holds third-party keys
  (`airtrail_api_key`, `immich_api_key`, `photoprism_api_key`), and `encrypted_password`,
  `api_key` and the OTP columns are on the same row. The GTFS keys (`gtfs_enabled` for 7 users,
  `gtfs_feed_keys`, `gtfs_min_confidence`) and `timezone` are copied once into the service's own
  settings table and edited there from then on.

### Replica size

- The 17 columns average 120 bytes per row (1 % sample, 38 260 rows). Times 3 839 057 rows,
  that is about 0.46 GB of column data.
- Calculated, not yet measured: tuple overhead plus the needed indexes (`user_id, timestamp`;
  `lonlat` GiST; pkey) come to about 1.5 GB. The real figure is measured after the initial sync
  in step 3.
- CT 154 disk: 40 GB on `local-lvm` (pve, 355 GB free). Contents: GTFS 8.6 GB, the replica,
  the derived tables, and headroom for a feed import that keeps the backup version.

### WAL on CT 139

- **Settings today:** `wal_level = replica`, `max_replication_slots = 10`,
  `max_wal_senders = 10`, `max_wal_size = 1GB`, **`max_slot_wal_keep_size = -1` (unlimited)**.
- **WAL rate:** `pg_stat_wal` shows 470 GB in 52.2 days since 2026-10-08, an average of
  **9.2 GB/day**. The 1.24 backfills (country names over all points, velocities) are in that
  average; all Sidekiq queues were empty on 2026-11-29.
- **Updates dominate, not inserts:** the `points` counters show 20.3 M updates against 224 k
  inserts (about 4 900 new points a day in the last 7 days). Logical replication ships every
  UPDATE of a published table, even when only an unpublished column (e.g. `geodata`) changed.
- **Consequence:** CT 139 has 15 GB free. A stalled subscriber with an unlimited slot fills that
  disk in under two days at the average rate and stops Dawarich's Postgres. Step 3 therefore
  sets `max_slot_wal_keep_size` (proposed 6 GB) together with `wal_level = logical`, and adds a
  slot-lag alert. An invalidated slot only costs a fresh initial sync.
- **Baseline for a clean 24 h rate:** LSN `B9/C18E40D8` at 2026-11-29 09:21. To be measured
  again before step 3.

### Consumers outside this repo

| Where | What | Uses |
|---|---|---|
| pve cron 11:30 `hungarian-transport-mav-daily.sh` | GitHub MÁV build → `dawarich-gtfs-mav-pfaedle.sh` | `gtfs:import_file[mav]` in CT 139, `/opt/dawarich/gtfs-transit` |
| pve cron Sun 23:00 `hungarian-transport-gtfs-scan.py` | HA transport feed scan | CT 139 GTFS files |
| pve cron 05:40 `dawarich-track-pick` | `pve-ct-exec 139 track-pick-daily.sh` | CT 139 `/opt/dawarich/track-pick` |
| CT 139 root crontab 05:10 | the same `track-pick-daily.sh` | it runs **twice a day**; the 05:40 run finds "Már eldöntve" and posts nothing |
| pve cron Mon 09:00 `dawarich-weekly-report.py` | weekly report | `http://192.168.1.139:3000` |
| pve `cron-report-obsidian.py` | daily cron report | probes the CT 139 restore and backfill logs |
| minipc `atlas-gtfs-sync.timer` (05:00), `atlas-gtfs-refresh.timer` (Sun 01:30) | Atlas transit sources | Dawarich's enabled feeds |
| CT 139 `/opt/dawarich/scripts` | `gtfs-feed-sync.py`, `fetch-mav-gtfs.py`, `extract-pfaedle-tar.py`, `motis_client.rb`, old `apply-*.rb` snap scripts | not in any repo |
| CT 139 `/opt/dawarich/accuracy-gate`, `/opt/dawarich/track-pick` | state of the accuracy gate and track pick | not in any repo |
| CT 139 `/opt/dawarich-osrm` | marked `DISABLED`, but its `dawarich-osrm-restore.path` (watches `.app_version`) is the upgrade hook that ran the restore on 2026-11-28 | step 7 removes it |
| CT 139 dirs | `gtfs/` 1.2 GB, `gtfs-feeds/` 325 MB, `gtfs-transit/` 134 MB | moved or dropped in step 6/7 |

The 03:30 feed-sync and 04:20/05:30 MÁV cron lines are gone (merged into the 11:30 job on
2026-11-15; `Gtfs::SyncAllFeedsJob` downloads the feeds itself). The MOTIS refresh scripts were
removed from pve on 2026-11-12. The `dawarich-gtfs-feeds` skill still describes the old chain.

## Step 2 results (2026-11-29)

- **Ported:** 151 files from `files/` (models, services, jobs, queries, serializers, rake tasks,
  feed/match-case/Discord configs, locales) into `transit` (`9ff58ab`). Rails eager load is clean.
- **Left out (they wrote into Dawarich; decisions 1a and 2):**
  - `AccuracyGate` (job, rake);
  - `TrackModeCorrections`, `Gtfs::TrackModes` (job, `gtfs:track_modes`);
  - `Corridors::Snapper` (snap job, `corridors:snap`/`revert`).
- **Kept with writes switched off:** the track pick writers `TrackPick::Copier`, `GtfsPoints` and
  `Hider` stay, because the Discord pick flow and its tests use them. `TrackPick::Writes.enabled?`
  is false, so their write methods return "nothing done".
- **Dawarich tables become read-only replica models:**
  - `User` (id, email, admin, status, names, deleted_at), `Point` (17 columns), `Track`,
    `TrackSegment`, `Visit`, `Place`, `PointSource`, `Tag`, `Tagging`. They raise on any write.
  - The login model is `Account` (table `accounts`). `current_user` is the linked Dawarich `User`.
  - `users.settings` keys live in `transit_user_settings.data`.
  - `Users::PrivacyZones` is reimplemented. Same algorithm, but seeded with this app's secret, so
    the circle centres differ from Dawarich's.
- **Schema:**
  - The transit tables are the CT 139 `pg_dump -s` (`db/sql/20261129_transit_tables.sql`).
  - Foreign keys to users, points and tracks are dropped, because logical replication does not
    fire them.
- **Gems added:** `chunky_png`, `csv`, `websocket-driver`, `with_advisory_lock`, all at the
  CT 139 versions.
- **Tests (`bin/transit-tests`):** 39 runs, 0 failures, 5 errors, 3 skips. All 8 need the
  Dawarich users (track pick target and source accounts), so they wait for the replica in step 3.
  The CT 139 baseline is 39/39.
- **Import check:** `gtfs:import[szekesfehervar]` took 19 s for version 1 (54 655 stop times,
  2 674 trips, 430 stops, 110 shapes).
- **Step 3 must replace the GTFS tables wholesale:** `gtfs:seed_feeds` created the feed rows
  here, so their ids differ from CT 139's.
- **Not wired yet:** the Sidekiq cron schedule is empty, so nothing runs on its own before
  step 4.

## Step 3 results (2026-11-29)

- **Before the change:** PBS snapshot `ct/139/2026-11-29T09:00:56Z` (5 min 12 s).
- **CT 139 Postgres:**
  - `wal_level = logical`, `max_slot_wal_keep_size = 6GB`,
    `listen_addresses = 'localhost,192.168.1.139'`;
  - role `transit_repl` (LOGIN REPLICATION, read-only by default, SELECT on the published and
    transit tables);
  - one `pg_hba` line for 192.168.1.154.
  - Restarted at 10:06. Postgres came back in 12 s; `dawarich-web`, `-web-local`, `-worker` and
    the GTFS Discord bot restarted with it (`Requires=postgresql.service`).
  - Health 200, logged-in smoke 16/0.
- **Replication:** publication `transit_pub` (9 tables, column lists) feeds subscription
  `transit_sub`. Initial sync done: 3 839 060 points, the same as the source.
  - Replica `points`: 1 369 MB with indexes (600 MB heap), as calculated in step 0.
  - Transit database 7.4 GB.
- **Transit tables:** copied with one `pg_dump --data-only` snapshot in 317 s. All 18 row counts
  equal CT 139's.
- **Settings and logins:**
  - `transit_user_settings` seeded from the GTFS, timezone and coverage keys of
    `users.settings`, no third-party keys;
  - the Keycloak account linked to Dawarich user 2.
- **Tests:** `bin/transit-tests` 39/39, 128 assertions, the same as CT 139.
- **`gtfs:match_cases`:** 66/74 on both CTs, with the same 8 failing cases. Two causes had to be
  removed first:
  1. PostGIS/GEOS/PROJ versions: CT 154 had the Debian builds. It now uses the same pgdg builds
     as CT 139 (PostGIS 3.7.0, GEOS 3.15.1, PROJ 9.9.0); the bootstrap installs them.
  2. The track pick hide logs. `MatchCases` uses `state/hidden-*.jsonl` to match picked days on
     the original points. The state dir is copied to `/opt/transit/track-pick/state`, and the
     path comes from `TRACK_PICK_DIR`. This one alone explained the 2 extra failures.
- **Slot watch:** pve cron `transit-replication-check` every 15 min. Discord only on change.
  First run `RESULT=OK`, retained WAL 14 kB, 6 GB of slot headroom.
- **Seen on the way:** `volan-bus-delay-grows-in-jam-logger` (2026-11-25) fails on both CTs.
  - Cause: the Volánbusz timetables kept now start on 11-28 and 11-29 (K4: active plus one
    backup, each daily version starting on its download day), so no timetable covers 11-25.
  - The kept live ride is unaffected.
  - Fix: give the case `feed_key: volanbusz`, so it is skipped as `no_timetable` instead of
    graded.

## Step 4 setup and first results (2026-11-29)

- **CT 154 runs CT 139's schedule** (matching 03:00, feed sync 03:30, walk legs hourly,
  corridors weekly), without track modes and corridor snap.
- **Kept quiet:** Discord is switched off in the copied `gtfs_discord_settings` and there is no
  bot token. Track pick has no `ENABLED` file.
- **Non-secret `gtfs.env` keys** were copied by name.
- **App time zone set to UTC, as in Dawarich.** Users without a timezone setting get UTC days on
  both sides; this would have shifted users 4–7 otherwise.
- **MÁV:** the pve 11:30 chain also imports into CT 154 after CT 139 succeeded
  (`bin/import-mav`). A CT 154 failure only warns.
- **Parity gate:** pve cron `transit-parity-check` at 12:45.
  - It runs the matcher dry for yesterday on both CTs (`script/parity_day.rb`) and compares
    user, feed, trip, start, end and confidence.
  - Stored rides are compared for information only, because reviews happen on CT 139.
  - Discord on a difference, on recovery, and at 7 clean days.
- **90-day replay (2026-08-31 .. 11-28):** 90 days, 0 with a difference, 81 rides found by both
  matchers. The plan's "90-day replay must match" condition is met.
- **Still to come:** 7 clean days in a row from the daily check (first run 2026-11-30 for
  11-29, so the earliest finish is the 2026-12-06 run). The first real run of the CT 154 MÁV
  import is the next MÁV change at 11:30.

## Step 5a: pages ported (2026-11-29)

- **Ported pages:** `/transit` (rides), `/transit/stats` (overview: network, punctuality,
  savings, commute), `/transit/coverage`, `/transit/feeds`, `/transit/discord` and
  `/settings/transit`. They keep their Dawarich look and run in the service's own layout
  (transit `2d4dc0d`).
- **Old links still work:** `/transit/commute`, `devices`, `punctuality` and `savings` redirect
  to their sections, as in Dawarich.
- **Replaced Dawarich pieces:**
  - `authenticate_user!`/`authenticate_admin!` now require a login linked to a Dawarich user
    (admin pages: a Dawarich admin);
  - `shared/page_header`;
  - `rails_icons` with the same Lucide subset;
  - importmap, Turbo and Stimulus;
  - MapLibre 6.16.0 from `public/maplibre`;
  - the basemap module: `TRANSIT_BASEMAP_URL`, the same Atlas Geoapify style Dawarich uses for
    user 2.
- **Data changes:**
  - Settings are written to `transit_user_settings`.
  - Coverage and device reports recognise track pick points through `track_pick_copies` and
    tracker `track-pick-gtfs` (`Gtfs::TrackPickPoints`), because `raw_data` is not replicated.
- **Checks:**
  - `script/smoke_logged_in.rb`: 10 paths (plain and Turbo-Frame), 0 failures, no missing
    translations.
  - Screenshots desktop and 375 px in `~/Git/temp/transit-ui-20261129/`.
  - Not checked in the app's browser pane: the WebGL network map (the pane has no WebGL).

## Step 5b: day map (2026-11-29)

- **Decision:** Bator picked "daily timeline + map" and accepted the preview.
- **What was built:** `/transit/map` (transit `84e632d`). It covers what decision 2 took off
  Dawarich's map:
  - rides on the timetable line;
  - walks;
  - the raw GPS cut under them;
  - stays from Dawarich visits.
- **Atlas Caddy (CT 146)** now allows the transit origin for the Geoapify style and tiles
  (Bator's OK).
- **Ported later the same day (transit `19facab`):**
  - the Atlas directions panel, now session-authenticated;
  - the corridor layer.
  - CT 154 joined the Atlas LAN allowlist (Bator's OK), which the parallel run's walk snapping
    needed too.
  - Smoke: 14 paths, 0 failures.
- **Next:** step 6 (cutover) after 7 clean parity days, at the earliest with the 2026-12-06
  run.

## Step 6: cutover (2026-11-29)

- **Bator's call:** cut over before the 7 clean parity days (90-day replay: no difference).
- **Before:** track pick display built first (`TrackPick::Plan`). The pick now saves a plan and
  the day map shows the picked device; nothing is copied into Dawarich. The corridor band was
  taken off the day map at Bator's request.
- **Moved to CT 154:**
  - the Discord bot (`transit-discord-bot.service`);
  - the daily track pick (pve 05:40 → `bin/track-pick-daily`; CT 139's 05:10 line commented
    out);
  - the MÁV import (`DAWARICH_MAV=1` restores the old CT 139 import);
  - the Atlas feed sync (minipc, over SSH to pve).
- **CT 139:**
  - PBS `ct/139/2026-11-29T11:15:19Z`;
  - `uninstall_custom.py`: 27 files back to pristine 1.24.0, 222 removed, backup
    `/var/lib/dawarich-custom/backup/20261129-122011-uninstall/`;
  - 6 Sidekiq cron jobs removed;
  - restore hook `dawarich-osrm-restore.path` disabled;
  - logged-in smoke 22/0.
- **Parity cron:** disabled.
- **Rollback of the cutover:**
  1. Run `restore_custom.py` in CT 139 (it writes the overlay back) and re-enable the path unit.
  2. Switch the Discord DB setting on there and off in CT 154; start the old bot, stop the new
     one.
  3. Revert the pve and minipc scripts from their `.bak-20261129-*` copies.
- **Open (step 7):**
  - drop the custom tables in CT 139 (about 8.6 GB GTFS plus the derived tables);
  - consider dropping `wal_level` back only if replication is ever removed (it is still needed);
  - archive this repo;
  - a public name for transit, so that Discord links work away from home.

## Step 7: clean-up (2026-11-29)

- **CT 139 database:**
  - The 18 custom tables (GTFS, rides, walk legs, corridors, track pick copies, Discord) were
    dropped.
  - Their 21 `schema_migrations` rows were removed.
  - The custom index `index_points_live_on_user_id_timestamp` (905 MB, coverage) was dropped
    concurrently. Vanilla Dawarich uses `index_points_on_user_id_timestamp_lonlat`; the
    migration in this repo can rebuild it.
  - Size: 22 GB → 13 GB; CT 139 rootfs 69 % → 48 %.
  - The data is in PBS `ct/139/2026-11-29T11:15:19Z`, and its live continuation is in CT 154.
- **Checks:** Dawarich health 200, logged-in smoke 22/0, no pending migrations; publication
  `transit_pub` intact, replication OK.
- **This repo:** retired (README banner, tag `retired-2026-11-29`).
- **Left as they are in CT 139** (no further use; can be removed or archived later):
  - `/opt/dawarich/gtfs` (1.2 GB), `gtfs-feeds` (325 MB), `gtfs-transit` (134 MB);
  - `/opt/dawarich/scripts`, `track-pick`, `accuracy-gate`, `gtfs.env`;
  - `/opt/dawarich-osrm`, the `/opt/dawarich-custom` clone;
  - the disabled units `dawarich-gtfs-discord-bot` and `dawarich-osrm-*`.
- **Not done:** a public name for transit, so that Discord links work away from home. It needs a
  separate decision (Cloudflare tunnel plus Keycloak).

## Rollback

Until step 6 nothing in CT 139 changes except the publication (drop it, set `wal_level` back).
After step 6 the CT 139 overlay is still installed until step 7, so re-enabling its Sidekiq
schedule restores the old behaviour; the custom tables are not dropped before the service has run
alone for an agreed period.

## Risks

- A Dawarich upgrade that changes `points` columns breaks the subscription (the replica column
  list is the new coupling point; far smaller than 27 patched files, but it exists). Check the
  release notes for `points` migrations before each upgrade.
- An unused replication slot retains WAL on CT 139; monitor slot lag and alert on it.
- Feature loss in Dawarich's own UI (decision 2) is permanent unless patches return.
