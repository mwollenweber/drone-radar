"""Tests for the terminal-track trial's summary and its comparison with logged flights."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import json
import logging
import math
import subprocess
import urllib.error

import pytest

from droneradar import config, swim, tais

START = 1_796_353_200.0  # 2026-12-04T03:00:00Z
LAT = 29.95
PATH = [(LAT, -90.08), (LAT, -90.06)]
MINUTE = 60.0
# One degree of longitude at this latitude, in metres.
LON_M = math.radians(1.0) * math.cos(math.radians(LAT)) * 6_371_000.0


def row(seconds, lat=LAT, lon=-90.07, coop=False, tracked=True, **track):
    if tracked:
        track.setdefault("trackNum", "7")
    return {
        "recv": START + seconds,
        "t": START + seconds,
        "src": "MSY",
        "lat": lat,
        "lon": lon,
        "tracked": tracked,
        "coop": coop,
        "track": {key: str(value) for key, value in track.items()},
    }


def flight(takeoff_min, landing_min, paths=(PATH,), name="f1"):
    return swim.Flight(
        name, START + takeoff_min * MINUTE, START + landing_min * MINUTE, [list(p) for p in paths]
    )


def test_distance_is_to_the_nearest_point_of_any_segment():
    assert swim.distance_m(LAT, -90.07, PATH) == pytest.approx(0.0, abs=0.01)
    north = LAT + math.degrees(500.0 / 6_371_000.0)
    assert swim.distance_m(north, -90.07, PATH) == pytest.approx(500.0, rel=1e-3)
    assert swim.distance_m(LAT, -90.05, PATH) == pytest.approx(0.01 * LON_M, rel=1e-3)
    assert swim.distance_m(LAT, -90.07, [(LAT, -90.08)]) == pytest.approx(0.01 * LON_M, rel=1e-3)
    assert swim.distance_m(LAT, -90.07, [(LAT, -90.08), (LAT, -90.08)]) == pytest.approx(
        0.01 * LON_M, rel=1e-3
    )
    assert swim.distance_m(LAT, -90.07, []) == math.inf


def test_thin_drops_crowded_vertices_but_keeps_both_ends():
    step = 10.0 / LON_M
    crowded = [(LAT, -90.08 + step * index) for index in range(11)]
    kept = swim.thin(crowded, step_m=25.0)
    assert kept[0] == crowded[0]
    assert kept[-1] == crowded[-1]
    assert kept == [crowded[0], crowded[3], crowded[6], crowded[9], crowded[10]]
    assert swim.thin([(LAT, -90.08)]) == [(LAT, -90.08)]
    assert not swim.thin([])


def test_subtract_and_overlap_cut_and_clip_spans():
    assert swim.subtract([(0.0, 10.0)], [(2.0, 4.0), (8.0, 12.0)]) == [(0.0, 2.0), (4.0, 8.0)]
    assert swim.subtract([(0.0, 10.0)], [(-5.0, 20.0)]) == []
    assert swim.overlap([(0.0, 10.0), (20.0, 30.0)], [(5.0, 25.0)]) == [(5.0, 10.0), (20.0, 25.0)]
    assert swim.overlap([(0.0, 10.0)], [(10.0, 20.0)]) == []


def test_control_hour_leaves_out_the_minutes_after_landing_and_other_flights():
    ours = flight(120, 130)
    other = (START + 80 * MINUTE, START + 90 * MINUTE)
    during, control = swim.periods(ours, [other], [(START, START + 400 * MINUTE)])
    settle = config.CLUSTER_WINDOW_MIN
    assert during == [(ours.takeoff, ours.landing)]
    assert control == [
        (START + 60 * MINUTE, START + 80 * MINUTE),
        (START + (90 + settle) * MINUTE, START + 120 * MINUTE),
        (START + (130 + settle) * MINUTE, START + 190 * MINUTE),
    ]


def test_periods_count_only_the_time_the_recorder_was_receiving():
    ours = flight(120, 130)
    during, control = swim.periods(ours, [], [(START + 125 * MINUTE, START + 150 * MINUTE)])
    assert during == [(START + 125 * MINUTE, ours.landing)]
    assert control == [(START + (130 + config.CLUSTER_WINDOW_MIN) * MINUTE, START + 150 * MINUTE)]


def _beats(tmp_path, beats):
    lines = [json.dumps({"t": START + t, "facility_messages": n}) for t, n in beats]
    (tmp_path / tais.COVERAGE_FILE).write_text("\n".join([*lines, "torn line"]) + "\n")


def test_coverage_skips_gaps_and_minutes_with_no_messages(tmp_path):
    _beats(tmp_path, [(0, 0), (60, 12), (120, 24), (180, 24), (240, 36), (3000, 48), (3060, 60)])
    assert swim.coverage(tmp_path, (0.0, 1.0)) == [
        (START, START + 120),
        (START + 180, START + 240),
        (START + 3000, START + 3060),
    ]


def test_coverage_falls_back_to_the_recorded_span_without_a_coverage_file(tmp_path):
    assert swim.coverage(tmp_path, (5.0, 9.0)) == [(5.0, 9.0)]


def test_match_counts_records_at_the_path_while_airborne_against_the_control_hour():
    ours = flight(120, 130)
    far = LAT + math.degrees(2000.0 / 6_371_000.0)
    rows = [
        *(row((121 + index) * MINUTE) for index in range(5)),  # at the path, airborne
        row(125 * MINUTE, lat=far),  # airborne but 2 km from the path
        row(125 * MINUTE, coop=True),  # has a transponder
        row(126 * MINUTE, status="coasting"),  # the radar had lost it
        row(127 * MINUTE, status="drop"),  # the end of the track
        row(70 * MINUTE),  # at the path in the control hour
        row(135 * MINUTE),  # just after landing: neither period
        row(300 * MINUTE),  # long after
    ]
    covered = [(START, START + 400 * MINUTE)]
    result = swim.match(rows, [ours], [(ours.takeoff, ours.landing)], covered)
    assert result["records_with_no_transponder"] == 9
    assert result["flights_usable"] == 1
    only = result["flights"][0]
    assert only["minutes_during"] == 10.0
    assert only["minutes_control"] == pytest.approx(120.0 - config.CLUSTER_WINDOW_MIN)
    assert only["records_during"] == 5
    assert only["records_control"] == 1
    assert result["rate_per_minute_during"] == 0.5
    assert result["rate_per_minute_control"] == pytest.approx(1 / 107.0, abs=1e-4)
    assert result["flights_with_more_during"] == 1
    assert result["flights_with_fewer_during"] == 0


def test_pooled_figures_count_what_two_overlapping_flights_share_once():
    first = flight(120, 130, name="first")
    second = flight(125, 135, name="second")
    rows = [row((121 + 2 * index) * MINUTE) for index in range(7)]  # 121 to 133 minutes
    covered = [(START, START + 400 * MINUTE)]
    result = swim.match(rows, [first, second], [], covered)
    assert [item["records_during"] for item in result["flights"]] == [5, 5]
    assert result["pooled"]["records_during"] == 7
    assert result["pooled"]["minutes_during"] == 15.0


def test_minutes_counts_overlapping_spans_once():
    assert swim._minutes([(0.0, 120.0), (60.0, 180.0), (300.0, 360.0)]) == 4.0  # pylint: disable=protected-access
    assert swim._minutes([]) == 0.0  # pylint: disable=protected-access


def test_match_uses_the_radius_from_the_settings():
    ours = flight(120, 130)
    inside = LAT + math.degrees((config.BACKTEST_MATCH_M - 20.0) / 6_371_000.0)
    outside = LAT + math.degrees((config.BACKTEST_MATCH_M + 20.0) / 6_371_000.0)
    rows = [row(125 * MINUTE, lat=inside), row(126 * MINUTE, lat=outside)]
    result = swim.match(rows, [ours], [], [(START, START + 400 * MINUTE)])
    assert result["flights"][0]["records_during"] == 1


def test_match_sets_aside_flights_with_no_covered_time_or_no_path():
    covered = [(START + 100 * MINUTE, START + 200 * MINUTE)]
    unseen = flight(300, 310, name="unseen")
    pathless = flight(120, 130, paths=(), name="pathless")
    result = swim.match([row(125 * MINUTE)], [unseen, pathless], [], covered)
    assert result["flights_logged_in_recording"] == 2
    assert result["flights_usable"] == 1
    assert result["flights"][1]["records_during"] == 0
    assert result["rate_per_minute_during"] == 0.0


def test_match_of_nothing_reports_zeros():
    result = swim.match([], [], [], [])
    assert result["flights_usable"] == 0
    assert result["rate_per_minute_during"] == 0.0
    assert result["hours_covered"] == 0.0


def test_only_an_active_update_or_one_with_no_status_is_a_detection():
    assert swim.detected(row(0))
    assert swim.detected(row(0, status="active"))
    assert not swim.detected(row(0, status="coasting"))
    assert not swim.detected(row(0, status="drop"))


def test_speed_comes_from_the_velocity_components():
    assert swim.speed_kt(row(0, vx=3, vy=4)) == pytest.approx(5.0)
    assert swim.speed_kt(row(0)) is None
    assert swim.speed_kt(row(0, vx="fast", vy=1)) is None


def test_segments_split_a_track_number_that_is_reused_after_a_gap():
    rows = [
        row(0, vx=3, vy=4),
        row(5, vx=3, vy=4),
        row(10, vx=6, vy=8),
        row(500, vx=30, vy=40),
        row(505, vx=30, vy=40),
        row(7, trackNum=9),
    ]
    runs = swim.segments(sorted(rows, key=lambda item: item["t"]))
    assert [(run["track"], run["positions"], run["seconds"]) for run in runs] == [
        ("7", 3, 10),
        ("7", 2, 5),
        ("9", 1, 0),
    ]
    assert runs[0]["median_speed_kt"] == 5.0
    assert runs[0]["start_utc"] == "2026-12-04T03:00:00Z"
    assert runs[2]["median_speed_kt"] is None


def test_summary_counts_by_kind_and_describes_the_records_with_no_transponder():
    rows = [
        row(0, coop=True, vx=200, vy=0, reportedAltitude=3000),
        row(5, vx=3, vy=4, reportedAltitude=0),
        row(10, vx=30, vy=40, reportedAltitude=500, status="active"),
        row(15, vx=30, vy=40, status="coasting"),
        row(20, vx=30, vy=40, status="drop"),
        row(3700, tracked=False),
    ]
    result = swim.summarise(rows)
    assert result["rows"] == 6
    assert result["first_utc"] == "2026-12-04T03:00:00Z"
    assert result["by_label"] == {
        "tracked_transponder": 1,
        "tracked_no_transponder": 4,
        "untracked_no_transponder": 1,
    }
    quiet = result["no_transponder"]
    assert quiet["rows"] == 5
    assert quiet["by_status"] == {"": 2, "active": 1, "coasting": 1, "drop": 1}
    assert quiet["detections"] == 3
    assert quiet["by_hour_utc"] == {"2026-12-04T03": 2, "2026-12-04T04": 1}
    assert quiet["median_speed_kt"] == 27.5
    assert quiet["share_under_40_kt"] == 0.5
    assert quiet["share_with_altitude"] == pytest.approx(0.333)
    assert [run["positions"] for run in quiet["longest_tracked_runs"]] == [2]


def test_summary_of_nothing_has_no_rates():
    result = swim.summarise([])
    assert result["rows"] == 0
    assert result["first_utc"] is None
    assert result["no_transponder"]["median_speed_kt"] is None
    assert result["no_transponder"]["share_with_altitude"] is None


class Layer:
    """A stand-in for the city's flight layer, two flights to a page."""

    def __init__(self, flights):
        """Hold the flights by ``ObjectId`` and remember every query."""
        self.flights = flights
        self.calls = []

    def __call__(self, url, params):
        """Answer an index page or one flight's path."""
        self.calls.append(params)
        assert url == f"{config.ARCGIS_LAYER_URL}/query"
        if "objectIds" in params:
            found = self.flights[params["objectIds"]]
            if found.get("path") is None:
                return {"features": []}
            return {"features": [{"geometry": {"paths": [found["path"]]}}]}
        offset = params["resultOffset"]
        page = list(self.flights.items())[offset : offset + 2]
        return {
            "features": [
                {
                    "attributes": {
                        "ObjectId": key,
                        "flight_id": value["id"],
                        "takeoff": value["takeoff"],
                        "landing": value["landing"],
                    }
                }
                for key, value in page
            ],
            "exceededTransferLimit": offset + 2 < len(self.flights),
        }


