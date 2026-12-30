"""Garmin Connect Personal API: the activity source used when MILES_SOURCE=garmin.

Talks to Garmin's official Personal API (personal.connectapi.garmin.com) with a
personal API key the athlete creates in Garmin Connect's settings
(GARMIN_CONNECT_API_KEY). The key is exchanged for a short-lived bearer token,
held in memory only.

Two kinds of request:
  - the activity list (summaries, newest first, paged; a summary carries the
    description when there is one)
  - the activity's original FIT file, which carries both its laps and its
    per-second records; one download covers what Strava needs separate laps
    and streams requests for. The FIT file is kept beside the raw streams
    (streams.fit_path) as ground truth, so laps and streams never download it
    twice.

Rows come out in the shapes the rest of miles already reads: ActivityRow with
Strava's sport_type names, LapRow, and stream data shaped like Strava's stream
JSON (streams.cache_streams). Every response is counted in the request ledger
under the "garmin" service.
"""

import base64
import gzip
import io
import json
import logging
import math
import os
import threading
import time
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
from typing import cast

import requests

from . import http_client, streams
from . import strava_client  # noqa: F401 -- importing it loads the dotenv file (MILES_ENV_FILE)
from .db import WORKOUT_TYPE_MAP, ActivityRow, LapRow
from .errors import GarminFileError, GarminHttpError, GarminNotConfiguredError, GarminUnavailableError

_logger = logging.getLogger(__name__)

API_KEY_ENV = "GARMIN_CONNECT_API_KEY"
BASE_URL = "https://personal.connectapi.garmin.com"
HOST = "personal.connectapi.garmin.com"
SERVICE = "garmin"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ACTIVITY_URL = "https://connect.garmin.com/modern/activity/{}"

REQUEST_TIMEOUT_S = 30.0
# A bearer token is replaced when it has less than this long to live.
REFRESH_MARGIN_S = 3600.0
# Garmin publishes no rate limit for the Personal API; this pace keeps a sync
# far below anything a person clicking through Garmin Connect would generate.
MIN_INTERVAL_S = 1.0
PAGE_SIZE = 100
# Lap ids are synthesized as garmin_id * LAP_ID_FACTOR + lap position.
LAP_ID_FACTOR = 1000
# Samples slower than this are not "moving" (Strava's moving stream).
MOVING_SPEED_MPS = 0.5
# Strava's smoothing, reproduced (checked against the same run through both):
# velocity_smooth is distance over time since the last sample at least
# VELOCITY_WINDOW_S seconds earlier, grade_smooth the grade across
# GRADE_HALF_WINDOW samples either side.
VELOCITY_WINDOW_S = 5
GRADE_HALF_WINDOW = 2
# Shortest horizontal run, in meters, a grade is computed over.
GRADE_MIN_RUN_M = 1.0

_SEMICIRCLE_DEG = 180.0 / 2**31
_TRANSPORT_ERRORS = (requests.RequestException,)

# Garmin activity typeKey -> Strava sport_type, for every type miles has seen
# or treats specially. Anything else falls back to its parent type's mapping,
# then to the CamelCased key.
SPORT_TYPES: dict[str, str] = {
    "running": "Run", "street_running": "Run", "track_running": "Run", "treadmill_running": "Run",
    "indoor_running": "Run", "obstacle_run": "Run", "ultra_run": "Run", "canicross": "Run",
    "trail_running": "TrailRun", "virtual_run": "VirtualRun",
    "cycling": "Ride", "road_biking": "Ride", "gravel_cycling": "GravelRide", "mountain_biking": "MountainBikeRide",
    "indoor_cycling": "Ride", "virtual_ride": "VirtualRide", "e_bike_fitness": "EBikeRide",
    "e_bike_mountain": "EMountainBikeRide",
    "hiking": "Hike", "rucking": "Hike", "walking": "Walk", "casual_walking": "Walk", "speed_walking": "Walk",
    "indoor_climbing": "RockClimbing", "bouldering": "RockClimbing", "rock_climbing": "RockClimbing",
    "strength_training": "WeightTraining", "hiit": "HighIntensityIntervalTraining", "yoga": "Yoga",
    "pilates": "Pilates", "indoor_cardio": "Workout", "fitness_equipment": "Workout", "elliptical": "Elliptical",
    "stair_climbing": "StairStepper", "indoor_rowing": "Rowing", "rowing_v2": "Rowing",
    "resort_skiing": "AlpineSki", "resort_skiing_snowboarding_ws": "Snowboard", "resort_snowboarding": "Snowboard",
    "backcountry_skiing": "BackcountrySki", "backcountry_skiing_snowboarding_ws": "BackcountrySki",
    "backcountry_snowboarding": "Snowboard", "cross_country_skiing_ws": "NordicSki", "skate_skiing_ws": "NordicSki",
    "snow_shoe_ws": "Snowshoe",
    "sailing_v2": "Sail", "windsurfing_v2": "Windsurf", "stand_up_paddleboarding_v2": "StandUpPaddling",
    "kayaking_v2": "Kayaking", "surfing_v2": "Surfing", "kiteboarding_v2": "Kitesurf",
    "lap_swimming": "Swim", "open_water_swimming": "Swim", "swimming": "Swim",
}
_RUNNING_KEYS = frozenset(k for k, v in SPORT_TYPES.items() if v in ("Run", "TrailRun", "VirtualRun"))
_CYCLING_KEYS = frozenset(k for k, v in SPORT_TYPES.items() if "Ride" in v)


