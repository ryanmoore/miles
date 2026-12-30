"""The "needs attention" check behind /api/health.

Read entirely from the database, so the answer is the same whichever process
asks: the last sync's outcome, the throttling and credential log (events.py),
and the background jobs' recorded failures. Cheap enough to poll every minute.
"""

import os
import sqlite3
from datetime import datetime, timedelta, timezone

from typing_extensions import NotRequired, TypedDict

from . import events, outbound, source, sync, terrain
from .db import get_meta

SYNC_MAX_AGE_ENV = "MILES_HEALTH_SYNC_MAX_HOURS"
DEFAULT_SYNC_MAX_AGE_HOURS = 36.0
THROTTLE_WINDOW = timedelta(hours=24)
AREA_ERROR_WINDOW = timedelta(days=7)


class Health(TypedDict):
    status: str  # "ok" | "attention"
    reasons: NotRequired[list[str]]
    details: NotRequired[dict[str, object]]


def sync_max_age_hours() -> float:
    try:
        value = float(os.environ.get(SYNC_MAX_AGE_ENV, ""))
    except ValueError:
        return DEFAULT_SYNC_MAX_AGE_HOURS
    return value if value > 0 else DEFAULT_SYNC_MAX_AGE_HOURS


def _sync_reasons(conn: sqlite3.Connection, now: datetime, max_age_hours: float, details: dict[str, object]) -> list[str]:
    last_success = get_meta(conn, sync.META_LAST_SUCCESS)
    last_failure = get_meta(conn, sync.META_LAST_FAILURE)
    details["last_sync_success"] = last_success
    details["last_sync_failure"] = last_failure
    reasons: list[str] = []
    if sync.last_sync_failed(conn):
        error = get_meta(conn, sync.META_LAST_ERROR)
        details["last_sync_error"] = error
        reasons.append("last sync failed")
    if last_success is None:
        if last_failure is None:
            reasons.append("no sync has completed yet")
    else:
        age = now - datetime.fromisoformat(last_success)
        if age > timedelta(hours=max_age_hours):
            reasons.append(f"no successful sync in {age.total_seconds() / 3600:.0f} h (limit {max_age_hours:g} h)")
    return reasons


def _garmin_listing_reasons(conn: sqlite3.Connection, details: dict[str, object]) -> list[str]:
    error = get_meta(conn, sync.META_GARMIN_ERROR)
    if error is None or not source.is_combined():
        return []
    details["garmin_listing_error"] = error
    return ["Garmin activities could not be listed; new runs use Strava's recording"]


def _throttle_reasons(conn: sqlite3.Connection, now: datetime, details: dict[str, object]) -> list[str]:
    rows = events.recent(conn, status=429, since=now - THROTTLE_WINDOW)
    if not rows:
        return []
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["service"]] = counts.get(row["service"], 0) + 1
    details["throttled_24h"] = counts
    return [f"{service} answered 429 in the last 24 h ({n}x)" for service, n in sorted(counts.items())]


def _credential_reasons(conn: sqlite3.Connection, now: datetime, details: dict[str, object]) -> list[str]:
    service = "garmin" if source.is_garmin() else "strava"
    rows = events.recent(conn, status=401, since=now - THROTTLE_WINDOW, service=service)
    if not rows:
        return []
    last_success = get_meta(conn, sync.META_LAST_SUCCESS)
    # A sync that completed after the refusal means the credentials work again.
    if last_success is not None and last_success > rows[0]["at"]:
        return []
    details[f"{service}_401_at"] = rows[0]["at"]
    fix = "check GARMIN_CONNECT_API_KEY" if service == "garmin" else "re-authorize"
    return [f"{source.label()} rejected the credentials (401); {fix}"]


def _history_work_remains(conn: sqlite3.Connection) -> bool:
    """Whether any history (streams or laps) is waiting; a history-pass error
    with nothing left to fetch is stale."""
    if conn.execute("SELECT 1 FROM terrain_backfill_queue LIMIT 1").fetchone() is not None:
        return True
    return bool(sync.remaining_lap_ids(conn))


def _job_reasons(conn: sqlite3.Connection, now: datetime, details: dict[str, object]) -> list[str]:
    reasons: list[str] = []
    history_error = get_meta(conn, sync.META_HISTORY_ERROR)
    if history_error is not None and _history_work_remains(conn):
        details["history_pass_error"] = history_error
        reasons.append("history pass in error")

    rebuild_error = get_meta(conn, terrain.REBUILD_ERROR_META)
    if rebuild_error is not None and not terrain.model_is_current(conn):
        details["terrain_rebuild_error"] = rebuild_error
        reasons.append("terrain model rebuild failed")

    since = (now - AREA_ERROR_WINDOW).isoformat()
    failed = conn.execute(
        "SELECT label, status_error FROM areas WHERE status = 'error' AND status_error != ? AND last_used_at >= ? "
        "ORDER BY last_used_at DESC",
        (outbound.IMPORT_INTERRUPTED_ERROR, since),
    ).fetchall()
    if failed:
        details["area_import_errors"] = {row["label"]: row["status_error"] for row in failed}
        reasons.append(f"area import failed in the last 7 days ({', '.join(row['label'] for row in failed)})")
    return reasons


def check(conn: sqlite3.Connection, *, verbose: bool = False, now: datetime | None = None) -> Health:
    now = now or datetime.now(timezone.utc)
    details: dict[str, object] = {}
    reasons = [
        *_sync_reasons(conn, now, sync_max_age_hours(), details),
        *_throttle_reasons(conn, now, details),
        *_credential_reasons(conn, now, details),
        *_garmin_listing_reasons(conn, details),
        *_job_reasons(conn, now, details),
    ]
    result: Health = {"status": "attention" if reasons else "ok"}
    if reasons:
        result["reasons"] = reasons
    if verbose:
        result["details"] = details
    return result