def _ms(minutes):
    return int((START + minutes * MINUTE) * 1000)


def _layer():
    lon_lat = [[lon, lat] for lat, lon in PATH]
    return Layer(
        {
            1: {"id": "before", "takeoff": _ms(-600), "landing": _ms(-590), "path": lon_lat},
            2: {"id": "ours", "takeoff": _ms(120), "landing": _ms(130), "path": lon_lat},
            3: {"id": "unfinished", "takeoff": _ms(140), "landing": None, "path": lon_lat},
            4: {"id": "pathless", "takeoff": _ms(200), "landing": _ms(210), "path": None},
            5: {"id": "after", "takeoff": _ms(900), "landing": _ms(910), "path": lon_lat},
        }
    )


def test_fetch_index_pages_through_the_layer_and_drops_flights_with_no_landing():
    layer = _layer()
    index = swim.fetch_index(layer)
    assert [item["flight_id"] for item in index] == ["before", "ours", "pathless", "after"]
    assert [call["resultOffset"] for call in layer.calls] == [0, 2, 4]


def test_fetch_paths_returns_latitude_first_and_nothing_for_a_missing_flight():
    layer = _layer()
    assert swim.fetch_paths(2, layer) == [PATH]
    assert swim.fetch_paths(4, layer) == []


def _recording(tmp_path, minutes=400):
    out = tmp_path / "tais"
    out.mkdir()
    sink = tais.Sink(out)
    for seconds in (121 * MINUTE, 122 * MINUTE, 70 * MINUTE):
        sink._write(row(seconds, vx=3, vy=4))  # pylint: disable=protected-access
    sink._write(row(123 * MINUTE, coop=True))  # pylint: disable=protected-access
    sink.close()
    beats = [(index * MINUTE, index * 12) for index in range(minutes + 1)]
    lines = [json.dumps({"t": START + t, "facility_messages": n}) for t, n in beats]
    (out / tais.COVERAGE_FILE).write_text("\n".join(lines) + "\n")
    return out