def configured() -> bool:
    return bool(os.environ.get(API_KEY_ENV, "").strip())


# --- transport -------------------------------------------------------------

_token_lock = threading.Lock()
_token: str | None = None
_token_expires_at = 0.0
_pace_lock = threading.Lock()
_last_request_at = 0.0
_session: requests.Session | None = None


def _http() -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers["User-Agent"] = http_client.user_agent()
    return _session


def _report(kind: str, status: int | str) -> None:
    http_client.report(SERVICE, HOST, status, kind)


def _pace() -> None:
    """Wait until MIN_INTERVAL_S has passed since the previous request started."""
    global _last_request_at
    with _pace_lock:
        wait = _last_request_at + MIN_INTERVAL_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()


def _jwt_expiry(token: str) -> float:
    """The JWT's `exp` claim (not verified: only used to know when to refresh)."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        raise GarminUnavailableError("Garmin token response was not a JWT with an expiry") from None


def _forget_token() -> None:
    global _token
    with _token_lock:
        _token = None


def _current_token() -> str:
    """The bearer token, exchanged for the API key when missing or within
    REFRESH_MARGIN_S of expiring. Held in memory only."""
    global _token, _token_expires_at
    with _token_lock:
        if _token is not None and _token_expires_at - time.time() > REFRESH_MARGIN_S:
            return _token
        key = os.environ.get(API_KEY_ENV, "").strip()
        if not key:
            raise GarminNotConfiguredError
        _pace()
        try:
            response = _http().post(
                BASE_URL + TOKEN_PATH,
                headers={"Accept": "*/*", "Authorization": f"ApiKey {key}"},
                timeout=REQUEST_TIMEOUT_S,
            )
        except _TRANSPORT_ERRORS as e:
            _report("token", "error")
            raise GarminUnavailableError(f"Garmin token request failed ({type(e).__name__})") from None
        _report("token", response.status_code)
        if not response.ok:
            if response.status_code != 429:
                http_client.report_outcome(SERVICE, response.status_code)
            raise GarminHttpError("token", response.status_code)
        token = response.text.strip()
        _token, _token_expires_at = token, _jwt_expiry(token)
        return token


def _get(kind: str, path: str, params: Mapping[str, str | int] | None = None, accept: str = "application/json") -> requests.Response:
    """GET a Personal API path. A 401 drops the token and is retried once with
    a fresh one (a token can be revoked before its expiry); any other error
    status raises GarminHttpError, a missing response GarminUnavailableError."""
    for attempt in (1, 2):
        token = _current_token()
        _pace()
        try:
            response = _http().get(
                BASE_URL + path,
                headers={"Authorization": f"Bearer {token}", "Accept": accept},
                params=params,
                timeout=REQUEST_TIMEOUT_S,
            )
        except _TRANSPORT_ERRORS as e:
            _report(kind, "error")
            raise GarminUnavailableError(f"Garmin {kind} request failed ({type(e).__name__})") from None
        _report(kind, response.status_code)
        if response.status_code == 401 and attempt == 1:
            _forget_token()
            continue
        if not response.ok:
            if response.status_code in (401, 403):
                http_client.report_outcome(SERVICE, response.status_code)
            raise GarminHttpError(kind, response.status_code)
        return response
    raise AssertionError("unreachable")


def _json(response: requests.Response, kind: str) -> object:
    try:
        return response.json() if response.content else None
    except ValueError:
        raise GarminUnavailableError(f"Garmin {kind} response was not JSON") from None


# --- activities ------------------------------------------------------------

def list_activities(after_local: str | None = None) -> Iterator[dict[str, object]]:
    """Activity summaries, newest first, whose start is on or after the local
    date of `after_local` (an athlete-local ISO datetime); every activity when
    None. Garmin filters by calendar date, so the day before is asked for too:
    re-listing a known activity is harmless (the upsert is idempotent)."""
    params: dict[str, str | int] = {"limit": PAGE_SIZE}
    if after_local:
        params["startDate"] = (datetime.fromisoformat(after_local) - timedelta(days=1)).date().isoformat()
    start = 0
    while True:
        page = _json(_get("activities", "/activitylist-service/activities/search/activities", {**params, "start": start}), "activities")
        if not isinstance(page, list):
            raise GarminUnavailableError("Garmin activity list was not a JSON list")
        for summary in page:
            if isinstance(summary, dict):
                yield cast(dict[str, object], summary)
        if len(page) < PAGE_SIZE:
            return
        start += PAGE_SIZE


def download_fit(garmin_id: int) -> bytes:
    """The activity's original FIT file, unzipped from Garmin's download."""
    response = _get(
        "fit",
        f"/download-service/files/activity/{garmin_id}",
        accept="application/zip, application/x-zip-compressed, application/octet-stream",
    )
    try:
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".fit")]
            if not names:
                raise GarminFileError("Garmin activity download held no FIT file")
            return archive.read(names[0])
    except (zipfile.BadZipFile, zlib.error):
        raise GarminFileError("Garmin activity download was not a readable ZIP file") from None


def fit_messages(activity_id: int, garmin_id: int) -> dict[str, list[dict[str, object]]]:
    """The decoded FIT messages for an activity, from the stored file when
    there is one, else downloaded, and stored once it has decoded. A stored
    file that cannot be read is removed and downloaded again."""
    path = streams.fit_path(activity_id)
    if path.exists():
        try:
            return decode_fit(gzip.decompress(path.read_bytes()))
        except (GarminFileError, OSError, EOFError, zlib.error):
            _logger.warning("Stored FIT file of activity %s is unreadable; downloading it again", activity_id)
            path.unlink()
    data = download_fit(garmin_id)
    messages = decode_fit(data)
    streams.store_fit(activity_id, data)
    return messages


def decode_fit(data: bytes) -> dict[str, list[dict[str, object]]]:
    """FIT bytes -> {message name: [message fields]}, via Garmin's FIT SDK.
    Timestamps stay as FIT epoch seconds."""
    from garmin_fit_sdk import Decoder, Stream  # type: ignore[import-untyped]

    decoder = Decoder(Stream.from_byte_array(bytearray(data)))
    messages, errors = decoder.read(convert_datetimes_to_dates=False)
    if errors:
        raise GarminFileError(f"Garmin FIT file did not decode ({type(errors[0]).__name__})")
    return cast(dict[str, list[dict[str, object]]], messages)


def get_laps(activity_id: int, garmin_id: int) -> list[LapRow]:
    return laps_from_fit(fit_messages(activity_id, garmin_id), activity_id, garmin_id)


def get_streams(activity_id: int, garmin_id: int) -> dict[str, dict[str, object]]:
    return streams_from_fit(fit_messages(activity_id, garmin_id))


# --- mapping ---------------------------------------------------------------

def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _int(value: object) -> int | None:
    n = _num(value)
    return None if n is None else int(round(n))


def _type_key(summary: Mapping[str, object]) -> str:
    activity_type = summary.get("activityType")
    if isinstance(activity_type, dict):
        key = cast(dict[str, object], activity_type).get("typeKey")
        if isinstance(key, str):
            return key
    return "other"


def sport_type(type_key: str) -> str:
    """Strava's sport_type name for a Garmin typeKey."""
    if type_key in SPORT_TYPES:
        return SPORT_TYPES[type_key]
    return "".join(part.capitalize() for part in type_key.removesuffix("_v2").removesuffix("_ws").split("_")) or "Workout"


