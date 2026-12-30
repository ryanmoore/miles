# ADR 0012 · Garmin Connect as a second activity source

Status: accepted

## Context

Strava marked miles's API application inactive (`403 Application Status
Inactive`), which stopped every sync. The athlete records with a Garmin watch,
so Garmin Connect already holds every activity. Two ways in were open: the
unofficial clients that log in as the Garmin mobile app (`python-garminconnect`,
the most active; `garth`, which it once used, broke when Garmin changed its
login flow and is deprecated), and Garmin's official Personal API, which serves
a person's own data for a key they create in Garmin Connect. History already
synced from Strava is complete (every run has laps and streams) and carries
athlete-authored state keyed by Strava activity ids: names, run-type tags,
notes, plan links, HR flags.

## Decision

- **The official Personal API, not an unofficial client.** It is sanctioned,
  needs no password or MFA, and cannot break when Garmin changes its login
  flow. It is pull-based like Strava, so the sync passes stay as they are.
- **A selectable source, Strava by default.** `MILES_SOURCE` picks `strava` or
  `garmin` (`source.py`). The activity listing branches in `sync.py`; every
  per-activity fetch (laps, streams, a page's description) goes through
  `source.py`, which also hands out the source's gate. Catch sites use the
  shared bases `AllowanceLowError` and `SourceNotConfiguredError`, so the
  passes, the terrain backfill and the API serve either source.
- **A row belongs to the source that created it.** Stored rows are never
  re-keyed. A Garmin activity whose UTC start is within 2 minutes of a stored
  Strava row is that row: `garmin_activity_id` is set and nothing else changes.
  Unmatched activities are stored under their Garmin id, with
  `activity_id = garmin_activity_id` marking them as Garmin's. Each source
  fetches only rows it holds and answers None for the rest, never a request; a
  Strava listing drops the twins of Garmin rows. Re-keying the history to
  Garmin ids was rejected: notes, plans, flags, stream files and terrain
  segments all hang off the ids, and the Strava rows carry names and tags
  Garmin does not have.
- **The FIT file is ground truth.** One download per activity gives both laps
  and per-second records. It is stored (`streams.fit_path`) and converted to
  rows in the shapes miles already reads: `LapRow`, and stream JSON shaped like
  Strava's. Strava's `velocity_smooth` and `grade_smooth` are reproduced
  (trailing 5-second speed, ±2-sample grade; checked against a run synced
  through both), so pace charts, GAP and the terrain model read Garmin runs the
  way they read Strava runs. Summary fields follow Strava's conventions too
  (sport names, speed over moving time, one-foot cadence).
- **No description request.** The listing summary carries a description when
  one is set; a per-activity detail request would cost a call for an empty
  string. Descriptions live in miles anyway.
- **Titles and descriptions are editable in miles.** Garmin names activities
  after the place, and workout labels are read from names, so the athlete
  renames runs in miles. An edit stamps `name_edited_at` or
  `description_edited_at`; the upsert and every description writer leave an
  edited value alone, like `hr_excluded_at`.
- **Pacing instead of an allowance.** Garmin publishes no limit and sends no
  allowance headers: one request a second, one 15-minute wait on a 429, and a
  page never waits (`garmin_budget.py`). Strava's reserve logic stays Strava's.

## Combined mode (`strava+garmin`)

For an athlete who names, tags and describes runs in Strava and wants Garmin
only for the recording, neither single source is enough. In `strava+garmin`,
Strava is the source as before (rows, ids, names, tags, gear, descriptions,
laps), Garmin's listing only links rows to their twins, and a linked run's
streams come from its FIT file instead of Strava's streams request.

- **Opt-in by name.** A Garmin key alone changes nothing.
- **Strava is the fallback, visibly.** A Garmin failure never fails or delays a
  sync, and each run left on Strava's recording says why in the UI. Only a
  failed listing is a health reason, since health feeds uptime monitors.
- **Strava wins on length.** A FIT file whose distance differs means the run was
  trimmed or edited there.

## Consequences

- Run types: Garmin's only tag is a "Race" event type. Other runs fall back to
  inference unless tagged on the activity page.
- A Strava row linked to Garmin keeps its Strava data forever; edits made later
  in Garmin Connect do not reach it. Edit it in miles instead.
- Twin matching depends on start times agreeing. A start time edited at one
  source, or a manual upload, can produce a duplicate.
- Turning Strava back on is a configuration change. Activities recorded while
  on Garmin stay Garmin rows.
