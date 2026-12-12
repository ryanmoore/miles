import pytest
from helpers import line_points, make_gpx, memory_db, trkpt as _trkpt

from miles import gpx_parse, routes as routes_service


def _gpx_single_track(n: int = 40, ele0: float | None = 100.0) -> bytes:
    return make_gpx(line_points(n, ele0=ele0), name="Test Track")


def _gpx_multi_track(names: list[str]) -> bytes:
    tracks = []
    for i, name in enumerate(names):
        pts = "".join(_trkpt(40.0 + i + j * 0.0002, -105.0, None) for j in range(10))
        tracks.append(f"<trk><name>{name}</name><trkseg>{pts}</trkseg></trk>")
    return f"""<?xml version="1.0"?>
<gpx version="1.1" creator="Test" xmlns="http://www.topografix.com/GPX/1/1">{''.join(tracks)}</gpx>""".encode("utf-8")


def test_upload_and_derive_single_track_with_and_without_elevation():
    conn = memory_db()
    route_ids = routes_service.upload_gpx(conn, _gpx_single_track(), "track.gpx", name="Ridge Loop", source="alltrails", tags=["hike"])
    assert len(route_ids) == 1
    detail = routes_service.get_route(conn, route_ids[0])
    assert detail["name"] == "Ridge Loop"
    assert detail["source"] == "alltrails"
    assert detail["tags"] == ["hike"]
    assert detail["has_elevation"] is True
    assert detail["gain_m"] is not None and detail["gain_m"] > 0
    assert detail["distance_m"] is not None and detail["distance_m"] > 0
    assert detail["shape"] in ("loop", "out_and_back", "point_to_point")

    flat = routes_service.get_route(conn, routes_service.upload_gpx(conn, _gpx_single_track(ele0=None), "flat.gpx", name="No Ele")[0])
    assert flat["has_elevation"] is False
    assert flat["gain_m"] is None
    assert flat["loss_m"] is None
    assert flat["ft_per_mi"] is None
    assert flat["grade_bands"] is None
    assert flat["climbs"] == []


def test_upload_multi_track_names_each_route():
    conn = memory_db()
    route_ids = routes_service.upload_gpx(
        conn, _gpx_multi_track(["Leg 1", "Leg 2"]), "course.gpx", name="Race", source="caltopo"
    )
    assert len(route_ids) == 2
    names = {routes_service.get_route(conn, rid)["name"] for rid in route_ids}
    assert names == {"Race — Leg 1", "Race — Leg 2"}


def test_downloading_a_single_track_gpx_returns_the_uploaded_bytes():
    conn = memory_db()
    data = _gpx_single_track()
    [route_id] = routes_service.upload_gpx(conn, data, "upload.gpx", name="Ridge Loop")
    assert routes_service.get_route_gpx(conn, route_id) == ("Ridge Loop.gpx", data)


def test_downloading_one_route_of_a_multi_track_file_returns_only_its_track():
    conn = memory_db()
    route_ids = routes_service.upload_gpx(conn, _gpx_multi_track(["Leg 1", "Leg 2"]), "course.gpx")
    filename, data = routes_service.get_route_gpx(conn, route_ids[1])
    assert filename == "Leg 2.gpx"
    [track] = gpx_parse.parse_gpx_bytes(data)["tracks"]
    assert track["gpx_name"] == "Leg 2"
    assert len(track["points"]) == 10
    assert track["points"][0][0] == pytest.approx(41.0)


def test_gpx_download_filename_survives_quotes_slashes_and_non_latin_names():
    from urllib.parse import unquote

    from fastapi.testclient import TestClient

    from miles import api

    client = TestClient(api.app)
    res = client.post(
        "/api/routes/upload",
        files={"file": ("t.gpx", _gpx_single_track(), "application/gpx+xml")},
        data={"name": '富士山 "Fuji" 10/12'},
    )
    assert res.status_code == 200, res.text
    gpx = client.get(f"/api/routes/{res.json()[0]['route_id']}/gpx")
    assert gpx.status_code == 200
    disposition = gpx.headers["content-disposition"]
    assert 'filename="___ Fuji 10 12.gpx"' in disposition
    assert unquote(disposition.split("filename*=UTF-8''")[1]) == "富士山 Fuji 10 12.gpx"


def test_upload_dedupes_identical_bytes_by_sha256():
    conn = memory_db()
    data = _gpx_single_track()
    ids1 = routes_service.upload_gpx(conn, data, "a.gpx", name="First")
    ids2 = routes_service.upload_gpx(conn, data, "a.gpx", name="Second")
    assert ids1 == ids2
    file_count = conn.execute("SELECT COUNT(*) FROM gpx_files").fetchone()[0]
    assert file_count == 1
    # Metadata from the first upload wins; a dedup reupload doesn't overwrite it.
    assert routes_service.get_route(conn, ids1[0])["name"] == "First"