def utc_start(summary: Mapping[str, object]) -> str | None:
    """The summary's UTC start as `YYYY-MM-DDTHH:MM:SSZ`, Strava's format."""
    gmt = summary.get("startTimeGMT")
    return f"{gmt.replace(' ', 'T')}Z" if isinstance(gmt, str) and gmt else None


def row_from_summary(summary: Mapping[str, object]) -> ActivityRow:
    """An ActivityRow from one activity-list summary. Garmin's "race" event
    type is the one run-type tag it has; everything else is left for
    inference (workout_type 0)."""
    activity_id = summary.get("activityId")
    if not isinstance(activity_id, int):
        raise GarminUnavailableError("Garmin activity summary had no activityId")
    type_key = _type_key(summary)
    event_type = summary.get("eventType")
    event_key = cast(dict[str, object], event_type).get("typeKey") if isinstance(event_type, dict) else None
    workout_type = 1 if event_key == "race" else 0

    local = summary.get("startTimeLocal")
    start_date = local.replace(" ", "T") if isinstance(local, str) and local else None
    distance = _num(summary.get("distance"))
    elapsed = _num(summary.get("elapsedDuration")) or _num(summary.get("duration"))
    # Garmin's moving time is 0 for a climb and partial for strength work;
    # Strava counts the whole of an activity with no distance as moving.
    moving = _num(summary.get("movingDuration")) if distance else None
    moving = moving or elapsed
    # Strava's average speed is over moving time; Garmin's over elapsed time.
    average_speed = distance / moving if distance is not None and moving else _num(summary.get("averageSpeed"))
    cadence: float | None = None
    if type_key in _RUNNING_KEYS:
        steps = _num(summary.get("averageRunningCadenceInStepsPerMinute"))
        cadence = steps / 2 if steps is not None else None  # Strava counts one foot
    elif type_key in _CYCLING_KEYS:
        cadence = _num(summary.get("averageBikingCadenceInRevPerMinute"))
    name = summary.get("activityName")
    return {
        "activity_id": activity_id,
        "name": name if isinstance(name, str) else None,
        "sport_type": sport_type(type_key),
        "start_date": start_date,
        "workout_type": workout_type,
        "run_type": WORKOUT_TYPE_MAP.get(workout_type, "easy"),
        "distance_m": distance,
        "moving_time_s": _int(moving),
        "elapsed_time_s": _int(elapsed),
        "total_elevation_gain_m": _num(summary.get("elevationGain")),
        "average_speed_mps": average_speed,
        "max_speed_mps": _num(summary.get("maxSpeed")),
        "average_heartrate": _num(summary.get("averageHR")),
        "max_heartrate": _num(summary.get("maxHR")),
        "average_cadence": cadence,
        "gear_id": None,
        "strava_url": ACTIVITY_URL.format(activity_id),
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "start_lat": _num(summary.get("startLatitude")),
        "start_lng": _num(summary.get("startLongitude")),
        "raw_json": json.dumps(summary, ensure_ascii=False),
    }


