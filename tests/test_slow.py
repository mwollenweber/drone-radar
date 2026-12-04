"""Tests for the slow-and-hovering check."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from droneradar import config, grids, model, slow


def test_bands_split_at_the_detectors_speed_floor():
    found = slow.bands()
    assert found["slow"][0] == 0.0
    assert found["slow"][1] < config.HIT_MIN_ABS_VELOCITY
    assert found["slow"][1] == pytest.approx(config.HIT_MIN_ABS_VELOCITY)
    assert found["any"] == (0.0, config.MAX_DRONE_SPEED)


def test_speed_band_swaps_the_limits_and_puts_them_back():
    before = config.HIT_MIN_ABS_VELOCITY, config.MAX_DRONE_SPEED
    with slow.speed_band(0.0, 0.5):
        inside = config.HIT_MIN_ABS_VELOCITY, config.MAX_DRONE_SPEED
    after = config.HIT_MIN_ABS_VELOCITY, config.MAX_DRONE_SPEED
    assert inside == (0.0, 0.5)
    assert after == before
    with pytest.raises(RuntimeError), slow.speed_band(0.0, 0.5):
        raise RuntimeError("stopped part way")
    after = config.HIT_MIN_ABS_VELOCITY, config.MAX_DRONE_SPEED
    assert after == before


def _sweep(velocity):
    shape = (1, len(velocity))
    return grids.SweepGrid(
        time=0.0,
        tilt=0.3,
        refl=np.full(shape, 5.0, dtype=np.float32),
        velocity=np.array([velocity], dtype=np.float32),
        width=np.ones(shape, dtype=np.float32),
    )


def test_the_slow_band_scores_only_echoes_the_detector_discards():
    grid = _sweep([0.0, -0.5, 1.0, 6.0, np.nan])
    base = np.full(grid.refl.shape, np.nan), np.zeros(grid.refl.shape)
    detector = grids.gate_features(grid, *base)[1]
    with slow.speed_band(*slow.bands()["slow"]):
        slower = grids.gate_features(grid, *base)[1]
    with slow.speed_band(*slow.bands()["any"]):
        either = grids.gate_features(grid, *base)[1]
    assert detector.tolist() == [[False, False, True, True, False]]
    assert slower.tolist() == [[True, True, False, False, False]]
    assert either.tolist() == [[True, True, True, True, False]]


def test_a_synthetic_target_moves_at_a_speed_inside_the_band():
    grid = _sweep([np.nan] * 6)
    grid.refl[:] = np.nan
    base = np.full(grid.refl.shape, np.nan), np.zeros(grid.refl.shape)
    mask = np.ones(grid.refl.shape, bool)
    rng = np.random.default_rng(1)
    speed = grids.FEATURE_NAMES.index("speed")
    with slow.speed_band(*slow.bands()["slow"]):
        for _ in range(20):
            # pylint: disable-next=protected-access
            rows = model._injected_rows(grid, mask, base, 10.0, rng)
            assert len(rows) == 1
            assert rows[0, speed] < config.MAX_DRONE_SPEED < 1.0


def _rows(rise, fresh):
    rows = np.zeros((len(rise), len(grids.FEATURE_NAMES)))
    rows[:, grids.FEATURE_NAMES.index("dz")] = rise
    rows[:, grids.FEATURE_NAMES.index("new_valid")] = fresh
    return rows


def test_measure_tells_a_raised_echo_from_a_new_one():
    found = slow.measure(_rows([config.RAISED_ECHO_DB, 0.0], [0.0, 0.5]))
    assert found == {"echo": True, "raised": True, "new": False, "echo_gates": 2}
    found = slow.measure(_rows([1.0], [config.NEW_ECHO_SHARE]))
    assert found == {"echo": True, "raised": False, "new": True, "echo_gates": 1}
    assert slow.measure(_rows([], [])) == {
        "echo": False,
        "raised": False,
        "new": False,
        "echo_gates": 0,
    }


def _bags(flights=12, new_while_airborne=True):
    table = model.BagTable(len(grids.FEATURE_NAMES))
    for number in range(flights):
        flight = SimpleNamespace(flight_id=f"f{number}", train=number % 2 == 0)
        for sweep in range(12):
            fresh = 1.0 if sweep < 4 and new_while_airborne else 0.0
            period = "during" if sweep < 4 else "control"
            table.add(flight, period, float(sweep), _rows([0.0, 0.0], [fresh, 0.0]), False)
    return table.result()


def test_counts_find_an_echo_that_is_new_only_while_airborne():
    found = slow.counts(*_bags())
    assert found["sweeps"] == 12 * 12
    assert found["new"]["rate_during"] == 1.0
    assert found["new"]["rate_control"] == 0.0
    assert found["new"]["permutation"]["p_greater"] < 0.01
    assert found["echo"]["likelihood_ratio"] == pytest.approx(1.0)
    assert found["raised"]["hits_during"] == 0
    assert found["echo_gates_per_sweep"] == {"during": 2.0, "control": 2.0}


def test_trained_reports_the_held_out_result_or_nothing():
    found = slow.trained(*_bags())
    assert found["test_flights"] == 6
    assert found["test_auc"] == pytest.approx(1.0)
    assert set(found["coefficients"]) == set(grids.FEATURE_NAMES)
    bags, rows = _bags()
    assert not slow.trained(bags.assign(train=True), rows)


def test_run_band_adds_the_injected_strengths(monkeypatch):
    calls = []

    def collect(_site, _scan, _volumes, _data, dbz=None):
        calls.append(dbz)
        return _bags(new_while_airborne=dbz is not None)

    monkeypatch.setattr(slow, "collect_bags", collect)
    found = slow.run_band("KHDC", None, [], None)
    assert calls == [None, *config.SLOW_INJECT_DBZ]
    assert found["counts"]["new"]["hits_during"] == 0
    assert set(found["injected"]) == {f"{dbz:g}" for dbz in config.SLOW_INJECT_DBZ}
    assert found["injected"]["10"]["test_auc"] == pytest.approx(1.0)
    monkeypatch.setattr(slow, "collect_bags", lambda *args: (pd.DataFrame(), np.empty((0, 6))))
    assert not slow.run_band("KHDC", None, [], None)
