# Syncing from Garmin Connect

miles can sync activities from Garmin Connect instead of Strava, through
Garmin's official **Personal API**. It serves your own data with a personal API
key, with no developer program application, no OAuth app and no webhook.
Design record: [`adr/0012-garmin-connect-source.md`](../adr/0012-garmin-connect-source.md).
Request policy and volume: [`external-services.md`](external-services.md#garmin-connect-personal-api).

## Setup

1. Create a personal API key in Garmin Connect:
   [connect.garmin.com/app/settings/personalApiToken](https://connect.garmin.com/app/settings/personalApiToken).
2. Add it to `.env` (or the file `MILES_ENV_FILE` names) and select the source:

   ```
   MILES_SOURCE=garmin
   GARMIN_CONNECT_API_KEY=...
   ```

3. Restart whatever runs miles so it reads the new environment. With Docker
   Compose (`env_file: .env`), the variables are read when the container is
   created, so recreate it: `docker compose up -d --build`. A rebuild is needed
   anyway after pulling the code that added Garmin (it adds the
   `garmin-fit-sdk` dependency and schema v16).
4. Sync as usual: `uv run miles-sync`, the Sync button, or the scheduler's
   `POST /api/sync?history=true`. No `miles-auth` step is needed.

`MILES_SOURCE` defaults to `strava`. Any value other than `strava`, `garmin` or
`strava+garmin` fails the sync with a message naming the variable.

## Strava with Garmin's recordings

`MILES_SOURCE=strava+garmin` keeps Strava as the source of activities, names,
run-type tags, gear, descriptions and laps, and builds each run's per-second
streams from its Garmin FIT file. It needs both the Strava credentials and
`GARMIN_CONNECT_API_KEY`. The key alone changes nothing.

- A sync lists Strava, then Garmin over the same dates, and only links the two
  (activities starting within 2 minutes of each other). Garmin never adds or
  renames an activity.
- A run falls back to Strava's streams when there is no Garmin match, the file
  cannot be fetched or read, or its length differs from Strava's by more than 2%
  (the run was trimmed or edited there). The **Sync status** page (`/sync.html`)
  lists these with the reason; the nav shows a warning until they are dismissed
  or fixed.
- Runs under 30 days old are retried by later syncs, at most once a day.
- Runs whose Strava streams were fetched before the switch keep them. An
  incremental sync lists only the last 30 days or so from Garmin; `miles-sync
  --full` links the older history.

The rest of this page describes `garmin`, where Garmin is the only source.

## What a sync fetches

| Request | When | What miles takes from it |
|---|---|---|
| Activity list (100 per page) | Every sync: activities from the last stored start date less 30 days (`--full`: everything) | One row per activity: name, sport, local start, distance, times, elevation gain, speeds, HR, cadence, start position, and the description when Garmin includes one |
| Original FIT file | Once per run, in the same passes that fetch Strava laps and streams | Laps and per-second streams (time, distance, position, altitude, speed, HR, cadence, temperature) |

- A new run costs **two requests in all**: its share of the listing, and one
  FIT download. The FIT file is stored and serves both laps and streams.
- Non-run activities (climbing, rides, strength...) get the summary row only,
  as with Strava. Their average HR is enough for training load.
- Garmin publishes no rate limit. miles sends at most one request a second. A
  429 is waited out once (15 minutes); a second ends the pass, and a page never
  waits.

## How Garmin data maps onto miles

| Garmin | miles |
|---|---|
| `activityType.typeKey` | `sport_type` in Strava's names: `running`/`street_running`/`treadmill_running` → `Run`, `trail_running` → `TrailRun`, `indoor_climbing` → `RockClimbing`, `strength_training` → `WeightTraining`, ... (`garmin_client.SPORT_TYPES`); an unlisted type is CamelCased (`wheelchair_push_run` → `WheelchairPushRun`) |
| `eventType` "race" | `workout_type` 1 (race). Garmin has no long-run or workout tag: other runs are inferred, as untagged Strava runs are |
| `startTimeLocal` / `startTimeGMT` | `start_date` (local wall time) / the UTC start that weather and twin matching use |
| `distance / movingDuration` | `average_speed_mps` (over moving time, like Strava; Garmin's own average is over elapsed time) |
| `movingDuration` / `elapsedDuration` | `moving_time_s` / `elapsed_time_s`; with no distance (climbing, strength...) moving time is the elapsed time, as Strava counts it (Garmin reports 0 for a climb) |
| steps per minute ÷ 2 | `average_cadence` (one foot, like Strava) |
| FIT lap messages | laps, indexed from 0; `lap_id` = Garmin id × 1000 + index |
| FIT records | streams in Strava's shape. `velocity_smooth` and `grade_smooth` are computed the way Strava computes them (trailing 5-second speed, ±2-sample grade); on a run synced through both, every stream matched Strava's to rounding |
| activity URL | `https://connect.garmin.com/modern/activity/<id>` (the page shows "View on Garmin Connect") |

Two habits change:

- **Run types.** Mark races as a "Race" event in Garmin Connect, or tag any run
  on its activity page in miles. The run-type box there works for every activity.
- **Names.** Workout labels (LT, Tempo, MP Flux...) are read from names, and
  Garmin names activities after the place ("千種区 ラン"). So a run on a day the
  training plan covers is stored under the planned session's title ("LT: 3 x 10
  min"; an untitled session by its slot: "Easy run", "Long run"), from the
  committed version that governed that week. With more runs than sessions that
  day, the longest take the titles. A run on an unplanned day keeps Garmin's
  name, and Garmin's own name stays in `raw_json`. Each sync re-applies this to
  the last 30 days' listing, so a plan revised later renames those runs too;
  `--full` applies it to the whole history. Rename the activity in miles (Edit,
  beside the title) to override it: a rename in miles is never overwritten,
  re-labels the workout and re-derives straight away.

## Activities already synced from Strava

Moving from Strava keeps the history as it is:

- Each listed Garmin activity is matched to a stored Strava activity that
  started within **2 minutes** of it (Garmin forwards each upload to Strava
  unchanged, so the start times agree). The match is recorded in
  `activities.garmin_activity_id`, and nothing else on the row changes: its
  Strava id, name, run-type tag, description, laps, streams, notes, plan links
  and HR flag all stay.
- An activity with no Strava twin is stored under its Garmin id
  (`activity_id = garmin_activity_id`).
- Each source fetches only the activities it holds. Garmin can serve any row
  with a `garmin_activity_id`; Strava only rows it created. A row the current
  source cannot serve is skipped without a request.
- Setting `MILES_SOURCE=strava` again later leaves the Garmin rows alone, and
  the Strava listing skips their twins rather than adding duplicates.

## Editing titles and descriptions

Every activity page has an **Edit** link beside the title. A saved title or
description belongs to the athlete (`name_edited_at`, `description_edited_at`):
no sync, from either source, writes it again, and a re-recorded activity keeps
it. Garmin descriptions otherwise come from the listing, never a request of
their own.

## Storage

- Activity rows: `raw_json` holds Garmin's summary verbatim.
- FIT files: `data/streams/fit/<activity_id>.fit.gz`, kept as ground truth like
  Strava's raw stream JSON. The derived stream file sits beside it in
  `data/streams/raw/`. Deleting both makes the next backfill download the file
  again.
- The API key stays in the environment. The bearer token it is exchanged for
  is held in memory and never written anywhere.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Sync fails with `Garmin is not configured: set GARMIN_CONNECT_API_KEY` | The key is missing from the environment the process started with | Add it to `.env`, then restart or recreate the container |
| `GarminHttpError: Garmin token request answered 401` (or 403) | The key was revoked or mistyped | Create a new key and replace it in `.env` |
| `/api/health`: "Garmin rejected the credentials (401); check GARMIN_CONNECT_API_KEY" | A request was refused after the last successful sync | As above; the reason clears after the next successful sync |
| `/api/health`: "garmin answered 429 in the last 24 h" | Garmin throttled a request | Nothing to do; the next sync carries on |
| A run shows no laps or charts | Its FIT download has not happened yet, or failed | The Sync status page says why. Open the activity page (it tries again) or run a sync; a failed file is retried once a day for 30 days |
| A new activity duplicates an old Strava one | Their start times differ by more than 2 minutes (edited start, or a manual upload) | Delete one row, or set `garmin_activity_id` on the Strava row by hand |

The request ledger (`get_outbound_requests`, `/metrics`) counts every Garmin
request under service `garmin`, by kind: `token`, `activities`, `fit`.
