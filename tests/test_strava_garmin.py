"""MILES_SOURCE=strava+garmin: Strava's rows, Garmin's recordings."""

import json
import sqlite3
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from helpers import activity_row

from miles import api, db, garmin_budget, garmin_client, garmin_issues, health, source, strava_client, streams, sync
from miles.errors import GarminFileError, GarminHttpError

YESTERDAY = str(date.today() - timedelta(days=1))
A, B, C = 111, 222, 333
STRAVA_HR, GARMIN_HR = 100, 150


def _utc(activity_id: int) -> str:
    return f"{YESTERDAY}T0{activity_id // 111}:00:00Z"


def _strava_row(activity_id: int, **fields: object) -> db.ActivityRow:
    return activity_row(
        activity_id, f"{YESTERDAY}T0{activity_id // 111}:00:00", name=f"Named on Strava {activity_id}",
        raw_json=json.dumps({"start_date": _utc(activity_id)}), **fields,
    )


def _twin(activity_id: int, garmin_id: int | None = None) -> dict[str, object]:
    return {
        "activityId": garmin_id or activity_id + 9000, "activityName": "Watch name",
        "startTimeGMT": _utc(activity_id).replace("T", " ").rstrip("Z"),
        "activityType": {"typeKey": "running"},
    }


def _streams(heartrate: int, distance: float = 8000.0) -> dict[str, dict[str, object]]:
    return {k: {"data": v} for k, v in {"time": [0, 1], "distance": [0.0, distance], "heartrate": [heartrate] * 2}.items()}


