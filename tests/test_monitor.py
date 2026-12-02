"""Tests for the live monitor and its backtest."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import numpy as np
import pandas as pd
import pytest

from droneradar import backtest, config, geometry, monitor

LAT, LON = 29.95, -90.07
SQUARE = np.array([[-90.10, 29.90], [-90.00, 29.90], [-90.00, 30.00], [-90.10, 30.00]])


def _sweep(minute, points=()):
    lat = np.array([p[0] for p in points], dtype=float)
    lon = np.array([p[1] for p in points], dtype=float)
    return monitor.SweepHits(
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
    mask = monitor.CityMask([SQUARE])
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
    rings = monitor.parse_boundary(geojson)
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
    tracker = monitor.Tracker()
    for minute in (0, 4, 8):
        assert not tracker.add(_sweep(minute, [(LAT, LON)]))
    assert not tracker.armed(8 * 60.0)


def test_tracker_raises_cluster_on_third_hit_at_a_quiet_spot():
    tracker = monitor.Tracker()
    _quiet_history(tracker)
    assert not tracker.add(_sweep(30, [(LAT, LON)]))
    assert not tracker.add(_sweep(34, [(LAT + 0.001, LON)]))
    clusters = tracker.add(_sweep(38, [(LAT, LON + 0.001)]))
    assert len(clusters) == 1
    cluster = clusters[0]
    assert cluster.sweeps_hit == 3
    assert cluster.sweeps_seen == 3
    assert cluster.lat == pytest.approx(LAT + 0.001 / 3, abs=1e-6)
    assert cluster.peak_dbz == 8.0
    assert cluster.mean_speed == 4.0


def test_tracker_ignores_hits_too_far_apart():
    tracker = monitor.Tracker()
    _quiet_history(tracker)
    tracker.add(_sweep(30, [(LAT, LON)]))
    tracker.add(_sweep(34, [(LAT + 0.02, LON)]))
    assert not tracker.add(_sweep(38, [(LAT + 0.04, LON)]))


def test_tracker_ignores_chronic_locations():
    tracker = monitor.Tracker()
    for minute in range(0, 30, 5):
        tracker.add(_sweep(minute, [(LAT, LON)]))
    for minute in (30, 34):
        tracker.add(_sweep(minute, [(LAT, LON)]))
    assert not tracker.add(_sweep(38, [(LAT, LON)]))


def test_tracker_forgets_hits_older_than_the_window():
    tracker = monitor.Tracker()
    _quiet_history(tracker, stop=60)
    tracker.add(_sweep(60, [(LAT, LON)]))
    tracker.add(_sweep(64, [(LAT, LON)]))
    _quiet_history(tracker, start=70, stop=120)
    assert not tracker.add(_sweep(120, [(LAT, LON)]))


def test_tracker_reports_one_cluster_per_radius():
    tracker = monitor.Tracker()
    _quiet_history(tracker)
    pair = [(LAT, LON), (LAT + 0.001, LON)]
    tracker.add(_sweep(30, pair))
    tracker.add(_sweep(34, pair))
    assert len(tracker.add(_sweep(38, pair))) == 1
    far = [(LAT, LON), (LAT + 0.05, LON)]
    other = monitor.Tracker()
    _quiet_history(other)
    other.add(_sweep(30, far))
    other.add(_sweep(34, far))
    assert len(other.add(_sweep(38, far))) == 2


def test_new_alerts_respects_refractory_period():
    tracker = monitor.Tracker()
    first = monitor.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0)
    again = monitor.Cluster(600.0, LAT + 0.002, LON, 3, 4, 8.0, 4.0)
    elsewhere = monitor.Cluster(600.0, LAT + 0.05, LON, 3, 4, 8.0, 4.0)
    later = monitor.Cluster(3600.0, LAT, LON, 3, 4, 8.0, 4.0)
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
    return monitor.FlightLog(frame)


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
    cluster = monitor.Cluster(1_796_000_000.0, LAT + 0.001, LON, 3, 5, 9.5, 4.2)
    calibration = {"TMSY": {"likelihood_ratio": 1.2, "likelihood_ratio_ci95": [0.7, 2.0]}}
    text = monitor.format_alert(cluster, "TMSY", _log(), calibration)
    assert text.startswith("=== SUSPECTED DRONE FLIGHT 2026-11-")
    assert "29.95100, -90.07000" in text
    assert "NEAR a known NOPD launch site" in text
    assert "3 logged launches" in text
    assert "hits on 3 of 5" in text
    assert "not distinguishable from chance" in text
    assert "very low" in text


def test_format_alert_far_from_sites_without_calibration():
    cluster = monitor.Cluster(1_796_000_000.0, LAT + 0.1, LON, 4, 4, 12.0, 6.0)
    text = monitor.format_alert(cluster, "KHDC", _log(), {})
    assert "not near a known NOPD launch site" in text
    assert "no backtest calibration found" in text


def test_likelihood_ratio():
    assert backtest.likelihood_ratio(10, 100, 10, 100) == pytest.approx(1.0)
    assert backtest.likelihood_ratio(30, 100, 10, 100) == pytest.approx(30.5 / 10.5)
    assert np.isfinite(backtest.likelihood_ratio(0, 10, 0, 50))


def _replay(hit_minutes):
    sweeps = [_sweep(m, [(LAT, LON)] if m in hit_minutes else ()) for m in range(0, 150, 4)]
    others = pd.DataFrame({"start": [140 * 60.0], "end": [150 * 60.0]})
    path = (np.array([LAT, LAT + 0.001]), np.array([LON, LON]))
    return backtest.replay_flight(sweeps, path, (60 * 60.0, 80 * 60.0), others)


def test_replay_flight_counts_cluster_during_flight():
    out = _replay({60, 64, 68})
    assert out["sweeps_during"] == 6
    assert out["active_during"] == 1
    assert out["active_control"] == 0
    assert out["alerts"] == 1
    assert out["sweeps_control"] > 0


def test_replay_flight_counts_cluster_in_control_and_skips_other_flights():
    out = _replay({100, 104, 108})
    assert out["active_during"] == 0
    assert out["active_control"] == 1
    quiet = _replay(set())
    # Sweeps from the other logged flight's takeoff onward are excluded either way.
    assert quiet["sweeps_control"] == out["sweeps_control"]
    assert quiet["alerts"] == 0


def test_summarise_pools_flights():
    table = pd.DataFrame(
        {
            "sweeps_during": [10.0, 10.0, 0.0],
            "active_during": [2.0, 0.0, 0.0],
            "sweeps_control": [20.0, 20.0, 20.0],
            "active_control": [2.0, 2.0, 5.0],
            "alerts": [3.0, 1.0, 2.0],
            "armed_minutes": [60.0, 60.0, 60.0],
        }
    )
    record = backtest.summarise(table)
    assert record["flights"] == 2
    assert record["rate_during"] == pytest.approx(0.1)
    assert record["rate_control"] == pytest.approx(0.1)
    assert record["likelihood_ratio"] == pytest.approx((2.5 / 21) / (4.5 / 41))
    assert record["citywide_alerts_per_hour"] == pytest.approx(2.0)
    low, high = record["likelihood_ratio_ci95"]
    assert low <= record["likelihood_ratio"] <= high or low == high


def test_percent():
    assert monitor.percent(0.00001) == "<0.01%"
    assert monitor.percent(0.0005) == "0.05%"
    assert monitor.percent(0.42) == "42%"


def test_confidence_and_near_known_site():
    log_model = _log()
    here = monitor.Cluster(0.0, LAT, LON, 3, 4, 8.0, 4.0)
    away = monitor.Cluster(0.0, LAT + 0.2, LON, 3, 4, 8.0, 4.0)
    calibration = {"KHDC": {"likelihood_ratio": 2.0, "likelihood_ratio_ci95": [1.5, 3.0]}}
    prior = log_model.base_rate(LAT, LON)
    assert monitor.confidence(here, "TMSY", log_model, calibration) == pytest.approx(prior)
    assert monitor.confidence(here, "KHDC", log_model, calibration) == pytest.approx(
        monitor.posterior(prior, 2.0)
    )
    assert monitor.near_known_site(here, log_model)
    assert not monitor.near_known_site(away, log_model)
