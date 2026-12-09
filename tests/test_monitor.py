"""Tests for the live monitor and the cluster tracker."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from droneradar import config, flights, geometry, model, monitor, tracking

LAT, LON = 29.95, -90.07
SQUARE = np.array([[-90.10, 29.90], [-90.00, 29.90], [-90.00, 30.00], [-90.10, 30.00]])


def _sweep(minute, points=()):
    lat = np.array([p[0] for p in points], dtype=float)
    lon = np.array([p[1] for p in points], dtype=float)
    return tracking.SweepHits(
        time=minute * 60.0,
        elevation=0.3,
        lat=lat,
        lon=lon,
        dbz=np.full(lat.size, 8.0),
        velocity=np.full(lat.size, -4.0),
    )


def _quiet_history(tracker, start=0, stop=30, step=5):
    for minute in range(start, stop, step):
        assert not tracker.add(_sweep(minute))


def test_city_mask_contains():
    mask = tracking.CityMask([SQUARE])
    inside = mask.contains(np.array([29.95, 29.95, 30.05]), np.array([-90.05, -89.95, -90.05]))
    assert inside.tolist() == [True, False, False]
    grid = mask.contains(np.full((2, 3), 29.95), np.full((2, 3), -90.05))
    assert grid.shape == (2, 3)
    assert grid.all()


def test_parse_boundary_handles_polygons_and_multipolygons():
    ring = SQUARE.tolist()
    geojson = {
        "features": [
            {"geometry": {"type": "Polygon", "coordinates": [ring, ring[:3]]}},
            {"geometry": {"type": "MultiPolygon", "coordinates": [[ring], [ring]]}},
            {"geometry": None},
        ]
    }
    rings = tracking.parse_boundary(geojson)
    assert len(rings) == 3
    assert all(r.shape == (4, 2) for r in rings)


def test_gate_positions_round_trip():
    site = config.TMSY
    lat, lon = geometry.gate_positions(
        site.latitude, site.longitude, [80.0, 90.0], [20e3, 30e3, 40e3]
    )
    assert lat.shape == lon.shape == (2, 3)
    azimuth, ground = geometry.azimuth_range(site.latitude, site.longitude, lat[1], lon[1])
    assert azimuth == pytest.approx([90.0, 90.0, 90.0], abs=1e-6)
    assert ground == pytest.approx([20e3, 30e3, 40e3], rel=1e-9)


def test_local_distance_close_to_geodesic():
    lats = np.array([LAT + 0.01, LAT, LAT - 0.02])
    lons = np.array([LON, LON + 0.02, LON + 0.03])
    fast = geometry.local_distance_m(LAT, LON, lats, lons)
    _, exact = geometry.azimuth_range(LAT, LON, lats, lons)
    assert fast == pytest.approx(exact, rel=0.01)


def test_tracker_is_not_armed_without_quiet_history():
    tracker = tracking.Tracker()
    for minute in (0, 4, 8):
        assert not tracker.add(_sweep(minute, [(LAT, LON)]))
    assert not tracker.armed(8 * 60.0)


def test_tracker_raises_cluster_on_third_hit_at_a_quiet_spot():
    tracker = tracking.Tracker()
    _quiet_history(tracker)
    # Hits at 31, 35 and 39 minutes: the last quiet sweep, at 25, is outside the window.
    assert not tracker.add(_sweep(31, [(LAT, LON)]))
    assert not tracker.add(_sweep(35, [(LAT + 0.001, LON)]))
    clusters = tracker.add(_sweep(39, [(LAT, LON + 0.001)]))
    assert len(clusters) == 1
    cluster = clusters[0]
    assert cluster.sweeps_hit == 3
    assert cluster.sweeps_seen == 3
    assert cluster.lat == pytest.approx(LAT + 0.001 / 3, abs=1e-6)
    assert cluster.peak_dbz == 8.0
    assert cluster.mean_speed == 4.0


def test_hover_tracker_labels_its_clusters_and_has_no_velocity():
    tracker = tracking.Tracker("hover")
    _quiet_history(tracker)
    for minute in (31, 35):
        sweep = _sweep(minute, [(LAT, LON)])
        assert not tracker.add(
            tracking.SweepHits(sweep.time, 0.3, sweep.lat, sweep.lon, sweep.dbz, np.full(1, np.nan))
        )
    sweep = _sweep(39, [(LAT, LON)])
    clusters = tracker.add(
        tracking.SweepHits(sweep.time, 0.3, sweep.lat, sweep.lon, sweep.dbz, np.full(1, np.nan))
    )
    assert len(clusters) == 1
    assert clusters[0].channel == "hover"
    assert np.isnan(clusters[0].mean_speed) and np.isnan(clusters[0].radial_velocity)
    assert clusters[0].peak_dbz == 8.0
    assert monitor.describe_velocity(clusters[0]).startswith("no Doppler velocity")


def test_tracker_window_holds_three_six_minute_sweeps_when_one_runs_late():
    # TMSY's low sweeps come 359.9 s apart, with an occasional gap of up to 390 s.
    tracker = tracking.Tracker()
    _quiet_history(tracker)
    assert not tracker.add(_sweep(30, [(LAT, LON)]))
    assert not tracker.add(_sweep(30 + 359.9 / 60.0, [(LAT, LON)]))
    clusters = tracker.add(_sweep(30 + (359.9 + 390.0) / 60.0, [(LAT, LON)]))
    assert len(clusters) == 1
    assert clusters[0].sweeps_hit == 3


def test_tracker_too_fast_seed_does_not_suppress_a_slow_neighbour():
    def north(metres):
        return LAT + metres / 110_850.0

    tracker = tracking.Tracker()
    _quiet_history(tracker)
    # The slow spot: two earlier hits 300 m south of it, more than 500 m from the fast seed.
    tracker.add(_sweep(30, [(north(-300), LON)]))
    tracker.add(_sweep(34, [(north(-300), LON)]))
    # The fast seed's support races south through the 30 seconds before the last sweep.
    tracker.add(_sweep(37.5, [(north(900), LON)]))
    tracker.add(_sweep(37.75, [(north(550), LON)]))
    last = tracking.SweepHits(
        time=38 * 60.0,
        elevation=0.3,
        lat=np.array([north(450), LAT]),
        lon=np.array([LON, LON]),
        dbz=np.array([20.0, 8.0]),  # the fast seed is the stronger, so it is tried first
        velocity=np.array([-4.0, -4.0]),
    )
    clusters = tracker.add(last)
    assert len(clusters) == 1
    assert clusters[0].track_speed <= config.MAX_DRONE_SPEED
    assert clusters[0].lat < north(300)


def test_tracker_ignores_hits_too_far_apart():
    tracker = tracking.Tracker()
    _quiet_history(tracker)
    tracker.add(_sweep(30, [(LAT, LON)]))
    tracker.add(_sweep(34, [(LAT + 0.02, LON)]))
    assert not tracker.add(_sweep(38, [(LAT + 0.04, LON)]))


def test_tracker_ignores_chronic_locations():
    tracker = tracking.Tracker()
    for minute in range(0, 30, 5):
        tracker.add(_sweep(minute, [(LAT, LON)]))
    for minute in (30, 34):
        tracker.add(_sweep(minute, [(LAT, LON)]))
    assert not tracker.add(_sweep(38, [(LAT, LON)]))


def test_tracker_forgets_hits_older_than_the_window():
    tracker = tracking.Tracker()
    _quiet_history(tracker, stop=60)
    tracker.add(_sweep(60, [(LAT, LON)]))
    tracker.add(_sweep(64, [(LAT, LON)]))
    _quiet_history(tracker, start=70, stop=120)
    assert not tracker.add(_sweep(120, [(LAT, LON)]))


def test_tracker_reports_one_cluster_per_radius():
    tracker = tracking.Tracker()
    _quiet_history(tracker)
    pair = [(LAT, LON), (LAT + 0.001, LON)]
    tracker.add(_sweep(30, pair))
    tracker.add(_sweep(34, pair))
    assert len(tracker.add(_sweep(38, pair))) == 1
    far = [(LAT, LON), (LAT + 0.05, LON)]
    other = tracking.Tracker()
    _quiet_history(other)
    other.add(_sweep(30, far))
    other.add(_sweep(34, far))
    assert len(other.add(_sweep(38, far))) == 2


def test_new_alerts_respects_refractory_period():
    tracker = tracking.Tracker()
    first = tracking.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0)
    again = tracking.Cluster(600.0, LAT + 0.002, LON, 3, 4, 8.0, 4.0)
    elsewhere = tracking.Cluster(600.0, LAT + 0.05, LON, 3, 4, 8.0, 4.0)
    later = tracking.Cluster(3600.0, LAT, LON, 3, 4, 8.0, 4.0)
    assert tracker.new_alerts([first]) == [first]
    assert tracker.new_alerts([again, elsewhere]) == [elsewhere]
    assert tracker.new_alerts([later]) == [later]


def _log():
    frame = pd.DataFrame(
        {
            "latitude": [LAT, LAT, LAT + 0.0001, LAT + 0.05, np.nan],
            "longitude": [LON, LON, LON, LON, np.nan],
            "total_flight_time": [1200.0, 1200.0, 1200.0, 600.0, 600.0],
            "takeoff_utc": pd.to_datetime(
                ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04", "2026-01-11"], utc=True
            ),
        }
    )
    return flights.FlightLog(frame)


def test_flight_log_finds_repeat_launch_sites():
    log_model = _log()
    assert len(log_model.sites) == 1
    site = log_model.sites[0]
    assert site.launches == 3
    assert site.lat == pytest.approx(LAT, abs=1e-4)
    nearest = log_model.nearest_site(LAT + 0.005, LON)
    assert nearest is not None
    assert nearest[0] == site
    assert nearest[1] == pytest.approx(554, abs=10)


def test_flight_log_base_rate():
    log_model = _log()
    span = 10 * 86400.0
    assert log_model.base_rate(LAT, LON) == pytest.approx(3600.0 / span)
    assert log_model.base_rate(LAT + 0.05, LON) == pytest.approx(600.0 / span)
    assert log_model.base_rate(30.5, -91.0) == config.PRIOR_FLOOR


def test_posterior():
    assert monitor.posterior(0.01, 1.0) == pytest.approx(0.01)
    assert monitor.posterior(0.5, 3.0) == pytest.approx(0.75)
    assert monitor.posterior(0.01, 10.0) == pytest.approx(0.0917, abs=1e-4)
    assert monitor.posterior(0.2, 0.5) < 0.2


def test_confidence_label():
    labels = [monitor.confidence_label(p) for p in (0.01, 0.1, 0.4, 0.9)]
    assert labels == ["very low", "low", "moderate", "high"]


def test_format_alert_near_known_site_with_calibration():
    cluster = tracking.Cluster(1_796_000_000.0, LAT + 0.001, LON, 3, 5, 9.5, 4.2)
    calibration = {"TMSY": {"likelihood_ratio": 1.2, "likelihood_ratio_ci95": [0.7, 2.0]}}
    text = monitor.format_alert(cluster, "TMSY", _log(), calibration)
    assert text.startswith("=== SUSPECTED DRONE FLIGHT 2026-11-")
    assert "29.95100, -90.07000" in text
    assert "NEAR a known NOPD launch site" in text
    assert "3 logged launches" in text
    assert "hits on 3 of 5" in text
    assert "likelihood ratio 1 (the held-out estimate, 1.20, 95% CI 0.70 to 2.00" in text
    assert "not distinguishable from chance" in text
    assert "very low" in text


def test_format_alert_states_a_ratio_whose_interval_excludes_one():
    cluster = tracking.Cluster(1_796_000_000.0, LAT + 0.001, LON, 3, 5, 9.5, 4.2)
    calibration = {"TMSY": {"likelihood_ratio": 2.0, "likelihood_ratio_ci95": [1.5, 3.0]}}
    text = monitor.format_alert(cluster, "TMSY", _log(), calibration)
    assert "x held-out likelihood ratio 2.00, 95% CI 1.50 to 3.00" in text
    assert "chance" not in text


def test_empty_held_out_interval_is_no_evidence():
    for interval in ([None, None], [0.0, 0.0]):  # current and older model files
        record = {"likelihood_ratio": 3.0, "likelihood_ratio_ci95": interval}
        assert monitor.held_out_interval(record) is None
        assert monitor.applied_ratio(record) == 1.0
        cluster = tracking.Cluster(1_796_000_000.0, LAT + 0.001, LON, 3, 5, 9.5, 4.2)
        text = monitor.format_alert(cluster, "TMSY", _log(), {"TMSY": record})
        assert "the held-out test had no usable flights" in text
        assert "CI" not in text


def test_applied_ratio_is_one_unless_the_interval_excludes_one():
    assert monitor.applied_ratio(None) == 1.0
    khdc = {"likelihood_ratio": 2.7641884517586766, "likelihood_ratio_ci95": [0.35, 8.93]}
    assert monitor.applied_ratio(khdc) == 1.0
    edge = {"likelihood_ratio": 0.59, "likelihood_ratio_ci95": [0.32, 1.0]}
    assert monitor.applied_ratio(edge) == 1.0
    assert monitor.applied_ratio({"likelihood_ratio": 2, "likelihood_ratio_ci95": [1.5, 3]}) == 2.0
    low = {"likelihood_ratio": 0.5, "likelihood_ratio_ci95": [0.3, 0.8]}
    assert monitor.applied_ratio(low) == 0.5


def test_format_alert_far_from_sites_without_calibration():
    cluster = tracking.Cluster(1_796_000_000.0, LAT + 0.1, LON, 4, 4, 12.0, 6.0)
    text = monitor.format_alert(cluster, "KHDC", _log(), {})
    assert "not near a known NOPD launch site" in text
    assert "no model calibration found" in text


def test_likelihood_ratio():
    assert model.likelihood_ratio(10, 100, 10, 100) == pytest.approx(1.0)
    assert model.likelihood_ratio(0, 86, 0, 132) == pytest.approx(1.0)
    assert model.likelihood_ratio(30, 100, 10, 100) == pytest.approx(31 / 11)
    assert 0.0 < model.likelihood_ratio(0, 10, 5, 50) < 1.0
    assert model.likelihood_ratio(0, 0, 3, 50) == 1.0
    # Two hits against two is shrunk well below the raw ratio of about 4.2.
    assert 1.0 < model.likelihood_ratio(2, 1253, 2, 5248) < 3.0
    # One control hit and none airborne is mild evidence, not a ratio near zero.
    assert 0.3 < model.likelihood_ratio(0, 2024, 1, 4954) < 1.0


def test_percent():
    assert monitor.percent(0.00001) == "<0.01%"
    assert monitor.percent(0.0005) == "0.05%"
    assert monitor.percent(0.42) == "42%"


def test_confidence_and_near_known_site():
    log_model = _log()
    here = tracking.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0)
    away = tracking.Cluster(0.0, LAT + 0.2, LON, 3, 4, 8.0, 4.0)
    calibration = {"KHDC": {"likelihood_ratio": 2.0, "likelihood_ratio_ci95": [1.5, 3.0]}}
    prior = log_model.base_rate(LAT, LON)
    assert monitor.confidence(here, "TMSY", log_model, calibration) == pytest.approx(prior)
    assert monitor.confidence(here, "KHDC", log_model, calibration) == pytest.approx(
        monitor.posterior(prior, 2.0)
    )
    spans_one = {"KHDC": {"likelihood_ratio": 2.76, "likelihood_ratio_ci95": [0.35, 8.93]}}
    assert monitor.confidence(here, "KHDC", log_model, spans_one) == pytest.approx(prior)
    assert monitor.near_known_site(here, log_model)
    assert not monitor.near_known_site(away, log_model)


def test_estimate_track_recovers_speed_and_heading():
    times = np.array([0.0, 240.0, 480.0])
    east = 2.0 * times / (111_320.0 * np.cos(np.radians(LAT)))
    speed, heading = tracking.estimate_track(times, np.full(3, LAT), LON + east)
    assert speed == pytest.approx(2.0, rel=0.01)
    assert heading == pytest.approx(90.0, abs=0.5)
    south = -3.0 * times / 110_850.0
    speed, heading = tracking.estimate_track(times, LAT + south, np.full(3, LON))
    assert speed == pytest.approx(3.0, rel=0.01)
    assert heading == pytest.approx(180.0, abs=0.5)


def test_estimate_track_needs_distinct_times():
    speed, heading = tracking.estimate_track(
        np.array([5.0, 5.0]), np.array([LAT, LAT]), np.array([LON, LON])
    )
    assert np.isnan(speed)
    assert np.isnan(heading)


def test_cluster_carries_velocity_track_and_tilts():
    tracker = tracking.Tracker()
    _quiet_history(tracker)
    step = 0.002  # about 222 m north every 4 minutes: 0.92 m/s
    tracker.add(_sweep(30, [(LAT, LON)]))
    tracker.add(_sweep(34, [(LAT + step, LON)]))
    cluster = tracker.add(_sweep(38, [(LAT + 2 * step, LON)]))[0]
    assert cluster.radial_velocity == pytest.approx(-4.0)
    assert cluster.track_speed == pytest.approx(0.92, abs=0.02)
    assert cluster.track_heading == pytest.approx(0.0, abs=0.5)
    assert cluster.tilts == (0.3,)


def test_beam_band_spans_lowest_bottom_to_highest_top():
    one = tracking.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0, tilts=(0.3,))
    two = tracking.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0, tilts=(0.3, 1.0))
    low, high = monitor.beam_band(one, "TMSY")
    assert 60 < low < 140
    assert 300 < high < 420
    low_two, high_two = monitor.beam_band(two, "TMSY")
    assert low_two == pytest.approx(low)
    assert high_two > high + 300
    khdc_low, _ = monitor.beam_band(one, "KHDC")
    assert khdc_low > low


def test_describe_velocity_and_direction():
    moving = tracking.Cluster(
        0.0, LAT, LON, 3, 4, 8.0, 4.0, radial_velocity=-3.5, track_speed=2.0, track_heading=135.0
    )
    still = tracking.Cluster(
        0.0, LAT, LON, 3, 4, 8.0, 4.0, radial_velocity=2.0, track_speed=0.1, track_heading=20.0
    )
    unknown = tracking.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0)
    assert "3.5 m/s toward the radar" in monitor.describe_velocity(moving)
    assert "apparent ground speed 2.0 m/s" in monitor.describe_velocity(moving)
    assert "away from the radar" in monitor.describe_velocity(still)
    assert monitor.describe_direction(moving) == "heading 135 degrees (SE), from how the hits moved"
    assert "no movement resolved" in monitor.describe_direction(still)
    assert monitor.describe_direction(unknown) == "not estimated"
    assert "ground speed not estimated" in monitor.describe_velocity(unknown)


def test_alert_text_and_record_include_height_velocity_direction():
    cluster = tracking.Cluster(
        1_796_000_000.0,
        LAT,
        LON,
        3,
        5,
        9.5,
        4.2,
        radial_velocity=-4.2,
        track_speed=1.5,
        track_heading=270.0,
        tilts=(0.3, 1.0),
    )
    calibration = {"TMSY": {"likelihood_ratio": 1.0, "likelihood_ratio_ci95": [0.5, 2.0]}}
    text = monitor.format_alert(cluster, "TMSY", _log(), calibration)
    assert "Height:      between about" in text
    assert "and 334 m above sea level" in text
    assert "capped 400 ft above the city's tallest building, 334 m / 1097 ft" in text
    assert "Velocity:    radial 4.2 m/s toward the radar" in text
    assert "Direction:   heading 270 degrees (W)" in text
    record = monitor.alert_record(cluster, "TMSY", _log(), calibration)
    assert record["radar"] == "TMSY"
    assert record["heading_deg"] == 270.0
    assert record["ground_speed_m_s"] == 1.5
    assert record["radial_velocity_m_s"] == -4.2
    assert record["height_low_m"] < record["height_high_m"]
    assert record["near_known_site"]
    assert 0.0 < record["confidence"] < 1.0


def test_hover_alert_is_labelled_and_takes_the_base_rate_alone():
    moving = tracking.Cluster(1_796_000_000.0, LAT, LON, 3, 5, 9.5, 4.2, radial_velocity=-4.2)
    hovering = tracking.Cluster(
        1_796_000_000.0,
        LAT,
        LON,
        3,
        5,
        9.5,
        float("nan"),
        radial_velocity=float("nan"),
        channel="hover",
    )
    calibration = {"TMSY": {"likelihood_ratio": 3.0, "likelihood_ratio_ci95": [2.0, 4.5]}}
    assert monitor.confidence(moving, "TMSY", _log(), calibration) > monitor.confidence(
        hovering, "TMSY", _log(), calibration
    )
    assert monitor.confidence(hovering, "TMSY", _log(), calibration) == pytest.approx(
        _log().base_rate(LAT, LON)
    )
    text = monitor.format_alert(hovering, "TMSY", _log(), calibration)
    assert text.startswith("=== SUSPECTED HOVERING DRONE ")
    assert "Channel:     hover" in text
    assert "Velocity:    no Doppler velocity" in text
    assert "likelihood ratio 1 (the hover channel has no held-out calibration)" in text
    record = monitor.alert_record(hovering, "TMSY", _log(), calibration)
    assert record["channel"] == "hover"
    assert monitor.alert_record(moving, "TMSY", _log(), calibration)["channel"] == "moving"
    assert "Channel:     moving" in monitor.format_alert(moving, "TMSY", _log(), calibration)


def test_describe_height_flags_a_beam_above_the_ceiling():
    low_beam = tracking.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0, tilts=(0.3,))
    high_beam = tracking.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0, tilts=(1.0,))
    assert monitor.describe_height(low_beam, "TMSY").startswith("between about")
    assert monitor.describe_height(high_beam, "TMSY").startswith("outside the flight envelope")
    record = monitor.alert_record(low_beam, "TMSY", _log(), {})
    assert record["status"] == "alert"
    assert record["within_ceiling"]
    assert record["height_high_m"] == round(config.MAX_ALTITUDE_MSL_M)
    assert record["beam_top_m"] > record["height_high_m"]
    above = monitor.alert_record(high_beam, "TMSY", _log(), {})
    assert not above["within_ceiling"]
    assert above["height_low_m"] > config.MAX_ALTITUDE_MSL_M
    assert above["height_high_m"] == above["beam_top_m"] > above["height_low_m"]
    assert "ground taken as sea level" in monitor.describe_height(high_beam, "TMSY")


def test_tracker_drops_clusters_moving_faster_than_a_drone():
    tracker = tracking.Tracker()
    _quiet_history(tracker)
    # 0.004 deg of latitude (443 m) in 6 s is far beyond 20 m/s, yet inside the cluster radius.
    tracker.add(_sweep(30.0, [(LAT, LON)]))
    tracker.add(_sweep(30.1, [(LAT + 0.004, LON)]))
    assert not tracker.add(_sweep(30.2, [(LAT + 0.004, LON)]))
    slow = tracking.Tracker()
    _quiet_history(slow)
    slow.add(_sweep(30.0, [(LAT, LON)]))
    slow.add(_sweep(34.0, [(LAT + 0.004, LON)]))
    assert len(slow.add(_sweep(38.0, [(LAT + 0.004, LON)]))) == 1


def test_status_line_says_the_monitor_is_waiting_not_stuck():
    watcher = monitor.Monitor.__new__(monitor.Monitor)
    watcher.states = {"KHDC": SimpleNamespace(armed=True), "TMSY": SimpleNamespace(armed=True)}
    watcher.latest = {"KHDC": datetime(2026, 12, 2, 20, 11, 56, tzinfo=UTC)}
    watcher.counts = monitor.Counts(alerts=1)
    watcher.rain = monitor.RainHold()
    line = watcher.status(3, 120.0)
    assert line.startswith("3 new volumes; newest: KHDC 20:11:56Z, TMSY none;")
    assert "1 alert so far" in line
    assert "next check in 120 s" in line
    assert "suspended" not in line
    assert "cannot alert yet" not in line
    watcher.rain.add(watcher.latest["KHDC"].timestamp() - 60.0)
    assert "detection suspended for precipitation" in watcher.status(0, 120.0)
    assert watcher.status(1, 60.0).startswith("1 new volume;")
    watcher.states["TMSY"].armed = False
    assert "building history, cannot alert yet: TMSY;" in watcher.status(0, 120.0)


def test_status_before_any_volume_does_not_claim_a_rain_hold():
    watcher = monitor.Monitor.__new__(monitor.Monitor)
    watcher.states = {"KHDC": SimpleNamespace(armed=False)}
    watcher.latest = {}
    watcher.counts = monitor.Counts()
    watcher.rain = monitor.RainHold()
    line = watcher.status(0, 120.0)
    assert "suspended" not in line
    assert "newest: KHDC none; building history, cannot alert yet: KHDC;" in line


def test_tracker_forgets_a_period():
    tracker = tracking.Tracker()
    _quiet_history(tracker)
    tracker.add(_sweep(30, [(LAT, LON)]))
    tracker.add(_sweep(34, [(LAT, LON)]))
    tracker.new_alerts([tracking.Cluster(34 * 60.0, LAT, LON, 3, 4, 8.0, 4.0)])
    tracker.forget_between(28 * 60.0, 40 * 60.0)
    # The two hits are gone, so a third is no longer enough, and the spot can alert again.
    assert not tracker.add(_sweep(38, [(LAT, LON)]))
    again = tracking.Cluster(45 * 60.0, LAT, LON, 3, 4, 8.0, 4.0)
    assert tracker.new_alerts([again]) == [again]


def test_base_rate_is_capped_below_one():
    # Three day-long flights from one spot within a one-day span sum to three times the span.
    frame = pd.DataFrame(
        {
            "latitude": [LAT] * 3,
            "longitude": [LON] * 3,
            "total_flight_time": [86400.0] * 3,
            "takeoff_utc": pd.to_datetime(["2026-01-01", "2026-01-01", "2026-01-02"], utc=True),
        }
    )
    rate = flights.FlightLog(frame).base_rate(LAT, LON)
    assert rate == 1.0 - config.PRIOR_FLOOR
    assert 0.0 < monitor.posterior(rate, 2.0) < 1.0


class _Source:
    """Stands in for the boundary endpoint: answers with each text in turn."""

    def __init__(self, *texts):
        """Queue the response bodies."""
        self.texts = list(texts)
        self.calls = 0

    def get(self, _url, **_kwargs):
        """Return the next body as a successful response."""
        self.calls += 1
        return SimpleNamespace(text=self.texts.pop(0), raise_for_status=lambda: None)


_DISTRICTS = json.dumps(
    {"features": [{"geometry": {"type": "Polygon", "coordinates": [SQUARE.tolist()]}}]}
)


def test_load_boundary_does_not_keep_a_response_without_polygons(tmp_path):
    source = _Source('{"features": []}', '{"error": true}', "not json", _DISTRICTS)
    cache = tmp_path / "monitor" / "police_districts.geojson"
    for _ in range(3):
        with pytest.raises(RuntimeError, match="no polygons"):
            tracking.load_boundary(tmp_path, source)
        assert not cache.exists()
    assert len(tracking.load_boundary(tmp_path, source)) == 1
    assert len(tracking.load_boundary(tmp_path, source)) == 1  # read from the cache
    assert source.calls == 4


def test_load_boundary_fetches_again_over_a_cached_file_without_polygons(tmp_path):
    cache = tmp_path / "monitor" / "police_districts.geojson"
    cache.parent.mkdir()
    cache.write_text('{"features": []}', encoding="utf-8")
    source = _Source(_DISTRICTS)
    assert len(tracking.load_boundary(tmp_path, source)) == 1
    assert source.calls == 1
    assert cache.read_text(encoding="utf-8") == _DISTRICTS
