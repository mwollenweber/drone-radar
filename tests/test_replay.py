"""Tests for the monitor replay over cached radar."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import json
from datetime import UTC, date, datetime

import numpy as np
import pandas as pd
import pytest

from droneradar import config, model, replay, tracking

LAT, LON = 29.95, -90.07
SQUARE = np.array([[-90.10, 29.90], [-90.00, 29.90], [-90.00, 30.00], [-90.10, 30.00]])
WINDOW_S = config.CLUSTER_WINDOW_MIN * 60.0


def _cluster(moment, lat=LAT, lon=LON):
    return tracking.Cluster(
        time=moment, lat=lat, lon=lon, sweeps_hit=3, sweeps_seen=4, peak_dbz=8.0, mean_speed=4.0
    )


def _dataset():
    table = pd.DataFrame(
        {
            "flight_id": ["a", "b"],
            "takeoff": [3600.0, 20000.0],
            "landing": [4800.0, 20600.0],
            "date": [date(2026, 1, 1), date(2026, 1, 2)],
            "train": [True, False],
        }
    )
    paths = {
        "a": (np.array([LAT, LAT]), np.array([LON, LON + 0.001])),
        "b": (np.array([LAT + 0.05]), np.array([LON])),
    }
    others = (np.array(["a", "b"]), table["takeoff"].to_numpy(), table["landing"].to_numpy())
    return model.Dataset(table, paths, others, [SQUARE], np.empty(0))


def _timeline():
    here, far = _cluster(0.0), _cluster(0.0, lat=LAT + 0.05)
    return [
        (3000.0, True, [here], [here]),  # control hour of flight a, at its path
        (3700.0, False, [here], []),  # not armed: does not count
        (4000.0, True, [here], [here]),  # airborne, alert at the path
        (4300.0, True, [here], []),  # airborne, cluster still active, no new alert
        (4500.0, True, [far], [far]),  # airborne, but 5 km from the path
        (4800.0 + WINDOW_S - 60.0, True, [here], [here]),  # just after landing
        (20300.0, True, [], []),  # flight b airborne, nothing seen
    ]


def test_at_path_counts_clusters_within_the_match_distance():
    lat, lon = np.array([LAT, LAT]), np.array([LON, LON + 0.001])
    step = config.BACKTEST_MATCH_M / 110_850.0
    inside, outside = _cluster(0.0, lat=LAT + 0.9 * step), _cluster(0.0, lat=LAT + 1.1 * step)
    assert replay.at_path([inside, outside, inside], lat, lon) == 2
    assert replay.at_path([], lat, lon) == 0


def test_match_flights_sorts_sweeps_into_during_after_and_control():
    table = replay.match_flights(_timeline(), _dataset()).set_index("flight_id")
    first = table.loc["a"]
    assert first["train"]
    assert first["sweeps_during"] == 3
    assert first["clusters_during"] == 2
    assert first["alerts_during"] == 1
    assert first["alerts_after"] == 1
    assert first["sweeps_control"] == 1
    assert first["clusters_control"] == 1
    assert first["alerts_control"] == 1
    second = table.loc["b"]
    assert second["sweeps_during"] == 1
    assert second[["clusters_during", "alerts_during", "alerts_after"]].sum() == 0


def test_match_flights_with_an_empty_timeline_keeps_every_flight():
    table = replay.match_flights([], _dataset())
    assert list(table["flight_id"]) == ["a", "b"]
    assert table.drop(columns=["flight_id", "train"]).to_numpy().sum() == 0


def test_summaries_count_flights_not_sweeps():
    table = replay.match_flights(_timeline(), _dataset())
    summary = replay.split_summary(table)
    everyone = summary["all_flights"]
    assert everyone["flights"] == 2
    assert everyone["flights_scored_airborne"] == 2
    assert everyone["flights_alerted_airborne"] == 1
    assert everyone["flights_alerted_airborne_or_just_after"] == 1
    assert everyone["flights_with_cluster_airborne"] == 1
    assert everyone["flights_alerted_control"] == 1
    assert everyone["sweeps_during"] == 4
    assert everyone["sweeps_with_cluster_during"] == 2
    assert summary["training_flights"]["flights_alerted_airborne"] == 1
    assert summary["held_out_flights"]["flights"] == 1
    assert summary["held_out_flights"]["flights_alerted_airborne"] == 0


def test_a_flight_alerted_only_after_landing_is_counted_separately():
    timeline = [entry for entry in _timeline() if entry[0] != 4000.0]
    everyone = replay.summarise(replay.match_flights(timeline, _dataset()))
    assert everyone["flights_alerted_airborne"] == 0
    assert everyone["flights_alerted_airborne_or_just_after"] == 1


def test_alert_totals_counts_alerts_and_armed_hours():
    here = _cluster(0.0)
    timeline = [
        (0.0, True, [], []),
        (600.0, True, [here], [here, here]),
        (700.0, False, [here], [here]),  # not armed
        (1200.0, True, [], []),
        (9000.0, True, [here], [here]),  # after a gap too long to count as armed time
    ]
    alerts, hours = model.alert_totals(timeline)
    assert alerts == 3
    assert hours == pytest.approx(1200.0 / 3600.0)
    assert model.alert_totals(timeline, set()) == (0, 0.0)
    assert np.isnan(model.alert_rate(timeline, set()))


def _scan(path, precip):
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(path, precip=precip, time=np.array([]), tilt=np.array([]))


def test_cached_volumes_lists_scans_and_finds_the_wet_ones(tmp_path):
    wet, dry = config.PRECIP_AREA_FRACTION * 2.0, config.PRECIP_AREA_FRACTION / 2.0
    _scan(tmp_path / "TMSY" / "TMSY20260102_030405_V08.npz", dry)
    _scan(tmp_path / "TMSY" / "TMSY20260102_031005_V08.npz", wet)
    names, wet_starts = replay.cached_volumes(tmp_path, "TMSY")
    assert names == ["TMSY20260102_030405_V08", "TMSY20260102_031005_V08"]
    assert len(wet_starts) == 1
    assert wet_starts[0] == datetime(2026, 1, 2, 3, 10, 5, tzinfo=UTC).timestamp()
    assert replay.cached_volumes(tmp_path, "KHDC") == ([], [])


def test_cached_volumes_leaves_out_a_scan_it_cannot_read(tmp_path, caplog):
    _scan(tmp_path / "TMSY" / "TMSY20260102_030405_V08.npz", 0.0)
    (tmp_path / "TMSY" / "TMSY20260102_031005_V08.npz").write_bytes(b"cut short")
    np.savez_compressed(tmp_path / "TMSY" / "TMSY20260102_031605_V08.npz", time=np.array([]))
    names, wet_starts = replay.cached_volumes(tmp_path, "TMSY")
    assert names == ["TMSY20260102_030405_V08"]
    assert not wet_starts
    assert caplog.text.count("leaving it out of the replay") == 2


def test_model_split_uses_the_training_days_the_model_recorded():
    data = _dataset()
    # The model was fitted on the second day, whatever the flight list now implies.
    split = replay.model_split(data, {"train_dates": ["2026-01-02"]}, "TMSY")
    assert split.flights["train"].tolist() == [False, True]
    assert data.flights["train"].tolist() == [True, False]
    # A day the model never saw is held out.
    assert not replay.model_split(data, {"train_dates": []}, "TMSY").flights["train"].any()
    with pytest.raises(RuntimeError, match="does not record its training days"):
        replay.model_split(data, {"threshold": 0.7}, "TMSY")


def _model_file(results_dir, **extra):
    record = {
        "threshold": 0.7,
        "train_dates": ["2026-01-01"],
        **extra,
        "model": {
            "features": ["z"],
            "mean": [0.0],
            "scale": [1.0],
            "weights": [1.0],
            "bias": 0.0,
        },
    }
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / model.MODEL_FILE).write_text(
        json.dumps({"generated_utc": "2026-12-02T19:06:37Z", "radars": {"TMSY": record}})
    )


def test_run_writes_the_counts_for_each_radar_with_a_model(tmp_path, monkeypatch):
    data_dir, results_dir = tmp_path / "data", tmp_path / "results"
    _model_file(results_dir)
    _scan(data_dir / "scan" / "TMSY" / "TMSY20260102_030405_V08.npz", 0.0)
    _scan(data_dir / "scan" / "KHDC" / "KHDC20260102_031005_V06.npz", 1.0)
    seen = {}

    def fake_replay(site_id, _scan_dir, volumes, data, _model, *, thresholds):
        seen.update(site=site_id, volumes=volumes, wet=data.wet_starts.size)
        return {thresholds[0]: _timeline()}

    hover = _timeline()[:3]  # the control-hour alert and the one airborne alert

    monkeypatch.setattr(replay, "load_dataset", lambda _: (_dataset(), None))
    monkeypatch.setattr(replay, "replay_city", fake_replay)
    monkeypatch.setattr(replay, "replay_hover", lambda *_: hover)
    replay.run(data_dir, results_dir)
    # KHDC has no model, so it is not replayed, but its rain still holds TMSY.
    assert seen == {"site": "TMSY", "volumes": ["TMSY20260102_030405_V08"], "wet": 1}
    output = json.loads((results_dir / replay.REPLAY_FILE).read_text())
    assert list(output["radars"]) == ["TMSY"]
    assert output["alerts"] == output["radars"]["TMSY"]["alerts"] == 4
    assert output["model_generated_utc"] == "2026-12-02T19:06:37Z"
    assert output["either_radar"]["all_flights"]["flights_alerted_airborne"] == 1
    assert output["hover_alerts"] == output["radars"]["TMSY"]["hover"]["alerts"] == 2
    assert output["radars"]["TMSY"]["hover"]["all_flights"]["flights_alerted_airborne"] == 1
    assert output["radars"]["TMSY"]["hover"]["all_flights"]["flights_alerted_control"] == 1
    assert output["hover_either_radar"]["all_flights"]["flights_alerted_control"] == 1
    flights = pd.read_csv(results_dir / replay.REPLAY_FLIGHTS_FILE)
    assert list(flights["flight_id"]) == ["a", "b"]
    assert set(flights["site"]) == {"TMSY"}
    assert flights["hover_alerts_during"].tolist() == [1, 0]
    assert flights["alerts_after"].tolist() == [1, 0]
    assert flights["hover_alerts_after"].tolist() == [0, 0]


def test_run_needs_a_model_file_and_cached_scans(tmp_path):
    with pytest.raises(RuntimeError, match="drone-radar model"):
        replay.run(tmp_path / "data", tmp_path / "results")
    _model_file(tmp_path / "results")
    with pytest.raises(RuntimeError, match="no cached scans"):
        replay.run(tmp_path / "data", tmp_path / "results")


def test_run_takes_the_split_from_the_model_file(tmp_path, monkeypatch):
    data_dir, results_dir = tmp_path / "data", tmp_path / "results"
    _model_file(results_dir, train_dates=["2026-01-02"])
    _scan(data_dir / "scan" / "TMSY" / "TMSY20260102_030405_V08.npz", 0.0)
    monkeypatch.setattr(replay, "load_dataset", lambda _: (_dataset(), None))
    monkeypatch.setattr(replay, "replay_city", lambda *_, thresholds: {thresholds[0]: _timeline()})
    monkeypatch.setattr(replay, "replay_hover", lambda *_: [])
    replay.run(data_dir, results_dir)
    output = json.loads((results_dir / replay.REPLAY_FILE).read_text())
    # Flight a, the one with the alert, is on a day this model did not train on.
    assert output["radars"]["TMSY"]["held_out_flights"]["flights_alerted_airborne"] == 1
    assert output["either_radar"]["training_flights"]["flights_alerted_airborne"] == 0
    flights = pd.read_csv(results_dir / replay.REPLAY_FLIGHTS_FILE)
    assert flights["train"].tolist() == [False, True]
