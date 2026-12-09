"""Tests for the trained detector."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from droneradar import config, envelope, flights, grids, model, tracking

SQUARE = np.array([[-90.10, 29.90], [-90.00, 29.90], [-90.00, 30.00], [-90.10, 30.00]])


def _grid(minute, refl=None, velocity=None, tilt=0.3, shape=(4, 5)):
    empty = np.full(shape, np.nan, dtype=np.float32)
    return grids.SweepGrid(
        time=minute * 60.0,
        tilt=tilt,
        refl=empty.copy() if refl is None else refl.astype(np.float32),
        velocity=empty.copy() if velocity is None else velocity.astype(np.float32),
        width=np.zeros(shape, dtype=np.float32),
    )


def test_build_sector_covers_the_boundary():
    mask = tracking.CityMask([SQUARE])
    sector = grids.build_sector(config.TMSY, mask, 0.3)
    assert sector.lat.shape == sector.lon.shape == sector.in_city.shape
    assert sector.in_city.any()
    assert not sector.in_city.all()
    assert sector.lat[sector.in_city].min() >= 29.90
    assert sector.lon[sector.in_city].max() <= -90.00
    spacing = np.diff(sector.azimuth)
    assert spacing == pytest.approx(np.full(spacing.size, 1.0))
    again = grids.build_sector(config.TMSY, mask, 0.3)
    assert np.array_equal(sector.azimuth, again.azimuth)
    assert sector.gate_lo == again.gate_lo


def test_khdc_sector_bins_sit_on_the_quarter_degree():
    sector = grids.build_sector(config.KHDC, tracking.CityMask([SQUARE]), 0.3)
    assert (sector.azimuth % 0.5) == pytest.approx(np.full(sector.azimuth.size, 0.25))


def test_path_mask_marks_gates_under_the_path():
    mask = tracking.CityMask([SQUARE])
    sector = grids.build_sector(config.TMSY, mask, 0.3)
    path = (np.array([29.95, 29.95]), np.array([-90.06, -90.05]))
    marked = grids.path_mask(sector, config.TMSY, 0.3, path)
    assert marked.any()
    lat, lon = sector.lat[marked], sector.lon[marked]
    assert abs(lat.mean() - 29.95) < 0.01
    assert abs(lon.mean() - (-90.055)) < 0.01
    far = (np.array([31.0, 31.0]), np.array([-91.0, -91.01]))
    assert not grids.path_mask(sector, config.TMSY, 0.3, far).any()


def test_gate_features_measure_change_from_baseline():
    refl = np.full((4, 5), np.nan)
    velocity = np.full((4, 5), np.nan)
    refl[1, 2], velocity[1, 2] = 12.0, 5.0
    refl[2, 2], velocity[2, 2] = 12.0, 0.2
    base_refl = np.full((4, 5), np.nan)
    base_refl[2, 2] = 11.0
    base_valid = np.zeros((4, 5))
    base_valid[2, 2] = 1.0
    features, usable = grids.gate_features(_grid(0, refl, velocity), base_refl, base_valid)
    assert features.shape == (4, 5, len(grids.FEATURE_NAMES))
    assert usable.sum() == 1
    assert usable[1, 2]
    named = dict(zip(grids.FEATURE_NAMES, features[1, 2], strict=True))
    assert named["z"] == 12.0
    assert named["dz"] == 12.0 - config.EMPTY_GATE_DBZ
    assert named["speed"] == 5.0
    assert named["new_valid"] == 1.0
    assert named["neighbours"] == 1.0
    stationary = dict(zip(grids.FEATURE_NAMES, features[2, 2], strict=True))
    assert stationary["dz"] == pytest.approx(1.0)
    assert stationary["new_valid"] == 0.0


def test_hover_gates_take_new_point_echoes_without_velocity():
    refl = np.full((5, 7), np.nan, dtype=np.float32)
    velocity = np.full((5, 7), np.nan, dtype=np.float32)
    base = np.full((5, 7), np.nan)
    refl[1, 1] = 8.0  # new, no velocity: a hover candidate
    refl[1, 4] = 8.0  # new, but it moves: the model's gate, not this channel's
    velocity[1, 4] = 5.0
    refl[3, 1] = 8.0  # as strong as it has always been: clutter
    base[3, 1] = 8.0 - config.HOVER_RISE_DB + 1.0
    refl[0, 6] = config.HIT_DBZ_MAX + 1.0  # too strong for a drone
    refl[2:5, 4:7] = 8.0  # new and still, but extended: its middle is not a point
    grid = grids.SweepGrid(0.0, 0.3, refl, velocity, np.ones_like(refl))
    found = grids.hover_gates(grid, base)
    assert found[1, 1]
    assert not found[1, 4] and not found[3, 1] and not found[0, 6] and not found[3, 5]
    moving = grids.gate_features(grid, base, np.zeros_like(base))[1]
    assert not (found & moving).any()
    assert moving[1, 4]


def test_hover_gates_rise_is_measured_against_the_empty_gate_level():
    refl = np.full((3, 3), np.nan, dtype=np.float32)
    velocity = np.full((3, 3), np.nan, dtype=np.float32)
    base = np.full((3, 3), np.nan)
    refl[1, 1] = config.EMPTY_GATE_DBZ + config.HOVER_RISE_DB - 0.5
    grid = grids.SweepGrid(0.0, 0.3, refl, velocity, np.ones_like(refl))
    assert not grids.hover_gates(grid, base).any()
    refl[1, 1] = config.EMPTY_GATE_DBZ + config.HOVER_RISE_DB
    assert grids.hover_gates(grid, base)[1, 1]


def test_feature_stream_needs_a_baseline():
    stream = grids.FeatureStream()
    for minute in range(0, 4 * 5, 5):
        assert stream.push(_grid(minute)) is None
    assert stream.push(_grid(20)) is not None


def test_feature_stream_keeps_tilts_separate_and_forgets_old_sweeps():
    stream = grids.FeatureStream()
    for minute in range(0, 20, 5):
        stream.push(_grid(minute, tilt=0.3))
    assert stream.push(_grid(20, tilt=1.0)) is None
    assert stream.push(_grid(21, tilt=0.3)) is not None
    assert stream.push(_grid(300, tilt=0.3)) is None


def test_feature_stream_baseline_is_the_median_of_the_past():
    stream = grids.FeatureStream()
    for minute, value in zip(range(0, 20, 5), (2.0, 4.0, 6.0, 100.0), strict=True):
        stream.push(_grid(minute, np.full((4, 5), value), np.full((4, 5), 3.0)))
    features, usable = stream.push(_grid(20, np.full((4, 5), 15.0), np.full((4, 5), 3.0)))
    assert usable.all()
    dz = features[..., grids.FEATURE_NAMES.index("dz")]
    assert dz == pytest.approx(np.full((4, 5), 10.0))
    assert features[..., grids.FEATURE_NAMES.index("new_valid")].max() == 0.0


def test_fit_logistic_separates_shifted_classes():
    rng = np.random.default_rng(0)
    negative = rng.normal(0.0, 1.0, (400, len(grids.FEATURE_NAMES)))
    positive = rng.normal(0.0, 1.0, (100, len(grids.FEATURE_NAMES)))
    positive[:, 1] += 3.0
    rows = np.vstack([negative, positive])
    labels = np.concatenate([np.zeros(400), np.ones(100)])
    fitted = model.fit_logistic(rows, labels)
    scores = fitted.score(rows)
    assert model.auc(scores[labels == 1], scores[labels == 0]) > 0.95
    assert np.argmax(np.abs(fitted.weights)) == 1
    restored = model.Logistic.from_dict(fitted.to_dict())
    assert restored.score(rows) == pytest.approx(scores)


def test_fit_logistic_on_noise_scores_near_half():
    rng = np.random.default_rng(1)
    rows = rng.normal(0.0, 1.0, (2000, len(grids.FEATURE_NAMES)))
    labels = (rng.uniform(size=2000) < 0.2).astype(float)
    scores = model.fit_logistic(rows, labels).score(rows)
    assert abs(scores.mean() - 0.5) < 0.05
    assert scores.std() < 0.05


def test_auc():
    assert model.auc(np.array([3.0, 4.0]), np.array([1.0, 2.0])) == 1.0
    assert model.auc(np.array([1.0, 2.0]), np.array([3.0, 4.0])) == 0.0
    assert model.auc(np.array([1.0, 1.0]), np.array([1.0, 1.0])) == 0.5
    assert np.isnan(model.auc(np.array([]), np.array([1.0])))


def test_split_train_dates_is_stable_and_proportional():
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(50)]
    train = model.split_train_dates(days + days[:10])
    assert len(train) == 30
    assert train == model.split_train_dates(list(reversed(days)))
    assert train < set(days)


def test_is_wet():
    wet = np.array([1000.0, 50_000.0])
    hold = config.PRECIP_HOLD_MIN * 60.0
    flags = model.is_wet(np.array([1000.0, 1000.0 + hold, 1001.0 + hold, 49_000.0, 0.0]), wet)
    assert flags.tolist() == [True, True, False, True, True]
    assert not model.is_wet(np.array([5.0]), np.empty(0)).any()


def test_rate_summary_pools_and_tests():
    table = pd.DataFrame(
        {
            "sweeps_during": [10.0, 10.0, 0.0],
            "hit_during": [2.0, 0.0, 0.0],
            "sweeps_control": [20.0, 20.0, 20.0],
            "hit_control": [2.0, 2.0, 5.0],
        }
    )
    record = model.rate_summary(table, "hit")
    assert record["flights"] == 2
    assert record["rate_during"] == pytest.approx(0.1)
    assert record["rate_control"] == pytest.approx(0.1)
    assert record["likelihood_ratio"] == pytest.approx(1.0)
    low, high = record["likelihood_ratio_ci95"]
    assert low <= high
    assert record["permutation"]["n_pairs"] == 2


def test_rate_summary_with_no_usable_flights():
    empty = pd.DataFrame(
        {"sweeps_during": [0.0], "hit_during": [0.0], "sweeps_control": [5.0], "hit_control": [1.0]}
    )
    record = model.rate_summary(empty, "hit")
    assert record["flights"] == 0
    assert record["likelihood_ratio"] == 1.0
    assert record["likelihood_ratio_ci95"] == [None, None]


def _dataset():
    table = pd.DataFrame(
        {
            "flight_id": ["a", "b"],
            "takeoff": [3600.0, 9000.0],
            "landing": [4800.0, 9600.0],
            "train": [True, False],
        }
    )
    others = (np.array(["a", "b"]), np.array([3600.0, 9000.0]), np.array([4800.0, 9600.0]))
    return model.Dataset(table, {}, others, [SQUARE], np.empty(0))


def test_dataset_period():
    data = _dataset()
    first = next(data.flights.itertuples())
    window = config.CLUSTER_WINDOW_MIN * 60.0
    assert data.period(first, 4000.0) == "during"
    assert data.period(first, 3000.0) == "control"
    assert data.period(first, 4800.0 + window - 1.0) == ""
    assert data.period(first, 4800.0 + window + 1.0) == "control"
    assert data.period(first, 9300.0) == ""  # another logged flight is airborne
    assert data.period(first, 0.0 - 1.0) == ""
    assert data.period(first, 4800.0 + 3601.0) == ""


def test_per_flight_counts():
    bags = pd.DataFrame(
        {
            "flight_id": ["a", "a", "a", "b"],
            "period": ["during", "during", "control", "control"],
            "hit": [True, False, True, False],
        }
    )
    counts = model.per_flight(bags, "hit").set_index("flight_id")
    assert counts.loc["a", "sweeps_during"] == 2
    assert counts.loc["a", "hit_during"] == 1
    assert counts.loc["a", "hit_control"] == 1
    assert counts.loc["b", "sweeps_during"] == 0
    assert counts.loc["b", "sweeps_control"] == 1


def test_evaluate_path_finds_a_planted_signal():
    rng = np.random.default_rng(2)
    bags, rows, offset = [], [], 0
    for flight in range(40):
        for sweep in range(12):
            during = sweep < 4
            block = rng.normal(0.0, 1.0, (6, len(grids.FEATURE_NAMES)))
            if during:
                block[0, 1] += 4.0
            rows.append(block)
            bags.append(
                {
                    "flight_id": f"f{flight}",
                    "train": flight < 24,
                    "period": "during" if during else "control",
                    "time": float(sweep),
                    "row_start": offset,
                    "row_end": offset + 6,
                    "strict_hit": False,
                }
            )
            offset += 6
    _, record, scored = model.evaluate_path(pd.DataFrame(bags), np.vstack(rows))
    assert record["test_auc"] > 0.9
    assert record["test_model_hit"]["likelihood_ratio"] > 3.0
    assert record["test_model_hit"]["rate_control"] < 0.15
    assert record["all_flights_strict_rule"]["likelihood_ratio"] == 1.0
    assert {"score", "model_hit"} <= set(scored.columns)


def test_inject_target_adds_power_and_sets_velocity_when_dominant():
    refl = np.full((4, 5), np.nan)
    velocity = np.full((4, 5), np.nan)
    refl[0, 0], velocity[0, 0] = 10.0, 0.0
    refl[1, 1], velocity[1, 1] = 30.0, 0.5
    grid = _grid(0, refl, velocity)
    empty = grids.inject_target(grid, (2, 2), 10.0, 5.0)
    assert empty.refl[2, 2] == pytest.approx(10.0)
    assert empty.velocity[2, 2] == 5.0
    equal = grids.inject_target(grid, (0, 0), 10.0, -5.0)
    assert equal.refl[0, 0] == pytest.approx(13.01, abs=0.01)
    assert equal.velocity[0, 0] == -5.0
    weaker = grids.inject_target(grid, (1, 1), 10.0, 5.0)
    assert weaker.refl[1, 1] == pytest.approx(30.04, abs=0.01)
    assert weaker.velocity[1, 1] == pytest.approx(0.5)
    assert np.isnan(grid.refl[2, 2])  # the original sweep is untouched


def test_feature_stream_forgets_a_period():
    stream = grids.FeatureStream()
    for minute in range(0, 30, 5):
        stream.push(_grid(minute))
    stream.forget_between(10 * 60.0, 20 * 60.0)
    assert stream.push(_grid(30)) is None  # only 0, 5 and 25 remain: below the minimum
    assert stream.push(_grid(35)) is not None


def test_pick_threshold_takes_the_lowest_within_budget():
    rates = {0.6: 5.0, 0.7: 0.9, 0.8: 0.1}
    assert model.pick_threshold(rates) == (0.7, True)
    assert model.pick_threshold({0.6: 5.0, 0.7: float("nan"), 0.8: 1.5}) == (0.8, False)
    assert model.pick_threshold({0.6: config.TARGET_ALERTS_PER_HOUR}) == (0.6, True)


def test_feature_stream_exposes_its_baseline():
    stream = grids.FeatureStream()
    assert stream.baseline is None
    for minute in range(0, 25, 5):
        stream.push(_grid(minute, np.full((4, 5), 3.0), np.full((4, 5), 2.0)))
    baseline = stream.baseline
    assert baseline is not None
    base, valid = baseline[0], baseline[1]
    assert base == pytest.approx(np.full((4, 5), 3.0))
    assert valid == pytest.approx(np.ones((4, 5)))


def test_gate_features_ignore_echoes_faster_than_a_drone():
    refl = np.full((4, 5), 10.0)
    velocity = np.full((4, 5), 5.0)
    velocity[0, 0] = config.MAX_DRONE_SPEED + 3.0
    velocity[0, 1] = -config.MAX_DRONE_SPEED
    _, usable = grids.gate_features(_grid(0, refl, velocity), refl, np.ones((4, 5)))
    assert not usable[0, 0]
    assert usable[0, 1]
    assert usable.sum() == 19


def test_sector_cache_applies_distance_and_height_bounds():
    centre = (np.array([29.95]), np.array([-90.05]))
    cache = grids.SectorCache(config.TMSY, [SQUARE], centre)
    shape = grids.build_sector(config.TMSY, tracking.CityMask([SQUARE]), 0.3).lat.shape
    found = cache.get(0.3, shape)
    assert found is not None
    sector, eligible = found[0], found[1]
    assert eligible.any()
    assert (eligible <= sector.in_city).all()
    distance = np.hypot(
        (sector.lat[eligible] - 29.95) * 110_850.0,
        (sector.lon[eligible] + 90.05) * 111_320.0 * np.cos(np.radians(29.95)),
    )
    assert distance.max() <= config.MAX_SITE_DISTANCE_M * 1.01
    high = cache.coverage(1.0)
    assert high["city_gates"] > 0
    assert high["eligible_gates"] == 0  # the 1.0 degree beam is entirely above the ceiling here
    assert cache.coverage(0.3)["eligible_gates"] == int(eligible.sum())
    assert cache.get(0.3, (1, 1)) is None


def test_sector_cache_without_launch_sites_has_no_eligible_gates():
    cache = grids.SectorCache(config.TMSY, [SQUARE], (np.empty(0), np.empty(0)))
    assert cache.coverage(0.3)["eligible_gates"] == 0


def test_khdc_low_beam_is_mostly_above_the_ceiling_over_downtown():
    centre = (np.array([29.95]), np.array([-90.07]))
    cache = grids.SectorCache(config.KHDC, [SQUARE], centre)
    assert cache.coverage(0.5)["eligible_gates"] == 0
    low = cache.coverage(0.3)
    assert low["eligible_gates"] < 0.5 * low["city_gates"]


def test_flight_measures_and_envelope_summary():
    frame = pd.DataFrame(
        {
            "latitude": [29.95] * 3,
            "longitude": [-90.07] * 3,
            "total_flight_time": [600.0] * 3,
            "takeoff_utc": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"], utc=True),
        }
    )
    log_model = flights.FlightLog(frame)
    east = 1000.0 / (111_320.0 * np.cos(np.radians(29.95)))
    path = [np.array([[-90.07, 29.95], [-90.07 + east, 29.95], [-90.07, 29.95]])]
    measures = envelope.flight_measures(path, 200.0, log_model)
    assert measures["max_from_launch_m"] == pytest.approx(1000.0, rel=0.01)
    assert not measures["launch_logged"]
    # The stored path can begin anywhere along the route: measure from the logged takeoff.
    logged = envelope.flight_measures(path, 200.0, log_model, (29.95, -90.07 - east))
    assert logged["max_from_launch_m"] == pytest.approx(2000.0, rel=0.01)
    assert logged["launch_logged"]
    unlogged = envelope.flight_measures(path, 200.0, log_model, (np.nan, np.nan))
    assert unlogged["max_from_launch_m"] == pytest.approx(1000.0, rel=0.01)
    assert measures["max_from_known_site_m"] == pytest.approx(1000.0, rel=0.01)
    assert measures["average_speed_m_s"] == pytest.approx(10.0, rel=0.01)
    assert measures["longest_step_m"] == pytest.approx(1000.0, rel=0.01)
    record = envelope.summarise(pd.DataFrame([measures, logged]))
    assert record["flights"] == 2
    assert record["flights_with_logged_launch"] == 1
    assert record["max_from_launch_m"]["p100"] == pytest.approx(2000.0, rel=0.01)
    assert record["share_of_flights_within_site_distance"] == 1.0
    assert record["bounds"]["max_altitude_m"] == pytest.approx((697 + 400) * 0.3048)
    assert record["bounds"]["max_altitude_ft"] == 1097.0
    assert record["bounds"]["max_speed_m_s"] == 20.0


class _SerialPool:
    """Stands in for the process pool: runs each job in this process."""

    def __init__(self, **_kwargs):
        """Accept the pool's options and ignore them."""

    def __enter__(self):
        """Return the pool itself."""
        return self

    def __exit__(self, *_exc):
        """Let any exception through."""
        return False

    def map(self, function, *iterables, chunksize=1):  # pylint: disable=unused-argument
        """Apply the function to the jobs in order."""
        return map(function, *iterables)


