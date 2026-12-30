import base64
import gzip
import io
import json
import sqlite3
import time
import zipfile
from datetime import date, timedelta

import pytest
import requests
from helpers import activity_row

from miles import db, garmin_budget, garmin_client, garmin_issues, plan, source, streams, sync, terrain_backfill
from miles.errors import GarminAllowanceLowError, GarminFileError, GarminHttpError, SourceNotConfiguredError

GARMIN_ID = 25440100273


def _summary(garmin_id: int = GARMIN_ID, gmt: str = "2026-12-19 06:34:09", **extra: object) -> dict[str, object]:
    summary: dict[str, object] = {
        "activityId": garmin_id, "activityName": "千種区 ラン",
        "startTimeLocal": "2026-12-19 15:34:09", "startTimeGMT": gmt,
        "activityType": {"typeKey": "running"}, "eventType": {"typeKey": "uncategorized"},
        "distance": 6463.6, "duration": 2471.7, "elapsedDuration": 2471.7, "movingDuration": 2377.0,
        "elevationGain": 86.5, "averageSpeed": 2.615, "maxSpeed": 3.686, "averageHR": 132.0, "maxHR": 159.0,
        "averageRunningCadenceInStepsPerMinute": 162.0, "startLatitude": 35.18, "startLongitude": 136.97,
    }
    summary.update(extra)
    return summary


def _strava_row(activity_id: int, utc_start: str, **fields: object) -> db.ActivityRow:
    return activity_row(activity_id, raw_json=json.dumps({"start_date": utc_start}), **fields)


@pytest.fixture
def garmin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(source.SOURCE_ENV, "garmin")


def test_the_source_defaults_to_strava_and_an_unknown_name_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    assert source.name() == "strava"
    monkeypatch.setenv(source.SOURCE_ENV, " Garmin ")
    assert source.name() == "garmin"
    monkeypatch.setenv(source.SOURCE_ENV, "polar")
    with pytest.raises(SourceNotConfiguredError):
        source.name()


def test_a_summary_becomes_a_strava_shaped_row() -> None:
    row = garmin_client.row_from_summary(_summary())
    assert row["activity_id"] == GARMIN_ID
    assert (row["sport_type"], row["start_date"]) == ("Run", "2026-12-19T15:34:09")  # local wall time
    assert (row["workout_type"], row["run_type"]) == (0, "easy")
    assert (row["moving_time_s"], row["elapsed_time_s"]) == (2377, 2472)
    assert row["average_speed_mps"] == pytest.approx(6463.6 / 2377.0)  # over moving time, like Strava's
    assert row["average_cadence"] == 81.0  # one foot, like Strava's
    assert row["strava_url"] == f"https://connect.garmin.com/modern/activity/{GARMIN_ID}"
    assert json.loads(row["raw_json"])["startTimeGMT"] == "2026-12-19 06:34:09"


def test_an_activity_with_no_distance_counts_its_whole_time_as_moving() -> None:
    climb = garmin_client.row_from_summary(_summary(
        activityType={"typeKey": "indoor_climbing"}, distance=None,
        duration=6543.5, elapsedDuration=6543.5, movingDuration=0.0))
    assert (climb["moving_time_s"], climb["elapsed_time_s"]) == (6544, 6544)
    lift = garmin_client.row_from_summary(_summary(
        activityType={"typeKey": "strength_training"}, distance=0.0,
        duration=1675.6, elapsedDuration=1675.6, movingDuration=842.0))
    assert lift["moving_time_s"] == 1676  # as Strava counts it
    assert lift["average_speed_mps"] == 0.0


def test_the_race_event_type_tags_a_race_and_unmapped_types_are_camel_cased() -> None:
    race = garmin_client.row_from_summary(_summary(eventType={"typeKey": "race"}))
    assert (race["workout_type"], race["run_type"]) == (1, "race")
    assert garmin_client.sport_type("trail_running") == "TrailRun"
    assert garmin_client.sport_type("indoor_climbing") == "RockClimbing"
    assert garmin_client.sport_type("wheelchair_push_run") == "WheelchairPushRun"
    assert garmin_client.sport_type("fishing_v2") == "Fishing"