def _jsonable(message: Mapping[object, object]) -> str:
    return json.dumps({str(k): v for k, v in message.items()}, default=str, ensure_ascii=False)


def _cadence(message: Mapping[object, object], whole: str, fraction: str) -> float | None:
    base = _num(message.get(whole))
    if base is None:
        return None
    return base + (_num(message.get(fraction)) or 0.0)


def _ascent(lap: Mapping[object, object]) -> float | None:
    whole = _num(lap.get("total_ascent"))
    if whole is None:
        return None
    return round(whole + (_num(lap.get("total_fractional_ascent")) or 0.0), 2)


def laps_from_fit(messages: Mapping[str, list[dict[str, object]]], activity_id: int, garmin_id: int) -> list[LapRow]:
    """LapRows from the FIT file's lap messages, in recorded order, indexed
    from 0 like Strava's. Lap ids are synthesized from the Garmin id."""
    laps = sorted(messages.get("lap_mesgs", []), key=lambda m: _num(m.get("start_time")) or 0.0)
    if len(laps) >= LAP_ID_FACTOR:
        raise GarminFileError(f"Garmin activity {garmin_id} has {len(laps)} laps; at most {LAP_ID_FACTOR - 1} fit the lap id scheme")
    rows: list[LapRow] = []
    for index, lap in enumerate(laps):
        lap = cast(dict[object, object], lap)
        distance = _num(lap.get("total_distance"))
        moving = _num(lap.get("total_moving_time")) or _num(lap.get("total_timer_time"))
        speed = _num(lap.get("enhanced_avg_speed")) or _num(lap.get("avg_speed"))
        if speed is None and distance is not None and moving:
            speed = distance / moving
        rows.append({
            "lap_id": garmin_id * LAP_ID_FACTOR + index,
            "activity_id": activity_id,
            "lap_index": index,
            "distance_m": distance,
            "moving_time_s": _int(moving),
            "elapsed_time_s": _int(lap.get("total_elapsed_time")),
            "average_speed_mps": speed,
            "average_heartrate": _num(lap.get("avg_heart_rate")),
            "max_heartrate": _num(lap.get("max_heart_rate")),
            "average_cadence": _cadence(lap, "avg_running_cadence", "avg_fractional_cadence")
            or _cadence(lap, "avg_cadence", "avg_fractional_cadence"),
            "total_elevation_gain_m": _ascent(lap),
            "pace_zone": None,
            "raw_json": _jsonable(lap),
        })
    return rows


