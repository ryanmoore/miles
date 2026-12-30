"""Which service activities are synced from, and the per-activity fetches
that differ between them.

MILES_SOURCE picks it: `strava` (the default), `garmin`, or `strava+garmin`
(Strava supplies everything but the recording, which comes from the run's
Garmin FIT file, with Strava's streams as the fallback). The activity
listing lives in sync.py; everything that fetches one activity's detail,
laps or streams goes through here, so the sync passes, the terrain backfill
and the API's on-demand fetches work with either source.

An activity row belongs to the source that created it. Rows created from
Garmin have activity_id = garmin_activity_id; a Strava row matched to its
Garmin twin by start time gets garmin_activity_id set and keeps its Strava id,
name, tags and everything attached to them. Garmin can serve laps and streams
for any row with a garmin_activity_id; Strava only for rows it created. A row
the configured source cannot serve gets None back, never a request. In
strava+garmin, rows are listed from Strava, Garmin's listing only links them,
and is_garmin() is False, so everything but streams takes the Strava path.
"""

import json
import logging
import os
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from typing import Literal, Protocol, TypeVar, cast

from stravalib.exc import Fault

from . import db, garmin_budget, garmin_client, garmin_issues, plan, strava_budget, strava_client
from .db import ActivityRow, LapRow
from .errors import GarminFileError, GarminHttpError, SourceNotConfiguredError, describe_error
from .races import RUN_SPORT_TYPES

_logger = logging.getLogger(__name__)

T = TypeVar("T")

SOURCE_ENV = "MILES_SOURCE"
SourceName = Literal["strava", "garmin", "strava+garmin"]
# How far the FIT file's distance may be from Strava's before the recording is
# taken to have been trimmed or edited on Strava.
LENGTH_TOLERANCE = 0.02


class RequestGate(Protocol):
    def call(self, kind: str, request: Callable[[], T], *, interactive: bool = False) -> T: ...


def name() -> SourceName:
    raw = os.environ.get(SOURCE_ENV, "").strip().lower() or "strava"
    if raw == "strava":
        return "strava"
    if raw == "garmin":
        return "garmin"
    if raw == "strava+garmin":
        return "strava+garmin"
    raise SourceNotConfiguredError(f"{SOURCE_ENV} must be 'strava', 'garmin' or 'strava+garmin'")


def is_garmin() -> bool:
    return name() == "garmin"


def is_combined() -> bool:
    return name() == "strava+garmin"


def label() -> str:
    return "Garmin" if is_garmin() else "Strava"


class CombinedGate(strava_budget.Gate):
    """strava+garmin's gate for one run or page: Strava requests go through it,
    Garmin's through `garmin`, never waiting (interactive). `garmin_down` holds
    why Garmin failed as a whole, so the rest of the run does not ask it again."""

    def __init__(self, reserve: int | None = None, on_wait: Callable[[str], None] | None = None) -> None:
        super().__init__(reserve, on_wait=on_wait)
        self.garmin = garmin_budget.Gate()
        self.garmin_down: str | None = None


def gate(reserve: int | None = None, on_wait: Callable[[str], None] | None = None) -> RequestGate:
    """A fresh gate for one run or one page request. `reserve` is Strava's
    daily reserve; Garmin has none."""
    if is_garmin():
        return garmin_budget.Gate(on_wait=on_wait)
    if is_combined():
        return CombinedGate(reserve, on_wait=on_wait)
    return strava_budget.Gate(reserve, on_wait=on_wait)


def _ids(conn: sqlite3.Connection, activity_id: int) -> tuple[int | None, bool]:
    """(garmin_activity_id, whether the row was created from Garmin)."""
    row = conn.execute("SELECT garmin_activity_id FROM activities WHERE activity_id = ?", [activity_id]).fetchone()
    garmin_id = row[0] if row is not None else None
    return garmin_id, garmin_id is not None and garmin_id == activity_id


def can_fetch(conn: sqlite3.Connection, activity_id: int) -> bool:
    garmin_id, from_garmin = _ids(conn, activity_id)
    return garmin_id is not None if is_garmin() else not from_garmin


def held_back(conn: sqlite3.Connection) -> set[int]:
    """Activities a background fetch leaves alone for now: the source is
    Garmin and their file failed too recently or too long ago to ask again."""
    return garmin_issues.deferred(conn) if is_garmin() else set()


def _from_fit(conn: sqlite3.Connection, activity_id: int, request: Callable[[], T]) -> T:
    """Run a request served by the activity's FIT file, keeping its issue row
    up to date."""
    try:
        result = request()
    except (GarminFileError, GarminHttpError) as e:
        if garmin_issues.is_activity_fault(e):
            _logger.warning("Garmin file of activity %s could not be used: %s", activity_id, e)
            garmin_issues.record(conn, activity_id, garmin_issues.reason(e))
        raise
    garmin_issues.clear(conn, activity_id)
    return result