def test_a_listed_activity_already_stored_from_strava_is_linked_and_keeps_its_strava_data(conn: sqlite3.Connection) -> None:
    db.upsert_activities(conn, [_strava_row(111, "2026-12-19T06:34:30Z", name="15min LT x 2", workout_type=3)])

    assert source.resolve_garmin_listing(conn, [_summary()]) == []
    got = conn.execute("SELECT name, workout_type, garmin_activity_id FROM activities WHERE activity_id = 111").fetchone()
    assert tuple(got) == ("15min LT x 2", 3, GARMIN_ID)
    # Listed again (the incremental lookback), it stays linked and untouched.
    assert source.resolve_garmin_listing(conn, [_summary()]) == []
    assert conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 1


def test_a_strava_activity_too_far_apart_in_start_time_is_not_a_twin(conn: sqlite3.Connection) -> None:
    db.upsert_activities(conn, [_strava_row(111, "2026-12-19T06:40:00Z")])
    rows = source.resolve_garmin_listing(conn, [_summary()])
    assert [r["activity_id"] for r in rows] == [GARMIN_ID]
    assert conn.execute("SELECT garmin_activity_id FROM activities WHERE activity_id = 111").fetchone()[0] is None


def test_a_new_activity_is_stored_under_its_garmin_id_and_refreshed_by_later_listings(conn: sqlite3.Connection) -> None:
    rows = source.resolve_garmin_listing(conn, [_summary()])
    db.upsert_activities(conn, rows)
    source.link_garmin_rows(conn, rows)
    assert conn.execute("SELECT garmin_activity_id FROM activities WHERE activity_id = ?", [GARMIN_ID]).fetchone()[0] == GARMIN_ID

    renamed = source.resolve_garmin_listing(conn, [_summary(activityName="Tempo 3mi")])
    db.upsert_activities(conn, renamed)
    assert conn.execute("SELECT name FROM activities WHERE activity_id = ?", [GARMIN_ID]).fetchone()[0] == "Tempo 3mi"


def _plan_week_of_dec_14(conn: sqlite3.Connection, days: list[plan.DayInput]) -> int:
    plan_id, version_id = plan.start_plan_draft(conn, title="Winter")
    miles = sum(d.get("target_miles") or 0.0 for d in days)
    plan.upsert_draft_weeks(conn, version_id, [{"week_start": "2026-12-14", "target_miles": miles, "target_workouts": 1, "phase": "base"}])
    plan.upsert_draft_days(conn, version_id, days)
    plan.commit_plan(conn, plan_id, note="ok")
    return plan_id


def test_a_garmin_run_is_named_for_the_session_planned_that_day(conn: sqlite3.Connection) -> None:
    _plan_week_of_dec_14(conn, [
        {"date": "2026-12-19", "slot": "workout", "title": "LT: 3 x 10 min", "target_miles": 7.0},
        {"date": "2026-12-20", "slot": "long", "target_miles": 14.0},
        {"date": "2026-12-18", "slot": "supplementary", "title": "Lift", "target": {"kind": "strength"}},
    ])
    rows = source.resolve_garmin_listing(conn, [
        _summary(),
        _summary(GARMIN_ID + 1, gmt="2026-12-20 06:00:00", startTimeLocal="2026-12-20 15:00:00"),
        _summary(GARMIN_ID + 2, gmt="2026-12-18 06:00:00", startTimeLocal="2026-12-18 15:00:00"),
        _summary(GARMIN_ID + 3, gmt="2026-12-21 06:00:00", startTimeLocal="2026-12-21 15:00:00"),
    ])
    assert [r["name"] for r in rows] == ["LT: 3 x 10 min", "Long run", "千種区 ラン", "千種区 ラン"]

    db.upsert_activities(conn, rows)
    source.link_garmin_rows(conn, rows)
    conn.execute("UPDATE activities SET name = 'Hills', name_edited_at = '2026-12-19' WHERE activity_id = ?", [GARMIN_ID])
    db.upsert_activities(conn, source.resolve_garmin_listing(conn, [_summary()]))
    assert conn.execute("SELECT name FROM activities WHERE activity_id = ?", [GARMIN_ID]).fetchone()[0] == "Hills"