def test_scan_all_scans_only_the_selected_radars(tmp_path, monkeypatch):
    monkeypatch.setattr(grids, "ProcessPoolExecutor", _SerialPool)
    seen = []

    def scan(path, site_id, _boundary, dest):
        seen.append((site_id, Path(dest).relative_to(tmp_path).as_posix()))
        return {"site": site_id, "volume": Path(path).name, "precip": 0.0, "error": ""}

    monkeypatch.setattr(grids, "scan_to_cache", scan)
    rows = []
    for site in ("KHDC", "TMSY"):
        local = Path("radar") / site / "20261202" / f"{site}20261202_200000_V06"
        (tmp_path / local).parent.mkdir(parents=True)
        (tmp_path / local).touch()
        rows.append({"site": site, "local_path": str(local), "volume": local.name})
    plan = pd.DataFrame(rows)
    monkeypatch.setattr(config, "RADARS", {"KHDC": config.KHDC})
    scanned = grids.scan_all(tmp_path, plan, [SQUARE])
    assert seen == [("KHDC", "scan/KHDC/KHDC20261202_200000_V06.npz")]
    assert scanned["site"].tolist() == ["KHDC"]
    monkeypatch.setattr(config, "RADARS", {})
    nothing = grids.scan_all(tmp_path, plan, [SQUARE])
    assert nothing.empty
    assert list(nothing.columns) == ["site", "volume", "precip", "error"]


