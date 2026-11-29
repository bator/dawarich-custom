# Plan: the transit code as a standalone service

Status: proposal (2026-11-29), nothing built yet. Goal: Dawarich in CT 139 runs **vanilla**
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
6. **Cutover.** Repoint the pve crons (`dawarich-gtfs-feed-sync.sh`, `dawarich-gtfs-mav-pfaedle.sh`),
   the Atlas source sync, the HA/MOTIS readers and the Discord bot to CT 154; stop the GTFS jobs in
   CT 139. Then a vanilla Dawarich update without `restore_custom.py`.
7. **Clean-up (each with its own OK).** Drop the custom tables from the Dawarich DB after a PBS
   backup (frees ~8.6 GB plus derived tables), remove the restore hook from the community-scripts
   update path, archive `dawarich-custom`, update the vault notes (`Homelab/Dawarich-custom.md`,
   a new `Homelab/Transit.md`).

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