def fetch_detail(
    conn: sqlite3.Connection, activity_id: int, gate: RequestGate, *, interactive: bool = False
) -> list[LapRow] | None:
    """Store one activity's description and return its laps; None when the
    configured source cannot serve it or its Garmin file is at fault. Strava: one detail request (the
    description is stored as soon as it arrives, so a refused laps request
    keeps it), and the laps endpoint only when the detail carried none.
    Garmin: the FIT file alone (laps; kept for the streams); the description
    is the listing summary's, and a row synced from Strava keeps its own."""
    garmin_id, from_garmin = _ids(conn, activity_id)
    if is_garmin():
        if garmin_id is None:
            return None
        if from_garmin:
            db.set_activity_description(conn, activity_id, _summary_description(conn, activity_id))
        try:
            return _from_fit(conn, activity_id, lambda: gate.call(
                "fit", lambda: garmin_client.get_laps(activity_id, garmin_id), interactive=interactive
            ))
        except (GarminFileError, GarminHttpError) as e:
            if not garmin_issues.is_activity_fault(e):
                raise
            return None
    if from_garmin:
        return None
    description, maybe_laps = gate.call(
        "detail", lambda: strava_client.get_activity_detail(activity_id), interactive=interactive
    )
    db.set_activity_description(conn, activity_id, description)
    if maybe_laps is None:
        maybe_laps = gate.call("laps", lambda: strava_client.get_activity_laps(activity_id), interactive=interactive)
    return maybe_laps


def _summary_description(conn: sqlite3.Connection, activity_id: int) -> str:
    """A Garmin-created row's description, from its listing summary ("" when
    it has none). Garmin's summaries carry it, so no request is spent on it."""
    row = conn.execute(
        "SELECT json_extract(raw_json, '$.description') FROM activities WHERE activity_id = ?", [activity_id]
    ).fetchone()
    return row[0] if row is not None and isinstance(row[0], str) else ""


def fetch_description(
    conn: sqlite3.Connection, activity_id: int, gate: RequestGate, *, interactive: bool = True
) -> str | None:
    """The description alone; None when the source cannot serve
    it. Garmin's costs no request (_summary_description)."""
    garmin_id, from_garmin = _ids(conn, activity_id)
    if from_garmin:
        return _summary_description(conn, activity_id)
    if is_garmin():
        return None
    if from_garmin:
        return None
    return gate.call("detail", lambda: strava_client.get_activity_detail(activity_id)[0], interactive=interactive)


def fit_streams(conn: sqlite3.Connection, activity_id: int, gate: CombinedGate) -> Mapping[str, object] | None:
    """strava+garmin: the streams from a run's Garmin FIT file, or None after
    recording why they cannot be used. No Garmin failure is raised. Also None,
    with nothing recorded, for what Garmin is not asked about: a Strava
    activity that is not a run, or a manual entry with no Garmin twin."""
    row = conn.execute(
        "SELECT garmin_activity_id, sport_type, distance_m, json_extract(raw_json, '$.manual') "
        "FROM activities WHERE activity_id = ?",
        [activity_id],
    ).fetchone()
    if row is None:
        return None
    garmin_id, sport, distance_m, manual = row
    from_garmin = garmin_id == activity_id
    if not from_garmin and (sport not in RUN_SPORT_TYPES or (garmin_id is None and manual)):
        return None
    if gate.garmin_down:
        why = gate.garmin_down
    elif garmin_id is None:
        why = garmin_issues.NO_MATCH
    else:
        try:
            raw = gate.garmin.call(
                "fit", lambda: garmin_client.get_streams(activity_id, garmin_id), interactive=True
            )
            if not raw:
                why = garmin_issues.BAD_FILE
            elif not from_garmin and _length_differs(raw, distance_m):
                why = garmin_issues.LENGTH
            else:
                garmin_issues.clear(conn, activity_id)
                return raw
        except Exception as e:
            _logger.warning("Garmin file of activity %s could not be used: %s", activity_id, describe_error(e, None))
            why = garmin_issues.reason(e)
            if garmin_issues.is_service_fault(e):
                gate.garmin_down = why
    garmin_issues.record(conn, activity_id, why)
    return None


def _length_differs(raw: Mapping[str, dict[str, object]], distance_m: float | None) -> bool:
    if not distance_m:
        return False
    recorded = cast(list[float | None], raw["distance"]["data"])[-1] or 0.0
    return abs(recorded - distance_m) > LENGTH_TOLERANCE * distance_m