def test_with_more_runs_than_sessions_the_longest_takes_the_planned_name(conn: sqlite3.Connection) -> None:
    _plan_week_of_dec_14(conn, [{"date": "2026-12-19", "slot": "easy", "title": "Easy + strides", "target_miles": 5.0}])
    rows = source.resolve_garmin_listing(conn, [
        _summary(),
        _summary(GARMIN_ID + 1, gmt="2026-12-19 09:00:00", startTimeLocal="2026-12-19 18:00:00", distance=1600.0),
    ])
    assert [r["name"] for r in rows] == ["Easy + strides", "千種区 ラン"]


def test_a_strava_listing_leaves_out_activities_already_stored_from_garmin(conn: sqlite3.Connection) -> None:
    rows = source.resolve_garmin_listing(conn, [_summary()])
    db.upsert_activities(conn, rows)
    source.link_garmin_rows(conn, rows)

    twin = _strava_row(222, "2026-12-19T06:34:10Z")
    other = _strava_row(333, "2026-12-20T06:34:10Z")
    assert [r["activity_id"] for r in source.drop_garmin_twins(conn, [twin, other])] == [333]


def test_each_source_fetches_only_the_activities_it_holds(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, garmin: None) -> None:
    db.upsert_activities(conn, [_strava_row(111, "2026-01-05T08:00:00Z"), _strava_row(112, "2026-02-05T08:00:00Z")])
    conn.execute("UPDATE activities SET garmin_activity_id = 999, description = 'from Strava' WHERE activity_id = 112")
    asked: list[int] = []
    monkeypatch.setattr(garmin_client, "get_laps", lambda aid, gid: asked.append(gid) or [])
    gate = source.gate()

    assert source.fetch_detail(conn, 111, gate) is None  # Strava-only: Garmin has no copy
    assert source.fetch_detail(conn, 112, gate) == []
    assert asked == [999]  # the FIT file alone
    assert conn.execute("SELECT description FROM activities WHERE activity_id = 112").fetchone()[0] == "from Strava"

    monkeypatch.delenv(source.SOURCE_ENV)
    rows = source.resolve_garmin_listing(conn, [_summary()])
    db.upsert_activities(conn, rows)
    source.link_garmin_rows(conn, rows)
    assert source.fetch_streams(conn, GARMIN_ID, source.gate()) is None  # Strava has no copy of a Garmin-created row


def test_a_garmin_rows_description_comes_from_its_summary_without_a_request(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, garmin: None
) -> None:
    rows = source.resolve_garmin_listing(conn, [_summary(description="legs heavy"), _summary(GARMIN_ID + 1, gmt="2026-12-20 06:00:00")])
    db.upsert_activities(conn, rows)
    source.link_garmin_rows(conn, rows)
    monkeypatch.setattr(garmin_client, "get_laps", lambda aid, gid: [])

    source.fetch_detail(conn, GARMIN_ID, source.gate())
    source.fetch_detail(conn, GARMIN_ID + 1, source.gate())
    got = dict(conn.execute("SELECT activity_id, description FROM activities").fetchall())
    assert got == {GARMIN_ID: "legs heavy", GARMIN_ID + 1: ""}
    assert source.fetch_description(conn, GARMIN_ID, source.gate()) == "legs heavy"