class Sources:
    """Stubbed Strava and Garmin. `fit` holds each Garmin id's streams, or the
    exception its download raises (GarminFileError when it has none)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.strava = [_strava_row(A), _strava_row(B), _strava_row(C)]
        self.garmin: list[dict[str, object]] | Exception = [_twin(A), _twin(B), _twin(C, 1) | {"startTimeGMT": "2001-01-01 00:00:00"}]
        self.fit: dict[int, object] = {A + 9000: _streams(GARMIN_HR)}
        self.fit_asked: list[int] = []
        monkeypatch.setenv(source.SOURCE_ENV, "strava+garmin")
        monkeypatch.setattr(strava_client, "get_activities", lambda after_ts=None: iter(self.strava))
        monkeypatch.setattr(strava_client, "get_activity_detail", lambda i: ("", []))
        monkeypatch.setattr(strava_client, "get_activity_streams", lambda i: _streams(STRAVA_HR))
        monkeypatch.setattr(garmin_client, "list_activities", self._list)
        monkeypatch.setattr(garmin_client, "get_streams", self._fit)
        monkeypatch.setattr(garmin_budget.time, "sleep", lambda s: pytest.fail("Garmin must not make the sync wait"))

    def _list(self, after: str | None = None):
        if isinstance(self.garmin, Exception):
            raise self.garmin
        return iter(self.garmin)

    def _fit(self, activity_id: int, garmin_id: int):
        self.fit_asked.append(activity_id)
        answer = self.fit.get(garmin_id, GarminFileError("did not decode"))
        if isinstance(answer, Exception):
            raise answer
        streams.store_fit(activity_id, b"fit")
        return answer


@pytest.fixture
def conn():
    """The default database, which the API and page fetches open for themselves."""
    with db.connection() as connection:
        yield connection


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> Sources:
    return Sources(monkeypatch)


def _sync(conn: sqlite3.Connection) -> None:
    sync.run_sync(conn, full=False, history=False)


def _issues(conn: sqlite3.Connection) -> dict[int, str]:
    return dict(conn.execute("SELECT activity_id, reason FROM garmin_file_issues").fetchall())


def _heartrate(activity_id: int) -> int:
    return streams.load_raw_streams(activity_id)["heartrate"]["data"][0]  # type: ignore[index]


def _a_day_passes(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE garmin_file_issues SET last_tried_at = '2000-01-01'")
    conn.commit()


def test_garmin_only_links_and_supplies_recordings_and_strava_covers_what_it_cannot(
    conn: sqlite3.Connection, sources: Sources
) -> None:
    _sync(conn)

    rows = conn.execute("SELECT activity_id, name, garmin_activity_id FROM activities ORDER BY activity_id").fetchall()
    assert [tuple(r) for r in rows] == [
        (A, "Named on Strava 111", A + 9000), (B, "Named on Strava 222", B + 9000), (C, "Named on Strava 333", None),
    ]
    assert [_heartrate(i) for i in (A, B, C)] == [GARMIN_HR, STRAVA_HR, STRAVA_HR]
    assert _issues(conn) == {B: garmin_issues.BAD_FILE, C: garmin_issues.NO_MATCH}
    assert health.check(conn) == {"status": "ok"}

    # B's file works a day later; C's Garmin activity shows up.
    sources.fit.update({B + 9000: _streams(GARMIN_HR), C + 9000: _streams(GARMIN_HR)})
    sources.garmin = [_twin(C)]
    sources.fit_asked.clear()
    _sync(conn)
    assert sources.fit_asked == [C]  # B was tried too recently
    _a_day_passes(conn)
    _sync(conn)

    assert [_heartrate(i) for i in (B, C)] == [GARMIN_HR, GARMIN_HR]
    assert _issues(conn) == {}
    segmented = {r[0] for r in conn.execute("SELECT activity_id FROM terrain_segment_dates")}
    assert segmented == {A, B, C}


@pytest.mark.parametrize("where, error, reason", [
    ("listing", GarminHttpError("activities", 429), garmin_issues.THROTTLED),
    ("listing", GarminHttpError("token", 401), "Garmin answered with an error (HTTP 401)."),
    ("fit", GarminHttpError("fit", 429), garmin_issues.THROTTLED),
])
def test_a_garmin_failure_neither_fails_nor_delays_the_sync_and_is_not_asked_again_in_it(
    conn: sqlite3.Connection, sources: Sources, where: str, error: Exception, reason: str
) -> None:
    good = sources.garmin
    if where == "listing":
        sources.garmin = error
    else:
        sources.fit = {A + 9000: error, B + 9000: error}

    _sync(conn)

    assert [_heartrate(i) for i in (A, B, C)] == [STRAVA_HR] * 3
    assert len(sources.fit_asked) == (0 if where == "listing" else 1)
    assert reason in _issues(conn).values()
    listing_failed = "Garmin activities could not be listed; new runs use Strava's recording"
    assert (listing_failed in health.check(conn).get("reasons", [])) == (where == "listing")

    sources.garmin = good
    _sync(conn)
    assert listing_failed not in health.check(conn).get("reasons", [])


def test_a_recording_trimmed_on_strava_keeps_stravas_and_a_later_change_clears_the_issue(
    conn: sqlite3.Connection, sources: Sources
) -> None:
    sources.fit[A + 9000] = _streams(GARMIN_HR, distance=8500.0)
    _sync(conn)
    assert _issues(conn)[A] == garmin_issues.LENGTH and _heartrate(A) == STRAVA_HR

    _a_day_passes(conn)
    sources.fit_asked.clear()
    _sync(conn)
    assert A not in sources.fit_asked

    sources.strava[0] = _strava_row(A, distance_m=8500.0)
    _sync(conn)
    assert A not in _issues(conn) and not streams.has_cached_streams(A)
    streams.fetch_and_cache_streams(A)
    assert _heartrate(A) == GARMIN_HR


def test_the_issues_show_in_the_report_the_nav_and_the_activity_until_dismissed(
    conn: sqlite3.Connection, sources: Sources
) -> None:
    client = TestClient(api.app)
    _sync(conn)

    status = client.get("/api/sync/status").json()
    assert status["source_names"] == "Strava and Garmin"
    assert status["warning"] == "2 activities without a usable Garmin file"
    report = client.get("/api/sync/report").json()
    assert {i["activity_id"] for i in report["issues"]} == {B, C}
    assert {r["activity_id"]: r["recording"] for r in report["recent_runs"]} == {A: "garmin", B: "strava", C: "strava"}
    note = client.get("/api/activity-detail", params={"id": B}).json()["garmin_note"]
    assert garmin_issues.BAD_FILE in note and "Strava's recording is shown" in note

    for activity_id in (B, C):
        assert client.post(f"/api/sync/issues/{activity_id}/dismiss").status_code == 200
    garmin_issues.record(conn, B, garmin_issues.BAD_FILE)  # the same failure stays dismissed
    assert client.get("/api/sync/status").json()["warning"] is None
    garmin_issues.record(conn, B, garmin_issues.UNREACHABLE)
    assert client.get("/api/sync/status").json()["warning"] == "1 activity without a usable Garmin file"