def test_trainable_needs_training_and_held_out_flights():
    def bags(train, period, gates=None):
        gates = gates or [6] * len(train)
        ends = np.cumsum(gates)
        frame = {"train": train, "period": period, "row_start": ends - gates, "row_end": ends}
        return pd.DataFrame(frame)

    assert not model.trainable(pd.DataFrame())
    assert not model.trainable(bags([True, True], ["control", "during"]))
    assert not model.trainable(bags([False], ["control"]))
    assert model.trainable(bags([True, True, False], ["control", "during", "during"]))
    # No control sweep on a training day leaves no false-alarm threshold to take.
    assert not model.trainable(bags([True, False], ["during", "control"]))
    # Training bags without a usable gate leave nothing to fit the model on.
    periods = ["control", "during", "during"]
    assert not model.trainable(bags([True, True, False], periods, [6, 0, 6]))
    assert not model.trainable(bags([True, True, False], periods, [0, 6, 6]))


@pytest.mark.filterwarnings("ignore:All-NaN slice")
def test_evaluate_path_survives_held_out_flights_with_one_period():
    rng = np.random.default_rng(3)
    periods = [("a", True, "during"), ("a", True, "control"), ("b", False, "during")]
    bags = pd.DataFrame(
        [
            {
                "flight_id": flight,
                "train": train,
                "period": period,
                "time": float(i),
                "row_start": 6 * i,
                "row_end": 6 * (i + 1),
                "strict_hit": False,
            }
            for i, (flight, train, period) in enumerate(periods)
        ]
    )
    rows = rng.normal(0.0, 1.0, (18, len(grids.FEATURE_NAMES)))
    assert model.trainable(bags)
    _, record, _ = model.evaluate_path(bags, rows)
    assert not record["test_mean_score"]
    assert record["test_flights"] == 1