def _fit_lap(start: int, **fields: object) -> dict[str, object]:
    lap: dict[str, object] = {
        "start_time": start, "total_distance": 1609.34, "total_timer_time": 497.8, "total_elapsed_time": 501.2,
        "enhanced_avg_speed": 3.233, "avg_heart_rate": 153, "max_heart_rate": 158, "avg_running_cadence": 83,
        "avg_fractional_cadence": 0.5, "total_ascent": 5, "total_fractional_ascent": 0.2, 145: 129,
    }
    lap.update(fields)
    return lap


def test_laps_come_from_the_fit_files_lap_messages_in_order() -> None:
    messages = {"lap_mesgs": [_fit_lap(2000, total_distance=250.0), _fit_lap(1000)]}
    laps = garmin_client.laps_from_fit(messages, 111, GARMIN_ID)
    assert [(lap["lap_index"], lap["lap_id"], lap["distance_m"]) for lap in laps] == [
        (0, GARMIN_ID * 1000, 1609.34), (1, GARMIN_ID * 1000 + 1, 250.0),
    ]
    first = laps[0]
    assert first["activity_id"] == 111
    assert (first["moving_time_s"], first["elapsed_time_s"]) == (498, 501)
    assert (first["average_cadence"], first["total_elevation_gain_m"]) == (83.5, 5.2)
    assert json.loads(first["raw_json"])["145"] == 129  # unnamed fields survive in raw_json


def test_streams_come_from_the_fit_records_with_stravas_smoothing() -> None:
    semicircle = 2**31 / 180.0
    records = [
        {"timestamp": 1000 + i, "distance": 3.0 * i, "enhanced_altitude": 10.0 + 0.3 * i,
         "position_lat": round(35.0 * semicircle), "position_long": round(136.0 * semicircle), "cadence": 85}
        for i in range(12)
    ]
    raw = garmin_client.streams_from_fit({"record_mesgs": list(reversed(records))})

    assert "heartrate" not in raw  # no strap, no stream (as Strava leaves it out)
    df = streams._build_dataframe(streams._raw_to_dict(raw))
    assert df["time_s"].tolist() == list(range(12))
    assert df["velocity_smooth_mps"].iloc[7] == 3.0  # trailing 5 seconds: 15 m in 5 s
    assert df["grade_smooth"].iloc[6] == 10.0  # 1.2 m up over 12 m
    assert df["lat"].iloc[0] == pytest.approx(35.0) and df["lng"].iloc[0] == pytest.approx(136.0)
    assert bool(df["moving"].iloc[7])


def test_speed_is_smoothed_over_seconds_when_the_watch_records_every_few_seconds() -> None:
    records = [{"timestamp": 1000 + t, "distance": float(d)} for t, d in ((0, 0), (4, 8), (8, 16), (12, 36), (13, 41))]
    speed = garmin_client.streams_from_fit({"record_mesgs": records})["velocity_smooth"]["data"]
    assert speed == [0.0, 2.0, 2.0, 3.5, 5.0]


def test_an_encoded_polyline_matches_googles_reference_example() -> None:
    import pandas as pd

    df = pd.DataFrame({"lat": [38.5, 40.7, 43.252], "lng": [-120.2, -120.95, -126.453]})
    assert streams.encoded_polyline(df) == "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
    assert streams.encoded_polyline(pd.DataFrame({"lat": [None], "lng": [None]})) is None


