"""Activities whose Garmin file could not be used (garmin_file_issues).

In strava+garmin a row means the run uses Strava's recording; in garmin, that
its laps or streams are missing. A row holds the latest reason in words for the athlete; a later success
removes it. A failure after the athlete dismissed a row stays dismissed while
the reason is the same.
"""

import sqlite3
from datetime import date, datetime, timedelta, timezone

from .errors import (
    ACTIVITY_ERROR_CODES,
    GarminAllowanceLowError,
    GarminFileError,
    GarminHttpError,
    GarminUnavailableError,
    SourceNotConfiguredError,
)

# A background fetch asks again at most this often, and only for activities
# this recent.
RETRY_AFTER = timedelta(days=1)
RETRY_MAX_AGE = timedelta(days=30)

BAD_FILE = "Garmin's file is missing, not a FIT file, or unreadable."
NO_MATCH = "No Garmin activity starts within 2 minutes of this one."
UNREACHABLE = "Garmin could not be reached."
THROTTLED = "Garmin is throttling requests."
NOT_CONFIGURED = "Garmin is not set up: GARMIN_CONNECT_API_KEY is missing."
# Not asked again unless the recording changes.
LENGTH = "The recording's length differs from Strava's by more than 2%, so it was probably trimmed or edited there."


def is_activity_fault(e: BaseException) -> bool:
    """Whether a failed Garmin request is one activity's fault rather than the
    service's or the credentials'."""
    return isinstance(e, GarminFileError) or (isinstance(e, GarminHttpError) and e.status in ACTIVITY_ERROR_CODES)


def is_service_fault(e: BaseException) -> bool:
    """Whether the next activity's request would fail the same way."""
    return not is_activity_fault(e) and isinstance(
        e, (GarminUnavailableError, GarminHttpError, GarminAllowanceLowError, SourceNotConfiguredError)
    )


def reason(e: BaseException) -> str:
    if isinstance(e, GarminAllowanceLowError) or (isinstance(e, GarminHttpError) and e.status == 429):
        return THROTTLED
    if isinstance(e, GarminHttpError):
        return f"Garmin answered with an error (HTTP {e.status})."
    if isinstance(e, SourceNotConfiguredError):
        return NOT_CONFIGURED
    if isinstance(e, GarminUnavailableError) and not isinstance(e, GarminFileError):
        return UNREACHABLE
    return BAD_FILE


def record(conn: sqlite3.Connection, activity_id: int, why: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO garmin_file_issues (activity_id, reason, first_at, last_tried_at) VALUES (?, ?, ?, ?)
        ON CONFLICT(activity_id) DO UPDATE SET
            dismissed_at = CASE WHEN reason = excluded.reason THEN dismissed_at END,
            reason = excluded.reason, last_tried_at = excluded.last_tried_at
        """,
        [activity_id, why, now, now],
    )
    conn.commit()


def clear(conn: sqlite3.Connection, activity_id: int) -> None:
    conn.execute("DELETE FROM garmin_file_issues WHERE activity_id = ?", [activity_id])
    conn.commit()


def deferred(conn: sqlite3.Connection) -> set[int]:
    """Activities with an issue that is dismissed, tried within RETRY_AFTER, or
    on an activity older than RETRY_MAX_AGE."""
    rows = conn.execute(
        """
        SELECT i.activity_id FROM garmin_file_issues i JOIN activities a USING (activity_id)
        WHERE i.dismissed_at IS NOT NULL OR i.last_tried_at > ? OR a.start_date < ?
        """,
        [(datetime.now(timezone.utc) - RETRY_AFTER).isoformat(), (date.today() - RETRY_MAX_AGE).isoformat()],
    )
    return {r[0] for r in rows}


def due_retries(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    """(activity_id, start_date) of the recent, undismissed issues to try again:
    once per RETRY_AFTER, and at once when an unmatched activity gets linked."""
    rows = conn.execute(
        """
        SELECT i.activity_id, a.start_date FROM garmin_file_issues i JOIN activities a USING (activity_id)
        WHERE i.dismissed_at IS NULL AND i.reason != :length AND a.start_date >= :oldest
          AND CASE WHEN i.reason = :no_match THEN a.garmin_activity_id IS NOT NULL
                   ELSE i.last_tried_at <= :tried_before END
        ORDER BY a.start_date DESC
        """,
        {
            "length": LENGTH, "no_match": NO_MATCH,
            "oldest": (date.today() - RETRY_MAX_AGE).isoformat(),
            "tried_before": (datetime.now(timezone.utc) - RETRY_AFTER).isoformat(),
        },
    )
    return [(r[0], r[1]) for r in rows]


def dismiss(conn: sqlite3.Connection, activity_id: int) -> bool:
    """Hide one issue from the warnings. Returns whether there was one."""
    found = conn.execute(
        "UPDATE garmin_file_issues SET dismissed_at = ? WHERE activity_id = ?",
        [datetime.now(timezone.utc).isoformat(), activity_id],
    ).rowcount > 0
    conn.commit()
    return found