def test_write_flight_table_keeps_the_rows_of_carried_radars(tmp_path):
    path = tmp_path / model.FLIGHTS_FILE

    def table(site, hits):
        return pd.DataFrame({"flight_id": ["a", "b"], "model_hit_during": hits, "site": site})

    model.write_flight_table(path, [table("KHDC", [1.0, 0.0]), table("TMSY", [0.0, 0.0])], [])
    model.write_flight_table(path, [table("TMSY", [2.0, 2.0])], ["KHDC"])
    stored = pd.read_csv(path)
    assert stored["site"].tolist() == ["KHDC", "KHDC", "TMSY", "TMSY"]
    assert stored["model_hit_during"].tolist() == [1, 0, 2, 2]
    # A radar trained again replaces its own rows, and one no longer carried is dropped.
    model.write_flight_table(path, [table("TMSY", [3.0, 3.0])], [])
    assert pd.read_csv(path)["site"].tolist() == ["TMSY", "TMSY"]


def test_replay_city_leaves_out_a_tilt_with_no_gate_in_the_envelope(monkeypatch):
    shape = (4, 5)
    features = np.zeros((*shape, len(grids.FEATURE_NAMES)))
    eligible = {0.3: np.ones(shape, bool), 1.0: np.zeros(shape, bool)}

    def sweeps(*_args):
        for minute in range(0, 60, 3):
            tilt = 0.3 if minute % 6 == 0 else 1.0
            yield _grid(minute, tilt=tilt, shape=shape), features, np.ones(shape, bool), None

    class Cache:  # pylint: disable=too-few-public-methods
        """Eligible gates on the low tilt only."""

        def __init__(self, *_args):
            pass

        def get(self, tilt, _shape):
            sector = SimpleNamespace(lat=np.zeros(shape), lon=np.zeros(shape))
            return sector, eligible[tilt]

    monkeypatch.setattr(model, "iter_sweeps", sweeps)
    monkeypatch.setattr(model, "SectorCache", Cache)
    data = SimpleNamespace(boundary=[], sites=None, wet_starts=None)
    fitted = model.Logistic(np.zeros(6), np.ones(6), np.zeros(6), 0.0)
    timeline = model.replay_city("TMSY", Path("."), [], data, fitted, thresholds=[0.9])[0.9]
    # Ten low sweeps and ten of the tilt that cannot hold a hit: only the low ones count.
    assert [moment for moment, _, _, _ in timeline] == [m * 60.0 for m in range(0, 60, 6)]
    # The first is armed once three low sweeps have aged past the cluster window.
    first_armed = next(moment for moment, armed, _, _ in timeline if armed)
    assert first_armed == 30 * 60.0