def test_the_gate_waits_out_one_429_and_gives_up_on_a_second(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(garmin_budget.time, "sleep", slept.append)
    answers = iter([GarminHttpError("fit", 429), "ok", GarminHttpError("fit", 429), GarminHttpError("fit", 429)])

    def request() -> str:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    gate = garmin_budget.Gate()
    assert gate.call("fit", request) == "ok"
    with pytest.raises(GarminAllowanceLowError):
        gate.call("fit", request)
    assert slept == [garmin_budget.RETRY_WAIT_S, garmin_budget.RETRY_WAIT_S]


def test_the_gate_never_waits_for_a_page_and_passes_other_errors_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(garmin_budget.time, "sleep", lambda s: pytest.fail("a page request must not wait"))

    def throttled() -> None:
        raise GarminHttpError("detail", 429)

    def missing() -> None:
        raise GarminHttpError("detail", 404)

    with pytest.raises(GarminAllowanceLowError):
        garmin_budget.Gate().call("detail", throttled, interactive=True)
    with pytest.raises(GarminHttpError):
        garmin_budget.Gate().call("detail", missing)


class _FakeResponse:
    def __init__(self, status: int, text: str = "", payload: object = None) -> None:
        self.status_code, self.text, self._payload = status, text, payload
        self.ok = status < 400
        self.content = json.dumps(payload).encode() if payload is not None else text.encode()

    def json(self) -> object:
        return self._payload


class _FakeSession:
    def __init__(self, gets: list[_FakeResponse]) -> None:
        self.gets, self.posts, self.headers_seen = gets, 0, []
        self.headers: dict[str, str] = {}

    def post(self, url: str, headers: dict[str, str], timeout: float) -> _FakeResponse:
        self.posts += 1
        claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 86400}).encode()).decode().rstrip("=")
        return _FakeResponse(200, f"h.{claims}.s{self.posts}")

    def get(self, url: str, headers: dict[str, str], params: object, timeout: float) -> _FakeResponse:
        self.headers_seen.append(headers["Authorization"])
        return self.gets.pop(0)


def test_a_rejected_token_is_exchanged_again_once_and_other_errors_name_only_the_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(garmin_client.API_KEY_ENV, "secret-key")
    session = _FakeSession([_FakeResponse(401), _FakeResponse(200, payload=[_summary()]), _FakeResponse(500, "boom")])
    monkeypatch.setattr(garmin_client, "_session", session)

    assert [s["activityId"] for s in garmin_client.list_activities()] == [GARMIN_ID]
    assert session.posts == 2 and session.headers_seen[0] != session.headers_seen[1]
    with pytest.raises(GarminHttpError) as raised:
        list(garmin_client.list_activities())
    assert raised.value.status == 500 and "secret-key" not in str(raised.value) and "boom" not in str(raised.value)


def test_a_missing_key_is_reported_as_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(garmin_client.API_KEY_ENV, raising=False)
    with pytest.raises(SourceNotConfiguredError):
        list(garmin_client.list_activities())


def test_a_garmin_sync_links_twins_stores_new_runs_and_fetches_their_laps_and_streams(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, garmin: None
) -> None:
    db.upsert_activities(conn, [_strava_row(111, "2026-12-17T06:10:25Z", start="2026-12-17T15:10:25")])
    listed: list[str | None] = []

    def list_activities(after: str | None = None):
        listed.append(after)
        yield _summary(GARMIN_ID - 1, gmt="2026-12-17 06:10:25")  # the Strava row's twin
        yield _summary(startLatitude=None, startLongitude=None)

    lap = garmin_client.laps_from_fit({"lap_mesgs": [_fit_lap(0)]}, GARMIN_ID, GARMIN_ID)
    backfilled: list[object] = []
    monkeypatch.setattr(garmin_client, "list_activities", list_activities)
    monkeypatch.setattr(garmin_client, "get_laps", lambda aid, gid: lap)
    monkeypatch.setattr(sync.terrain_backfill, "run_backfill", lambda *a, **k: backfilled.append(k.get("only_ids")) or 0)

    assert sync.run_sync(conn, full=False, history=False) == 1

    assert listed == ["2026-11-17T15:10:25"]  # the newest stored start less the lookback
    rows = {r["activity_id"]: r for r in conn.execute("SELECT activity_id, garmin_activity_id, laps_synced_at FROM activities")}
    assert rows[111]["garmin_activity_id"] == GARMIN_ID - 1
    assert rows[GARMIN_ID]["garmin_activity_id"] == GARMIN_ID and rows[GARMIN_ID]["laps_synced_at"] is not None
    assert conn.execute("SELECT COUNT(*) FROM laps WHERE activity_id = ?", [GARMIN_ID]).fetchone()[0] == 1
    assert backfilled == [{GARMIN_ID}]