def test_waypoints_are_snapped_along_the_route():
    conn = memory_db()
    # Insert a waypoint near the 5th point manually by re-uploading a file with a wpt.
    body = f"""<?xml version="1.0"?>
<gpx version="1.1" creator="Test" xmlns="http://www.topografix.com/GPX/1/1">
<wpt lat="40.0008" lon="-105.0"><name>Aid</name><desc>near start</desc></wpt>
<trk><name>T</name><trkseg>{''.join(_trkpt(40.0 + i * 0.0002, -105.0, None) for i in range(40))}</trkseg></trk>
</gpx>""".encode("utf-8")
    route_ids = routes_service.upload_gpx(conn, body, "wpt.gpx")
    detail = routes_service.get_route(conn, route_ids[0])
    assert len(detail["waypoints"]) == 1
    wp = detail["waypoints"][0]
    assert wp["name"] == "Aid"
    assert wp["dist_m"] > 0
    assert wp["offset_m"] < 50


def test_update_route_name_notes_tags():
    conn = memory_db()
    route_ids = routes_service.upload_gpx(conn, _gpx_single_track(), "a.gpx", name="Old")
    updated = routes_service.update_route(conn, route_ids[0], name="New", tags=["x", "y"])
    assert updated["name"] == "New"
    assert updated["tags"] == ["x", "y"]
    # Omitted fields (notes here) stay unchanged.
    assert updated["notes"] is None


def test_a_deleted_route_stays_deleted_after_a_full_derive_and_uploading_its_file_again_restores_it():
    conn = memory_db()
    route_ids = routes_service.upload_gpx(conn, _gpx_single_track(), "a.gpx")
    routes_service.delete_route(conn, route_ids[0])
    with pytest.raises(routes_service.RouteNotFoundError):
        routes_service.get_route(conn, route_ids[0])

    routes_service.derive_all_routes(conn)

    assert conn.execute("SELECT COUNT(*) FROM routes").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM gpx_files").fetchone()[0] == 0
    for table in ("route_points", "route_climbs", "route_grade_bands", "route_waypoints"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

    multi = _gpx_multi_track(["A", "B", "C"])
    ids = routes_service.upload_gpx(conn, multi, "m.gpx")
    routes_service.delete_route(conn, ids[1])
    routes_service.derive_all_routes(conn)
    assert {r["route_id"] for r in routes_service.list_routes(conn)} == {ids[0], ids[2]}  # the other tracks stay
    assert conn.execute("SELECT COUNT(*) FROM gpx_files").fetchone()[0] == 1

    routes_service.upload_gpx(conn, multi, "m.gpx")
    assert len(routes_service.list_routes(conn)) == 3


def test_list_routes_filters_by_distance_and_tag():
    conn = memory_db()
    short_ids = routes_service.upload_gpx(conn, _gpx_single_track(n=10), "short.gpx", name="Short", tags=["a"])
    long_ids = routes_service.upload_gpx(conn, _gpx_single_track(n=200), "long.gpx", name="Long", tags=["b"])
    all_routes = routes_service.list_routes(conn)
    assert {r["route_id"] for r in all_routes} == {short_ids[0], long_ids[0]}

    tagged = routes_service.list_routes(conn, tag="a")
    assert {r["route_id"] for r in tagged} == {short_ids[0]}

    short_detail = routes_service.get_route(conn, short_ids[0])
    narrow = routes_service.list_routes(conn, max_distance_m=short_detail["distance_m"] + 1)
    assert {r["route_id"] for r in narrow} == {short_ids[0]}


def test_derive_all_routes_is_idempotent_and_a_version_bump_reruns_it():
    conn = memory_db()
    route_ids = routes_service.upload_gpx(conn, _gpx_single_track(), "a.gpx", name="A")
    before = routes_service.get_route(conn, route_ids[0])
    routes_service.derive_all_routes(conn)
    after = routes_service.get_route(conn, route_ids[0])
    assert before["distance_m"] == after["distance_m"]
    assert before["gain_m"] == after["gain_m"]
    assert before["name"] == after["name"]  # user metadata untouched by re-derive

    conn.execute("UPDATE meta SET value = '0' WHERE key = 'route_derive_version'")
    conn.commit()
    routes_service.ensure_routes_derived(conn)  # a version bump reruns the derive
    row = conn.execute("SELECT value FROM meta WHERE key = 'route_derive_version'").fetchone()
    assert row["value"] == str(routes_service.ROUTE_DERIVE_VERSION)