def test_write_model_file_keeps_radars_this_run_did_not_train(tmp_path):
    path = tmp_path / "results" / model.MODEL_FILE
    both = {
        "generated_utc": "2026-12-02T19:06:37Z",
        "radars": {"KHDC": {"threshold": 0.69}, "TMSY": {"threshold": 0.71}},
    }
    assert model.write_model_file(path, both) == []
    assert json.loads(path.read_text(encoding="utf-8")) == both
    for stamp, threshold in (("2026-12-03T10:00:00Z", 0.75), ("2026-12-04T10:00:00Z", 0.76)):
        one = {"generated_utc": stamp, "radars": {"TMSY": {"threshold": threshold}}}
        assert model.write_model_file(path, one) == ["KHDC"]
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["generated_utc"] == stamp
        assert stored["radars"]["TMSY"] == {"threshold": threshold}
        # The carried record keeps the time it was first generated, however often it is carried.
        assert stored["radars"]["KHDC"] == {
            "carried_from_utc": "2026-12-02T19:06:37Z",
            "threshold": 0.69,
        }


def _no_data(monkeypatch):
    table = pd.DataFrame({"flight_id": [], "train": pd.Series([], dtype=bool), "date": []})
    none = np.empty(0)
    data = model.Dataset(table, {}, (none, none, none), [SQUARE], none)
    empty = pd.DataFrame(columns=["site", "volume", "precip", "error"])
    monkeypatch.setattr(model, "load_dataset", lambda data_dir: (data, pd.DataFrame()))
    monkeypatch.setattr(model, "scan_all", lambda *args: empty)
    monkeypatch.setattr(
        model,
        "collect_bags",
        lambda *args: (pd.DataFrame(), np.empty((0, len(grids.FEATURE_NAMES)))),
    )


