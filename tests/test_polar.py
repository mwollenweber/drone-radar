"""Tests for the surveillance-sweep (dual-polarisation) check."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from droneradar import config, grids, model, polar

SHAPE = (2, 3)


def _sweep(minute, *, refl=None, cfp=None, zdr=None, rho=None, tilt=0.3):
    def field(values, fill):
        out = np.full(SHAPE, fill, dtype=np.float32)
        if values is not None:
            out[0, : len(values)] = values
        return out

    return polar.PolarGrid(
        time=minute * 60.0,
        tilt=tilt,
        refl=field(refl, np.nan),
        zdr=field(zdr, np.nan),
        rho=field(rho, np.nan),
        phi=field(None, np.nan),
        cfp=field(cfp, polar.CFP_NONE),
    )


def _column(features, name):
    return features[0, :, polar.FEATURES.index(name)]


def test_features_compare_a_gate_with_its_own_past():
    past = [_sweep(m, refl=[4.0, np.nan, np.nan]) for m in range(3)]
    past.append(_sweep(3, refl=[6.0, 2.0, np.nan]))
    now = _sweep(4, refl=[12.0, 2.0, 0.0], zdr=[3.0, np.nan, -1.0], rho=[0.6, np.nan, 0.99])
    features, usable = polar.polar_features(now, past)
    assert usable[0].tolist() == [True, True, True]
    assert not usable[1].any()
    assert _column(features, "z").tolist() == [12.0, 2.0, 0.0]
    # Medians of the past: 4 dBZ; empty three times in four; never an echo.
    assert _column(features, "dz").tolist() == [
        8.0,
        2.0 - config.EMPTY_GATE_DBZ,
        0.0 - config.EMPTY_GATE_DBZ,
    ]
    assert _column(features, "new").tolist() == [0.0, 0.75, 1.0]
    assert _column(features, "zdr").tolist() == [3.0, 0.0, -1.0]
    assert _column(features, "rho") == pytest.approx([0.6, 1.0, 0.99])
    assert _column(features, "has_echo").tolist() == [1.0, 1.0, 1.0]


def test_features_read_the_clutter_filter_codes():
    quiet = [_sweep(m, refl=[1.0, 1.0, 1.0]) for m in range(3)]
    quiet.append(_sweep(3, refl=[1.0, 1.0, 1.0], cfp=[9.0, polar.CFP_NONE, polar.CFP_NONE]))
    now = _sweep(4, cfp=[12.0, polar.CFP_POINT, polar.CFP_POLAR])
    features, usable = polar.polar_features(now, quiet)
    # No reflectivity anywhere: a gate is scored only where a filter acted on it.
    assert usable[0].tolist() == [True, True, False]
    assert _column(features, "removed").tolist() == [12.0, 0.0, 0.0]
    assert _column(features, "point").tolist() == [0.0, 1.0, 0.0]
    assert _column(features, "new_filter").tolist() == [0.75, 1.0, 0.0]
    assert _column(features, "z").tolist() == [config.EMPTY_GATE_DBZ] * 3


def test_stream_waits_for_a_baseline_and_keeps_tilts_apart():
    stream = polar.PolarStream()
    for minute in range(config.BASELINE_MIN_SWEEPS):
        assert stream.push(_sweep(minute, refl=[1.0])) is None
    assert stream.push(_sweep(9, refl=[1.0], tilt=0.5)) is None
    features, usable = stream.push(_sweep(10, refl=[7.0]))
    assert usable[0, 0]
    assert _column(features, "dz")[0] == 6.0
    assert stream.baseline is None


def _rows(**columns):
    length = len(next(iter(columns.values())))
    rows = np.zeros((length, len(polar.FEATURES)))
    rows[:, polar.FEATURES.index("z")] = config.EMPTY_GATE_DBZ
    for name, values in columns.items():
        rows[:, polar.FEATURES.index(name)] = values
    if "has_echo" not in columns:
        z = rows[:, polar.FEATURES.index("z")]
        rows[:, polar.FEATURES.index("has_echo")] = z > config.EMPTY_GATE_DBZ
    return rows


def test_measure_separates_echo_from_filter_only_gates():
    rows = _rows(
        z=[5.0, config.EMPTY_GATE_DBZ],
        dz=[config.RAISED_ECHO_DB, 30.0],
        new=[0.0, 1.0],
        zdr=[2.0, 9.0],
        rho=[0.7, 0.1],
        point=[0.0, 1.0],
        new_filter=[0.0, 1.0],
    )
    found = polar.measure(rows)
    assert found["echo"] and found["raised"] and not found["new"]
    assert found["point"] and found["new_filter"]
    assert found["new_point"] and not found["new_ground"]
    ground = polar.measure(_rows(removed=[9.0], new_filter=[1.0]))
    assert ground["new_ground"] and not ground["new_point"] and not ground["point"]
    assert found["echo_gates"] == 1
    assert found["zdr_sum"] == 2.0 and found["rho_sum"] == 0.7
    nothing = polar.measure(_rows(z=[]))
    assert not any(nothing[flag] for flag in polar.FLAGS)


def _bags(flights=16):
    rng = np.random.default_rng(4)
    table = model.BagTable(len(polar.FEATURES))
    for number in range(flights):
        for sweep in range(12):
            during = sweep < 4
            block = _rows(
                z=rng.normal(0.0, 1.0, 4),
                rho=rng.normal(0.4 if during else 0.9, 0.05, 4),
                point=[1.0 if during else 0.0, 0.0, 0.0, 0.0],
            )
            flight = SimpleNamespace(flight_id=f"f{number}", train=number % 2 == 0)
            table.add(flight, "during" if during else "control", float(sweep), block, False)
    return table.result()


def _compare(bags, rows):
    return polar.compare(bags, rows, polar.flag_table(bags, rows))


def test_compare_shows_what_each_feature_set_adds():
    found = _compare(*_bags())
    assert found["counts"]["point"]["rate_during"] == 1.0
    assert found["counts"]["point"]["rate_control"] == 0.0
    assert found["counts"]["echo"]["likelihood_ratio"] == pytest.approx(1.0)
    assert found["mean"]["during"]["rho"] == pytest.approx(0.4, abs=0.05)
    assert found["mean"]["control"]["rho"] == pytest.approx(0.9, abs=0.05)
    assert list(found["models"]) == list(polar.MODELS)
    assert found["models"]["reflectivity"]["test_auc"] < 0.7
    assert found["models"]["dual_pol"]["test_auc"] > 0.95
    assert set(found["models"]["dual_pol"]["coefficients"]) == set(polar.FEATURES[:6])
    widest = polar.FEATURES[: polar.MODELS["clutter_filter"]]
    assert list(found["models"]["clutter_filter"]["coefficients"]) == list(widest)
    assert "has_echo" not in widest


def test_compare_skips_the_models_without_held_out_flights():
    bags, rows = _bags()
    found = _compare(bags.assign(train=True), rows)
    assert not found["models"]
    assert found["counts"]["point"]["hits_during"] == 16 * 4


def test_cache_round_trip_and_reuse(tmp_path, monkeypatch):
    sweeps = [_sweep(1, refl=[3.0], cfp=[polar.CFP_POINT], zdr=[1.5], rho=[0.8])]
    calls = []

    def scan(path, _site, _boundary):
        calls.append(path)
        return sweeps, ""

    monkeypatch.setattr(polar, "scan_polar", scan)
    dest = tmp_path / "polar" / "KHDC" / "KHDC20261203_000000_V06.npz"
    record = polar.polar_to_cache("raw/KHDC20261203_000000_V06", "KHDC", [], str(dest))
    assert record == {"site": "KHDC", "volume": "KHDC20261203_000000_V06", "error": "", "sweeps": 1}
    (stored,) = polar.load_polar(dest)
    assert stored.time == 60.0 and stored.tilt == pytest.approx(0.3)
    assert stored.refl[0, 0] == 3.0 and np.isnan(stored.refl[1, 2])
    assert stored.cfp[0, 0] == polar.CFP_POINT and stored.cfp[1, 2] == polar.CFP_NONE
    assert stored.rho[0, 0] == pytest.approx(0.8, abs=1e-3)
    polar.polar_to_cache("raw/KHDC20261203_000000_V06", "KHDC", [], str(dest))
    assert len(calls) == 1
    dest.write_bytes(b"broken")
    polar.polar_to_cache("raw/KHDC20261203_000000_V06", "KHDC", [], str(dest))
    assert len(calls) == 2


def test_cache_is_not_written_for_a_volume_that_cannot_be_read(tmp_path, monkeypatch):
    monkeypatch.setattr(polar, "scan_polar", lambda *args: ([], "ValueError: bad file"))
    dest = tmp_path / "KHDC20261203_000000_V06.npz"
    record = polar.polar_to_cache("raw/KHDC20261203_000000_V06", "KHDC", [], str(dest))
    assert record["error"] == "ValueError: bad file" and record["sweeps"] == 0
    assert not Path(dest).exists()


def test_flight_excess_weighs_a_flight_by_its_sweeps():
    table = pd.DataFrame(
        {
            "flight_id": ["a"] * 6 + ["b"] * 12 + ["c"] * 3,
            "period": ["during"] * 2
            + ["control"] * 4
            + ["during"] * 6
            + ["control"] * 6
            + ["during"] * 3,
            "hit": [True, True, False, False, False, True] + [False] * 12 + [True] * 3,
        }
    )
    found = polar.flight_excess(table, "hit")
    # "c" has no control sweep and drops out.
    assert list(found.index) == ["a", "b"]
    assert found.loc["a", "weight"] == pytest.approx(2 * 4 / 6)
    assert found.loc["a", "excess"] == pytest.approx(2 * 4 / 6 * (1.0 - 0.25))
    assert found.loc["b", "weight"] == pytest.approx(3.0)
    assert found.loc["b", "excess"] == 0.0


def test_date_test_flips_whole_dates():
    flights = [f"f{n}" for n in range(40)]
    excess = pd.Series(1.0, index=flights)
    spread = pd.Series([n // 2 for n in range(40)], index=flights)
    one_day = pd.Series(0, index=flights)
    # Twenty dates all positive: almost no random flip does as well.
    assert polar.date_test(excess, spread) < 0.001
    # The same flights on a single date: one coin toss.
    assert polar.date_test(excess, one_day) == pytest.approx(0.5, abs=0.02)
    assert polar.date_test(-excess, spread) > 0.999


def test_swapped_paths_come_from_far_enough_away():
    paths = {
        "west": (np.array([29.95]), np.array([-90.20])),
        "west2": (np.array([29.951]), np.array([-90.201])),
        "east": (np.array([29.95]), np.array([-90.00])),
    }
    data = SimpleNamespace(paths=paths)
    for seed in range(1, 6):
        found = polar.swapped_paths(data, seed)
        assert found["west"] is paths["east"] and found["west2"] is paths["east"]
        assert found["east"] in (paths["west"], paths["west2"])
    alone = SimpleNamespace(paths={"only": paths["west"]})
    assert polar.swapped_paths(alone, 1)["only"] is paths["west"]


def test_elsewhere_sets_the_own_path_against_the_swapped_draws(monkeypatch):
    class Pool:
        """Stands in for the process pool: runs each job in this process."""

        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def map(self, function, jobs):
            return [function(job) for job in jobs]

    flights = [f"f{n}" for n in range(30)]
    quiet = pd.DataFrame({"weight": 2.0, "excess": 0.0}, index=flights)

    seen = []

    def draws(job):
        assert job[0] == "KHDC" and job[3] == config.MAX_ALTITUDE_MSL_M
        seen.extend(job[2])
        return [{flag: quiet for flag in polar.FLAGS} for _ in job[2]]

    monkeypatch.setattr(polar, "ProcessPoolExecutor", Pool)
    monkeypatch.setattr(polar, "_elsewhere_draws", draws)
    monkeypatch.setattr(config, "ELSEWHERE_DRAWS", 4)
    table = pd.DataFrame(
        [
            {
                "flight_id": f,
                "period": period,
                **{flag: flag == "new_point" and period == "during" for flag in polar.FLAGS},
            }
            for f in flights
            for period in ("during", "control")
        ]
    )
    dates = pd.Series(range(30), index=flights)
    found = polar.elsewhere("KHDC", Path("."), table, dates)
    assert found["new_point"]["own_points"] == pytest.approx(100.0)
    assert found["new_point"]["other_points_range"] == [0.0, 0.0]
    assert found["new_point"]["draws_reaching_own"] == 0
    assert found["new_point"]["own_minus_other_points"] == pytest.approx(100.0)
    assert found["new_point"]["own_minus_other_p_by_date"] < 0.001
    assert found["echo"]["own_points"] == 0.0
    assert found["echo"]["draws_reaching_own"] == 4
    assert sorted(seen) == [1, 2, 3, 4]


def test_run_writes_an_empty_result_when_no_volume_is_read(tmp_path, monkeypatch):
    data = SimpleNamespace(boundary=[], wet_starts=None)
    plan = pd.DataFrame({"site": ["KHDC"], "volume": ["v"], "local_path": ["v"]})
    monkeypatch.setattr(polar, "load_dataset", lambda data_dir: (data, plan))
    monkeypatch.setattr(polar, "map_volumes", lambda *args: [])
    monkeypatch.setattr(config, "RADARS", {"TMSY": config.ALL_RADARS["TMSY"]})
    polar.run(tmp_path, tmp_path / "results")
    written = (tmp_path / "results" / polar.OUTPUT_FILE).read_text(encoding="utf-8")
    assert '"radars": {}' in written


def test_measure_counts_an_echo_as_faint_as_the_empty_gate_value():
    faint = config.EMPTY_GATE_DBZ - 2.0
    found = polar.measure(
        _rows(z=[faint, config.EMPTY_GATE_DBZ], has_echo=[1.0, 0.0], new=[1.0, 1.0])
    )
    assert found["echo"] and found["new"]
    assert found["echo_gates"] == 1


def test_features_mark_a_faint_echo_as_an_echo():
    past = [_sweep(m) for m in range(3)]
    now = _sweep(3, refl=[config.EMPTY_GATE_DBZ - 3.0, np.nan, np.nan])
    features, usable = polar.polar_features(now, past)
    assert usable[0].tolist() == [True, False, False]
    assert _column(features, "has_echo").tolist() == [1.0, 0.0, 0.0]
    assert polar.measure(features[usable])["echo"]


def test_own_minus_other_compares_rises_and_leaves_out_unmeasured_flights():
    own = pd.DataFrame(
        {"weight": [2.0, 4.0, 1.0], "excess": [1.0, 0.0, 0.5]}, index=["a", "b", "c"]
    )
    # Draw sweep counts differ from the own path's: only the rise is compared.
    first = pd.DataFrame({"weight": [10.0, 1.0], "excess": [2.0, 0.5]}, index=["a", "b"])
    second = pd.DataFrame({"weight": [5.0], "excess": [2.0]}, index=["a"])
    net, weight = polar.own_minus_other(own, [first, second])
    assert list(net.index) == ["a", "b"]  # no draw measured "c"
    assert net["a"] == pytest.approx(2.0 * (0.5 - (0.2 + 0.4) / 2))
    assert net["b"] == pytest.approx(4.0 * (0.0 - 0.5))
    assert weight.tolist() == [2.0, 4.0]
    empty, none = polar.own_minus_other(own, [first.iloc[:0]])
    assert empty.empty and none.empty


def test_collect_many_reads_the_sweeps_once_for_every_set_of_paths(monkeypatch):
    masks = {
        "west": np.array([[True, False, False], [False, False, False]]),
        "east": np.array([[False, False, True], [False, False, True]]),
    }

    class Cache:  # pylint: disable=too-few-public-methods
        """Every gate of the one tilt is inside the envelope."""

        def __init__(self, *_args):
            pass

        def get(self, _tilt, _shape):
            return SimpleNamespace(lat=np.zeros(SHAPE)), np.ones(SHAPE, bool)

    reads = []

    def sweeps(*_args):
        reads.append(1)
        for minute in (50, 70):
            features = np.full((*SHAPE, len(polar.FEATURES)), float(minute))
            yield _sweep(minute), features, np.ones(SHAPE, bool), None

    monkeypatch.setattr(polar, "SectorCache", Cache)
    monkeypatch.setattr(polar, "iter_sweeps", sweeps)
    monkeypatch.setattr(grids, "path_mask", lambda _s, _site, _t, path: masks[path])
    flights = pd.DataFrame(
        {"flight_id": ["a"], "takeoff": [3600.0], "landing": [4800.0], "train": [True]}
    )
    data = model.Dataset(
        flights,
        {"a": "west"},
        (np.array(["a"]), np.array([3600.0]), np.array([4800.0])),
        [],
        np.empty(0),
    )
    found = polar.collect_many("KHDC", Path("."), data, [{"a": "west"}, {"a": "east"}])
    assert len(reads) == 1
    (west, west_rows), (east, east_rows) = found
    assert west["period"].tolist() == east["period"].tolist() == ["control", "during"]
    assert west_rows.shape == (2, len(polar.FEATURES)) and east_rows.shape == (
        4,
        len(polar.FEATURES),
    )
    assert west_rows[:, 0].tolist() == [50.0, 70.0]
    assert east_rows[:, 0].tolist() == [50.0, 50.0, 70.0, 70.0]
