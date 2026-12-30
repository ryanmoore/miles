"""The Sync status page's endpoints, and what the rest of the UI says about
sync: the nav's warning and an activity's note on its Garmin file."""

import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException
from typing_extensions import TypedDict

from . import db, garmin_issues, health, source, streams, sync
from .races import run_sport_filter

RECENT_RUNS = 15

router = APIRouter()


class SyncIssue(TypedDict):
    activity_id: int
    name: str | None
    date: str | None
    reason: str
    last_tried_at: str


class RecentRun(TypedDict):
    activity_id: int
    name: str | None
    date: str | None
    recording: Literal["garmin", "strava"] | None  # None: not fetched yet


class SyncReport(TypedDict):
    source: source.SourceName
    last_success: str | None
    last_failure: str | None
    last_error: str | None  # only while the last sync is the failed one
    health_reasons: list[str]
    garmin_listing_error: str | None
    issues: list[SyncIssue]  # undismissed; empty in strava mode
    recent_runs: list[RecentRun]  # empty in strava mode


def source_names() -> str:
    return {"strava": "Strava", "garmin": "Garmin", "strava+garmin": "Strava and Garmin"}[source.name()]


def _listing_error(conn: sqlite3.Connection) -> str | None:
    return db.get_meta(conn, sync.META_GARMIN_ERROR) if source.is_combined() else None


def _issues(conn: sqlite3.Connection) -> list[SyncIssue]:
    if source.name() == "strava":
        return []
    rows = conn.execute(
        "SELECT i.activity_id, a.name, DATE(a.start_date) AS date, i.reason, i.last_tried_at "
        "FROM garmin_file_issues i JOIN activities a USING (activity_id) "
        "WHERE i.dismissed_at IS NULL ORDER BY a.start_date DESC"
    )
    return [SyncIssue(**dict(r)) for r in rows]


def _recent_runs(conn: sqlite3.Connection) -> list[RecentRun]:
    if source.name() == "strava":
        return []
    sport_clause, sport_params = run_sport_filter()
    rows = conn.execute(
        f"""
        SELECT activity_id, name, DATE(start_date) AS date,
               activity_id IN (SELECT activity_id FROM garmin_file_issues) AS has_issue
        FROM activities WHERE {sport_clause} ORDER BY start_date DESC LIMIT {RECENT_RUNS}
        """,
        sport_params,
    ).fetchall()
    out: list[RecentRun] = []
    for r in rows:
        activity_id = r["activity_id"]
        recording: Literal["garmin", "strava"] | None = None
        if not r["has_issue"] and streams.fit_path(activity_id).exists():
            recording = "garmin"
        elif streams.has_cached_streams(activity_id):
            recording = "strava"
        out.append(RecentRun(activity_id=activity_id, name=r["name"], date=r["date"], recording=recording))
    return out


def report(conn: sqlite3.Connection) -> SyncReport:
    return SyncReport(
        source=source.name(),
        last_success=db.get_meta(conn, sync.META_LAST_SUCCESS),
        last_failure=db.get_meta(conn, sync.META_LAST_FAILURE),
        last_error=db.get_meta(conn, sync.META_LAST_ERROR) if sync.last_sync_failed(conn) else None,
        health_reasons=health.check(conn).get("reasons", []),
        garmin_listing_error=_listing_error(conn),
        issues=_issues(conn),
        recent_runs=_recent_runs(conn),
    )


def warning(conn: sqlite3.Connection) -> str | None:
    """What needs the athlete's attention, in a few words; None for nothing."""
    parts: list[str] = []
    if sync.last_sync_failed(conn):
        parts.append("the last sync failed")
    if _listing_error(conn) is not None:
        parts.append("Garmin could not be listed")
    count = len(_issues(conn))
    if count:
        parts.append(f"{count} {'activity' if count == 1 else 'activities'} without a usable Garmin file")
    return ", ".join(parts) or None


def activity_note(conn: sqlite3.Connection, activity_id: int) -> str | None:
    """One line for an activity's page when its Garmin file could not be used."""
    if source.name() == "strava":
        return None
    row = conn.execute(
        "SELECT i.reason, a.garmin_activity_id IS a.activity_id AS from_garmin "
        "FROM garmin_file_issues i JOIN activities a USING (activity_id) WHERE i.activity_id = ?",
        [activity_id],
    ).fetchone()
    if row is None:
        return None
    effect = (
        "Strava's recording is shown."
        if source.is_combined() and not row["from_garmin"]
        else "Laps or charts may be missing."
    )
    return f"The Garmin file could not be used. {row['reason']} {effect}"


@router.get("/api/sync/report")
def get_sync_report() -> SyncReport:
    with db.connection() as conn:
        return report(conn)


@router.post("/api/sync/issues/{activity_id}/dismiss")
def dismiss_sync_issue(activity_id: int) -> dict[str, bool]:
    with db.connection() as conn:
        if not garmin_issues.dismiss(conn, activity_id):
            raise HTTPException(status_code=404, detail=f"No sync issue for activity {activity_id}.")
    return {"ok": True}