def fetch_streams(
    conn: sqlite3.Connection, activity_id: int, gate: RequestGate, *, interactive: bool = False
) -> Mapping[str, object] | None:
    """Raw stream data for streams.cache_streams; None when the configured
    source cannot serve the activity (in strava+garmin, also when a
    Garmin-created row's file cannot be used just now)."""
    garmin_id, from_garmin = _ids(conn, activity_id)
    if is_garmin():
        if garmin_id is None:
            return None
        return _from_fit(conn, activity_id, lambda: gate.call(
            "fit", lambda: garmin_client.get_streams(activity_id, garmin_id), interactive=interactive
        ))
    if isinstance(gate, CombinedGate):
        if from_garmin and not interactive and activity_id in garmin_issues.deferred(conn):
            return None
        raw = fit_streams(conn, activity_id, gate)
        if raw is not None:
            return raw
    if from_garmin:
        return None
    return gate.call("streams", lambda: strava_client.get_activity_streams(activity_id), interactive=interactive)


def http_status(e: BaseException) -> int | None:
    """The HTTP status of a source's error answer; None for anything else."""
    if isinstance(e, GarminHttpError):
        return e.status
    if isinstance(e, Fault):
        return strava_client.fault_status(e)
    return None


def daily_calls_remaining() -> int | None:
    """Strava's remaining daily allowance; None for Garmin, which has none known."""
    return None if is_garmin() else strava_client.daily_calls_remaining()


def resolve_garmin_listing(conn: sqlite3.Connection, summaries: Iterable[Mapping[str, object]]) -> list[ActivityRow]:
    """The rows to upsert from a Garmin listing. A summary already linked to a
    row created from Strava, or matched to one by start time now (and linked
    here), is left out: that row keeps its Strava data. Rows created from
    Garmin are returned to be refreshed, new activities to be inserted with
    their Garmin id as activity_id (link_garmin_rows stamps them after the
    upsert). Runs are named for the session the plan expected that day
    (name_planned_runs)."""
    rows: list[ActivityRow] = []
    linked = 0
    for summary in summaries:
        row = garmin_client.row_from_summary(summary)
        garmin_id = row["activity_id"]
        existing = conn.execute("SELECT activity_id FROM activities WHERE garmin_activity_id = ?", [garmin_id]).fetchone()
        if existing is not None:
            if existing[0] == garmin_id:
                rows.append(row)
            continue
        utc = garmin_client.utc_start(summary)
        twin = db.find_same_activity(conn, utc, from_garmin=False) if utc else None
        if twin is not None:
            conn.execute("UPDATE activities SET garmin_activity_id = ? WHERE activity_id = ?", [garmin_id, twin])
            linked += 1
            continue
        if conn.execute("SELECT 1 FROM activities WHERE activity_id = ?", [garmin_id]).fetchone() is not None:
            _logger.warning("Garmin activity %s skipped: a Strava activity already has that id", garmin_id)
            continue
        rows.append(row)
    conn.commit()
    if linked:
        _logger.info("Linked %s stored activities to their Garmin twins.", linked)
    name_planned_runs(conn, rows)
    return rows


def name_planned_runs(conn: sqlite3.Connection, rows: list[ActivityRow]) -> None:
    """Replace Garmin's names (a place and the sport, "千種区 ラン") on the runs
    among rows with the titles of the run sessions planned for their day
    (plan.planned_run_titles). With fewer sessions than runs the longest runs
    take them, paired with the sessions in start order. Runs on a day no plan
    covers keep Garmin's name; a name edited in miles is kept by the upsert.
    Garmin's own name stays in raw_json."""
    by_day: dict[str, list[ActivityRow]] = {}
    for row in rows:
        if row["sport_type"] in RUN_SPORT_TYPES and row["start_date"]:
            by_day.setdefault(row["start_date"][:10], []).append(row)
    for day, runs in by_day.items():
        titles = plan.planned_run_titles(conn, date.fromisoformat(day))
        if not titles:
            continue
        longest = sorted(runs, key=lambda r: r["distance_m"] or 0.0, reverse=True)[: len(titles)]
        for row, title in zip(sorted(longest, key=lambda r: r["start_date"] or ""), titles):
            row["name"] = title


def link_garmin_rows(conn: sqlite3.Connection, rows: Iterable[ActivityRow]) -> None:
    """Mark rows just upserted from a Garmin listing as created from Garmin."""
    ids = [(row["activity_id"],) for row in rows]
    conn.executemany(
        "UPDATE activities SET garmin_activity_id = activity_id WHERE activity_id = ? AND garmin_activity_id IS NULL", ids
    )
    conn.commit()


def drop_garmin_twins(conn: sqlite3.Connection, rows: list[ActivityRow]) -> list[ActivityRow]:
    """A Strava listing without the activities already stored from Garmin
    (same start time), so syncing from Strava again never duplicates them."""
    if conn.execute("SELECT 1 FROM activities WHERE garmin_activity_id = activity_id LIMIT 1").fetchone() is None:
        return rows
    known = {r[0] for r in conn.execute("SELECT activity_id FROM activities")}
    kept: list[ActivityRow] = []
    for row in rows:
        if row["activity_id"] not in known:
            utc = json.loads(row["raw_json"]).get("start_date")
            if isinstance(utc, str) and db.find_same_activity(conn, utc, from_garmin=True) is not None:
                continue
        kept.append(row)
    return kept