def test_the_garmin_source_reports_no_daily_allowance(monkeypatch: pytest.MonkeyPatch, garmin: None) -> None:
    assert source.daily_calls_remaining() is None
    assert isinstance(source.gate(), garmin_budget.Gate)


def test_a_failed_garmin_request_is_a_source_http_error() -> None:
    assert source.http_status(GarminHttpError("fit", 404)) == 404
    assert source.http_status(requests.RequestException()) is None


def _garmin_runs(conn: sqlite3.Connection, *ids: int) -> None:
    yesterday = date.today() - timedelta(days=1)
    rows = [
        garmin_client.row_from_summary(_summary(
            i, gmt=f"{yesterday} 0{n}:00:00", startTimeLocal=f"{yesterday} 0{n}:00:00", startLatitude=None))
        for n, i in enumerate(ids)
    ]
    db.upsert_activities(conn, rows)
    source.link_garmin_rows(conn, rows)


def _zip(data: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("1_ACTIVITY.fit", data)
    return out.getvalue()


def test_one_bad_fit_file_does_not_fail_a_garmin_sync_and_is_not_asked_for_again_at_once(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, garmin: None
) -> None:
    bad, good = GARMIN_ID, GARMIN_ID + 1
    _garmin_runs(conn, bad, good)
    asked: list[int] = []

    def download(kind: str, path: str, **kwargs: object) -> _FakeResponse:
        garmin_id = int(path.rsplit("/", 1)[1])
        asked.append(garmin_id)
        response = _FakeResponse(200)
        response.content = _zip(b"junk" if garmin_id == bad else b"good")
        return response

    real_decode = garmin_client.decode_fit
    monkeypatch.setattr(garmin_client, "_get", download)
    monkeypatch.setattr(garmin_client, "decode_fit", lambda data: {"lap_mesgs": [_fit_lap(0)]} if data == b"good" else real_decode(data))
    monkeypatch.setattr(garmin_client, "list_activities", lambda after=None: iter([]))
    monkeypatch.setattr(sync.terrain_backfill, "run_backfill", lambda *a, **k: 0)
    streams.store_fit(good, b"a stored file that no longer decodes")

    sync.run_sync(conn, full=False, history=False)
    sync.run_sync(conn, full=False, history=False)

    assert sorted(asked) == [bad, good]
    assert gzip.decompress(streams.fit_path(good).read_bytes()) == b"good"
    assert not streams.fit_path(bad).exists()
    assert [tuple(r) for r in conn.execute("SELECT activity_id, reason FROM garmin_file_issues")] == [(bad, garmin_issues.BAD_FILE)]
    assert conn.execute("SELECT COUNT(*) FROM laps WHERE activity_id = ?", [good]).fetchone()[0] == 1


def test_bad_fit_files_are_not_a_service_failure_that_aborts_the_backfill(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, garmin: None
) -> None:
    ids = [GARMIN_ID + i for i in range(terrain_backfill.MAX_CONSECUTIVE_SERVICE_FAILURES + 1)]
    _garmin_runs(conn, *ids)

    def unreadable(activity_id: int, garmin_id: int) -> None:
        raise GarminFileError("did not decode")

    monkeypatch.setattr(garmin_client, "get_streams", unreadable)

    assert terrain_backfill.run_backfill(conn, lambda *a: None) == 0
    assert conn.execute("SELECT COUNT(*) FROM garmin_file_issues").fetchone()[0] == len(ids)