def test_match_command_compares_the_recording_with_the_flights_logged_in_it(tmp_path, capsys):
    out = _recording(tmp_path)
    arguments = swim.build_parser().parse_args(["--out", str(out), "match"])
    assert swim.run_match(arguments, _layer()) == 0
    result = json.loads((out / swim.MATCH_FILE).read_text())
    assert result["recorded_utc"] == ["2026-12-04T03:00:00Z", "2026-12-04T09:40:00Z"]
    assert result["hours_covered"] == pytest.approx(400 / 60, abs=0.01)
    assert [item["flight_id"] for item in result["flights"]] == ["ours", "pathless"]
    assert result["flights"][0]["records_during"] == 2
    assert result["flights"][0]["records_control"] == 1
    assert result["flights_with_more_during"] == 1
    printed = capsys.readouterr().out
    assert "2 logged flights in it, 2 usable" in printed
    assert "flights with more while airborne: 1; with fewer: 0" in printed


def test_match_command_says_when_no_flight_of_the_period_is_posted_yet(tmp_path, capsys):
    out = _recording(tmp_path, minutes=60)
    arguments = swim.build_parser().parse_args(["--out", str(out), "match"])
    assert swim.run_match(arguments, _layer()) == 0
    assert "run this again when they are" in capsys.readouterr().out