def test_sensitivity_skips_a_radar_without_enough_data(tmp_path, monkeypatch, caplog):
    _no_data(monkeypatch)
    with caplog.at_level(logging.WARNING):
        model.run_sensitivity(tmp_path, tmp_path / "results")
    stored = json.loads((tmp_path / "results" / "model_sensitivity.json").read_text("utf-8"))
    assert stored["radars"] == {}
    assert "KHDC: not enough data to train and test" in caplog.text


def test_model_run_leaves_the_model_file_alone_when_nothing_can_be_trained(
    tmp_path, monkeypatch, caplog
):
    _no_data(monkeypatch)
    results = tmp_path / "results"
    results.mkdir()
    earlier = {"generated_utc": "2026-12-02T19:06:37Z", "radars": {"KHDC": {"threshold": 0.69}}}
    (results / model.MODEL_FILE).write_text(json.dumps(earlier), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        model.run(tmp_path, results)
    assert json.loads((results / model.MODEL_FILE).read_text(encoding="utf-8")) == earlier
    assert "was left as it was" in caplog.text


def test_wet_starts_include_radars_left_out_of_the_run(tmp_path):
    scan_dir = tmp_path / "scan"
    for site, name, precip in (
        ("KHDC", "KHDC20261020_120000_V06", 0.9),  # wet, from a radar not in this run
        ("KHDC", "KHDC20261020_130000_V06", 0.0),
        ("TMSY", "TMSY20261020_140000_V08", 0.9),  # this run's own scans are not reread
    ):
        (scan_dir / site).mkdir(parents=True, exist_ok=True)
        np.savez(scan_dir / site / f"{name}.npz", precip=precip)
    (scan_dir / "KHDC" / "KHDC20261020_150000_V06.npz").write_bytes(b"broken")
    scanned = pd.DataFrame(
        {
            "site": ["TMSY", "TMSY"],
            "volume": ["TMSY20261020_110000_V08", "TMSY20261020_140000_V08"],
            "precip": [0.9, 0.0],
            "error": ["", ""],
        }
    )
    starts = grids.collect_wet_starts(scan_dir, scanned)
    expected = [
        pd.Timestamp("2026-10-20 11:00", tz="UTC").timestamp(),
        pd.Timestamp("2026-10-20 12:00", tz="UTC").timestamp(),
    ]
    assert starts.tolist() == expected


def test_score_thresholds_survive_a_sample_with_no_usable_gates(monkeypatch):
    moment = pd.Timestamp("2026-10-20 15:00", tz="UTC")
    grid = _grid(0)
    grid = grids.SweepGrid(moment.timestamp(), grid.tilt, grid.refl, grid.velocity, grid.width)
    shape = grid.refl.shape
    features = np.zeros((*shape, len(grids.FEATURE_NAMES)))

    def sweeps(*_args):
        yield grid, features, np.zeros(shape, bool), None

    class Cache:  # pylint: disable=too-few-public-methods
        """Every gate eligible."""

        def __init__(self, *_args):
            pass

        def get(self, *_args):
            return None, np.ones(shape, bool)

    monkeypatch.setattr(model, "iter_sweeps", sweeps)
    monkeypatch.setattr(model, "SectorCache", Cache)
    local = moment.tz_convert(model.LOCAL_TZ).date()
    flights_ = pd.DataFrame({"train": [True], "date": [local]})
    data = SimpleNamespace(flights=flights_, boundary=[], sites=None, wet_starts=None)
    fitted = model.Logistic(np.zeros(6), np.ones(6), np.zeros(6), 0.0)
    assert model.score_thresholds("TMSY", Path("."), [], data, fitted) == [0.5]


def test_flight_gates_pairs_a_sweep_with_each_flight_it_can_score(monkeypatch):
    shape = (2, 3)
    under = {
        "a": np.array([[True, True, False], [False, False, False]]),
        "b": np.zeros(shape, bool),
    }

    class Cache:  # pylint: disable=too-few-public-methods
        """One tilt, with the middle column outside the envelope."""

        def __init__(self, *_args):
            pass

        def get(self, tilt, _shape):
            eligible = np.array([[True, False, True]] * 2)
            return (SimpleNamespace(lat=np.zeros(shape)), eligible) if tilt == 0.3 else None

    monkeypatch.setattr(grids, "SectorCache", Cache)
    monkeypatch.setattr(grids, "path_mask", lambda _sector, _site, _tilt, path: under[path])
    data = _dataset()
    data.paths = {"a": "a", "b": "b"}
    sweeps = [
        (_grid(50, shape=shape), "before a"),
        (_grid(70, shape=shape), "during a"),
        (_grid(70, tilt=1.0, shape=shape), "a tilt with no sector"),
        (_grid(155, shape=shape), "during b, whose path misses every eligible gate"),
        (_grid(400, shape=shape), "long after both"),
    ]
    found = list(grids.flight_gates("TMSY", data, sweeps))
    assert [(flight.flight_id, period, item[1]) for flight, period, _, item in found] == [
        ("a", "control", "before a"),
        ("a", "during", "during a"),
    ]
    assert found[0][2].tolist() == [[True, False, False], [False, False, False]]


def test_bag_table_indexes_the_rows_it_was_given():
    table = model.BagTable(2)
    assert table.result()[0].empty and table.result()[1].shape == (0, 2)
    flight = SimpleNamespace(flight_id="a", train=1)
    table.add(flight, "during", 60.0, np.ones((3, 2)), True)
    table.add(flight, "control", 120.0, np.empty((0, 2)), False)
    table.add(flight, "control", 180.0, np.zeros((1, 2)), False)
    bags, rows = table.result()
    assert bags[["row_start", "row_end"]].to_numpy().tolist() == [[0, 3], [3, 3], [3, 4]]
    assert bags["train"].tolist() == [True, True, True]
    assert bags["strict_hit"].tolist() == [True, False, False]
    assert rows.shape == (4, 2) and rows[:3].all() and not rows[3].any()


def test_iter_sweeps_reads_another_kind_of_sweep_when_given_its_source(tmp_path):
    names = ["TMSY20261203_000000_V08", "TMSY20261203_001000_V08", "TMSY20261203_002000_V08"]
    for name in names[:2]:
        (tmp_path / "TMSY").mkdir(exist_ok=True)
        (tmp_path / "TMSY" / f"{name}.npz").touch()

    class Stream:  # pylint: disable=too-few-public-methods
        """Returns nothing for the first sweep, then the sweep's own time."""

        baseline = "kept"

        def __init__(self):
            self.seen = 0

        def push(self, grid):
            self.seen += 1
            return None if self.seen == 1 else (grid.time, grid.time + 1.0)

    def load(path):
        start = 600.0 * names.index(path.name.removesuffix(".npz"))
        return [SimpleNamespace(time=start), SimpleNamespace(time=start + 60.0)]

    stream = Stream()
    wet = np.array([30.0 - config.PRECIP_HOLD_MIN * 60.0])
    found = list(model.iter_sweeps(tmp_path, "TMSY", names, wet, (load, stream)))
    # The sweep at 0 s is within the hold of the wet volume and never reaches
    # the stream; the one at 60 s is the stream's first; the third file is missing.
    assert stream.seen == 3
    assert [(grid.time, a, b, base) for grid, a, b, base in found] == [
        (600.0, 600.0, 601.0, "kept"),
        (660.0, 660.0, 661.0, "kept"),
    ]
