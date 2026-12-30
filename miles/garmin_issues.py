"""Activities whose Garmin file could not be used (garmin_file_issues).

A row holds the latest reason in words for the athlete; a later success
removes it. A failure after the athlete dismissed a row stays dismissed while
the reason is the same.
"""

import sqlite3
from datetime import date, datetime, timedelta, timezone

from .errors import ACTIVITY_ERROR_CODES, GarminFileError, GarminHttpError

# A background fetch asks again at most this often, and only for activities
# this recent.
RETRY_AFTER = timedelta(days=1)
RETRY_MAX_AGE = timedelta(days=30)

BAD_FILE = "Garmin's file is missing, not a FIT file, or unreadable."


def is_activity_fault(e: BaseException) -> bool:
    """Whether a failed Garmin request is one activity's fault rather than the
    service's or the credentials'."""
    return isinstance(e, GarminFileError) or (isinstance(e, GarminHttpError) and e.status in ACTIVITY_ERROR_CODES)


def reason(e: BaseException) -> str:
    if isinstance(e, GarminHttpError):
        return f"Garmin answered with an error (HTTP {e.status})."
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