@pytest.mark.parametrize(
    "error",
    [urllib.error.URLError("no route to host"), swim.LayerError("flight layer error: busy")],
)
def test_main_reports_a_flight_layer_that_fails_without_a_traceback(
    tmp_path, monkeypatch, capsys, error
):
    out = _recording(tmp_path)

    def urlopen(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(swim.urllib.request, "urlopen", urlopen)
    assert swim.main(["--out", str(out), "match"]) == 2
    assert str(error) in capsys.readouterr().err


def test_main_reports_openssl_failing_without_a_traceback(tmp_path, monkeypatch, capsys):
    bundle = tmp_path / "bundle.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\nAA==\n-----END CERTIFICATE-----\n")

    def broken(_pem):
        raise subprocess.CalledProcessError(1, ["openssl"])

    monkeypatch.setattr(tais, "subject_hash", broken)
    arguments = ["--trust", str(tmp_path / "trust"), "trust", "--bundle", str(bundle)]
    assert swim.main(arguments) == 2
    assert "openssl" in capsys.readouterr().err


def test_match_command_stops_when_nothing_is_recorded(tmp_path, capsys):
    arguments = swim.build_parser().parse_args(["--out", str(tmp_path), "match"])
    assert swim.run_match(arguments, _layer()) == 1
    assert "nothing recorded yet" in capsys.readouterr().out


def test_summary_command_prints_and_saves_the_counts(tmp_path, capsys):
    out = _recording(tmp_path)
    assert swim.main(["--out", str(out), "summary"]) == 0
    saved = json.loads((out / swim.SUMMARY_FILE).read_text())
    assert saved["rows"] == 4
    printed = capsys.readouterr().out
    assert "tracked_no_transponder: 3" in printed
    assert "no transponder: 3 detections in 3 track updates" in printed
    assert "untracked_no_transponder: 0" in printed