def _stream(kind: str, data: list[object]) -> dict[str, object]:
    """One stream in the shape of Strava's stream JSON."""
    return {"type": kind, "data": data, "series_type": "time", "original_size": len(data), "resolution": "high"}


def _filled(values: list[float | None]) -> list[float | None]:
    """Forward-filled, then the leading gap back-filled."""
    out: list[float | None] = []
    last: float | None = None
    for v in values:
        last = v if v is not None else last
        out.append(last)
    first = next((v for v in out if v is not None), None)
    return [first if v is None else v for v in out]


def _velocity_smooth(time_s: list[int], distance: list[float | None]) -> list[float | None]:
    """Speed per sample since the last sample at least VELOCITY_WINDOW_S
    earlier, as Strava's velocity_smooth (FIT files carry the device's own
    speed instead). Counted in time because a watch may record a sample every
    few seconds rather than every second."""
    out: list[float | None] = []
    j = 0
    for i in range(len(time_s)):
        while j + 1 < i and time_s[i] - time_s[j + 1] >= VELOCITY_WINDOW_S:
            j += 1
        d_i, d_j, dt = distance[i], distance[j], time_s[i] - time_s[j]
        out.append(round((d_i - d_j) / dt, 2) if d_i is not None and d_j is not None and dt > 0 else 0.0)
    return out


def _grade_smooth(distance: list[float | None], altitude: list[float | None]) -> list[float | None]:
    """Percent grade per sample over a centered window of samples, as
    Strava's grade_smooth (which FIT files do not carry)."""
    alt = _filled(altitude)
    n = len(distance)
    grades: list[float | None] = []
    for i in range(n):
        lo, hi = max(0, i - GRADE_HALF_WINDOW), min(n - 1, i + GRADE_HALF_WINDOW)
        d_lo, d_hi, a_lo, a_hi = distance[lo], distance[hi], alt[lo], alt[hi]
        if d_lo is None or d_hi is None or a_lo is None or a_hi is None or d_hi - d_lo < GRADE_MIN_RUN_M:
            grades.append(0.0)
            continue
        grades.append(round(max(-50.0, min(50.0, (a_hi - a_lo) / (d_hi - d_lo) * 100)), 1))
    return grades


def streams_from_fit(messages: Mapping[str, list[dict[str, object]]]) -> dict[str, dict[str, object]]:
    """Strava-shaped streams from the FIT file's records: time (seconds since
    the first record), distance, latlng, altitude, velocity_smooth, heartrate,
    cadence, temp, moving, and a computed grade_smooth. A stream with no value
    at all is left out, as Strava leaves out a sensor that was not there."""
    records = [
        cast(dict[object, object], r) for r in messages.get("record_mesgs", []) if _num(r.get("timestamp")) is not None
    ]
    records.sort(key=lambda r: cast(float, _num(r.get("timestamp"))))
    if not records:
        return {}
    t0 = cast(float, _num(records[0].get("timestamp")))

    def column(*names: str) -> list[float | None]:
        return [next((v for v in (_num(r.get(n)) for n in names) if v is not None), None) for r in records]

    distance: list[float | None] = _filled(column("distance"))
    if distance and distance[0] is None:
        distance = [0.0 for _ in distance]
    time_s = [int(round(cast(float, _num(r.get("timestamp"))) - t0)) for r in records]
    has_distance = any(v is not None for v in column("distance"))
    speed = _velocity_smooth(time_s, distance) if has_distance else column("enhanced_speed", "speed")
    altitude = column("enhanced_altitude", "altitude")
    lat, lng = column("position_lat"), column("position_long")
    latlng: list[object] = [
        [round(a * _SEMICIRCLE_DEG, 7), round(b * _SEMICIRCLE_DEG, 7)] if a is not None and b is not None else None
        for a, b in zip(lat, lng)
    ]
    out: dict[str, dict[str, object]] = {
        "time": _stream("time", list(time_s)),
        "distance": _stream("distance", list(distance)),
    }
    candidates: dict[str, list[object]] = {
        "latlng": latlng,
        "altitude": list(altitude),
        "velocity_smooth": list(speed),
        "heartrate": list(column("heart_rate")),
        "cadence": list(column("cadence")),
        "temp": list(column("temperature")),
    }
    for kind, data in candidates.items():
        if any(v is not None for v in data):
            out[kind] = _stream(kind, data)
    if any(v is not None for v in speed):
        out["moving"] = _stream("moving", [v is not None and v >= MOVING_SPEED_MPS for v in speed])
    if any(v is not None for v in altitude):
        out["grade_smooth"] = _stream("grade_smooth", list(_grade_smooth(distance, altitude)))
    return out