def test_trust_command_splits_the_bundle_it_is_given(tmp_path, monkeypatch, capsys):
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
        "-----BEGIN CERTIFICATE-----\nBBBB\n-----END CERTIFICATE-----\n"
    )
    monkeypatch.setattr(tais, "subject_hash", lambda pem: pem.splitlines()[1].lower() * 2)
    target = tmp_path / "trust"
    assert swim.main(["--trust", str(target), "trust", "--bundle", str(bundle)]) == 0
    assert sorted(path.name for path in target.iterdir()) == ["aaaaaaaa.0", "bbbbbbbb.0"]
    assert "wrote 2 certificates" in capsys.readouterr().out


def test_record_command_reports_missing_connection_details_instead_of_crashing(tmp_path, capsys):
    env = tmp_path / "scds.env"
    code = swim.main(["--out", str(tmp_path / "tais"), "record", "--env", str(env)])
    assert code == 2
    assert "scds.env" in capsys.readouterr().err
    env.write_text("SCDS_HOST=tcps://example.test:55443\n")
    code = swim.main(["--out", str(tmp_path / "tais"), "record", "--env", str(env)])
    assert code == 2
    assert "not filled in: SCDS_VPN" in capsys.readouterr().err


def test_record_command_keeps_a_log_beside_the_recording(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    env = tmp_path / "scds.env"
    env.write_text(
        "SCDS_HOST=tcps://example.test:55443\nSCDS_VPN=STDDS\nSCDS_USERNAME=someone\n"
        "SCDS_PASSWORD=not-a-real-password\nSCDS_QUEUE=someone.STDDS.1234.OUT\n"
    )
    trust = tmp_path / "trust"
    trust.mkdir()
    (trust / "root.0").write_text("certificate")
    end = type("End", (), {"is_terminated": lambda self: False})()
    end.terminate = end.disconnect = lambda: None
    monkeypatch.setattr(tais, "connect", lambda _settings, _deliver: (end, end))
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_STATUS_S", 0.05)
    out = tmp_path / "tais"
    before = list(logging.getLogger().handlers)
    code = swim.main(
        ["--out", str(out), "--trust", str(trust), "record", "--env", str(env), "--hours", "1e-5"]
    )
    assert code == 0
    kept = (out / swim.LOG_FILE).read_text()
    assert "connected; writing to" in kept
    assert "not-a-real-password" not in kept
    assert logging.getLogger().handlers == before


def _record_command(tmp_path):
    env = tmp_path / "scds.env"
    env.write_text(
        "SCDS_HOST=tcps://example.test:55443\nSCDS_VPN=STDDS\nSCDS_USERNAME=someone\n"
        "SCDS_PASSWORD=not-a-real-password\nSCDS_QUEUE=someone.STDDS.1234.OUT\n"
    )
    trust = tmp_path / "trust"
    trust.mkdir()
    (trust / "root.0").write_text("certificate")
    return ["--out", str(tmp_path / "tais"), "--trust", str(trust), "record", "--env", str(env)]


class AuthenticationError(Exception):
    """Named like the error Solace's client raises for a refused sign-in."""


@pytest.mark.parametrize(
    "case",
    [
        (RuntimeError("Session connect timeout"), 3, "could not connect in 2 attempts"),
        (AuthenticationError("401"), 2, "the broker refused the sign-in"),
    ],
)
def test_record_command_tells_a_broker_that_never_answers_from_a_refused_sign_in(
    tmp_path, monkeypatch, capsys, case
):
    error, code, said = case

    def connect(_settings, _deliver):
        raise error

    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_CONNECT_ATTEMPTS", 2)
    monkeypatch.setattr(config, "SWIM_CONNECT_WAIT_S", 0.0)
    assert swim.main(_record_command(tmp_path)) == code
    printed = capsys.readouterr().err
    assert said in printed
    assert "not-a-real-password" not in printed


def test_summary_command_says_what_to_do_when_nothing_is_recorded(tmp_path, capsys):
    out = tmp_path / "tais"
    assert swim.main(["--out", str(out), "summary"]) == 1
    printed = capsys.readouterr()
    assert "nothing recorded yet" in printed.out
    assert "run the record step first" in printed.out
    assert printed.err == ""
    assert not out.exists()


def test_summary_command_points_to_the_progress_file_when_no_record_was_kept(tmp_path, capsys):
    sink = tais.Sink(tmp_path)
    sink.write_status()
    sink.close()
    assert swim.main(["--out", str(tmp_path), "summary"]) == 1
    printed = capsys.readouterr().out
    assert "no records over the city yet" in printed
    assert tais.STATUS_FILE in printed
    assert not (tmp_path / swim.SUMMARY_FILE).exists()
