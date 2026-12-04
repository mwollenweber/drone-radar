"""Tests for the spectrum-width check for rotor blades."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import numpy as np
import pandas as pd
import pytest

from droneradar import blades, config, grids


def test_rotor_width_follows_the_pulse_pair_estimator():
    # Blade power a tenth of the body's: S/R1 = 1.1.
    expected = 25.0 * np.sqrt(2.0) / np.pi * np.sqrt(np.log(1.1))
    assert blades.rotor_width(25.0, -10.0) == pytest.approx(expected)
    assert blades.rotor_width(25.0, -10.0) == pytest.approx(3.47, abs=0.01)
    assert blades.rotor_width(25.0, -30.0) < blades.rotor_width(25.0, -20.0) < 1.2
    assert blades.rotor_width(50.0, -10.0) == pytest.approx(2.0 * blades.rotor_width(25.0, -10.0))


def test_physics_says_how_often_the_blade_spread_folds():
    found = blades.physics()["radars"]
    for site_id, site in config.ALL_RADARS.items():
        entry = found[site_id]
        assert entry["blade_doppler_hz"] == pytest.approx(
            2.0 * config.ROTOR_TIP_SPEED_M_S / site.wavelength_m
        )
        assert entry["times_folded"] == pytest.approx(
            entry["blade_doppler_hz"] / entry["sampled_doppler_hz"]
        )
        assert entry["times_folded"] > 2.0
        assert set(entry["width_added_m_s"]) == {"-10", "-20", "-30"}


def _rows(refl, width):
    rows = np.zeros((len(refl), len(grids.FEATURE_NAMES)))
    rows[:, grids.FEATURE_NAMES.index("z")] = refl
    rows[:, grids.FEATURE_NAMES.index("width")] = width
    return rows


def test_measure_reads_width_and_strength_of_the_scored_gates():
    found = blades.measure(_rows([0.0, 12.0], [1.0, 5.0]))
    assert found["moving"]
    assert found["echo_gates"] == 2
    assert found["width_sum"] == pytest.approx(6.0)
    assert found["wide_2"] and found["wide_4"] and not found["wide_6"]
    # The one wide echo is 12 dBZ: strong enough to be a body.
    assert not found["faint_wide"]


def test_measure_calls_a_wide_echo_faint_below_the_body_strength():
    assert blades.measure(_rows([-3.0], [4.5]))["faint_wide"]
    assert blades.measure(_rows([config.EMPTY_GATE_DBZ], [4.5]))["faint_wide"]
    assert not blades.measure(_rows([-3.0], [3.5]))["faint_wide"]


def test_measure_reports_a_sweep_with_nothing_to_score():
    found = blades.measure(_rows([], []))
    assert not found["moving"] and not found["wide_2"] and not found["faint_wide"]
    assert found["echo_gates"] == 0 and found["width_sum"] == 0.0


def _bags(rows):
    names = ["flight_id", "period", "width", "gates"]
    table = pd.DataFrame(rows, columns=names)
    out = pd.DataFrame({"flight_id": table["flight_id"], "period": table["period"]})
    out["moving"] = table["gates"] > 0
    for level in config.WIDE_SPECTRUM_M_S:
        out[f"wide_{level:g}"] = out["moving"] & (table["width"] >= level)
    out["faint_wide"] = out["wide_4"]
    out["echo_gates"] = table["gates"]
    out["width_sum"] = table["width"] * table["gates"]
    return out


def test_compare_finds_wider_echo_while_airborne():
    rows = []
    for flight in range(12):
        rows += [(f"f{flight}", "during", 6.5, 2)] * 4
        rows += [(f"f{flight}", "control", 6.5 if flight % 4 == 0 else 1.5, 2)] * 8
    found = blades.compare(_bags(rows))
    assert found["sweeps"] == 12 * 12
    assert found["wide_6"]["rate_during"] == 1.0
    assert found["wide_6"]["rate_control"] == pytest.approx(0.25)
    assert found["wide_6"]["likelihood_ratio"] > 2.0
    assert found["wide_6"]["permutation"]["p_greater"] < 0.01
    assert found["moving"]["likelihood_ratio"] == pytest.approx(1.0)
    assert found["mean_width"]["flights"] == 12
    assert found["mean_width"]["during_m_s"] == pytest.approx(6.5)
    assert found["mean_width"]["control_m_s"] == pytest.approx((3 * 6.5 + 9 * 1.5) / 12)


def test_mean_width_leaves_out_flights_with_no_echo_in_one_period():
    rows = [
        ("a", "during", 3.0, 2),
        ("a", "control", 2.0, 4),
        ("b", "during", 9.0, 1),
        ("b", "control", 0.0, 0),
        ("c", "control", 5.0, 1),
    ]
    found = blades.mean_width(_bags(rows))
    assert found["flights"] == 1
    assert found["during_m_s"] == pytest.approx(3.0)
    assert found["control_m_s"] == pytest.approx(2.0)


def test_collect_measures_each_bag_of_the_detectors_own_gates(monkeypatch):
    bags = pd.DataFrame(
        {
            "flight_id": ["f", "f", "g"],
            "period": ["control", "during", "during"],
            "row_start": [0, 2, 3],
            "row_end": [2, 3, 3],
        },
        index=[5, 6, 7],
    )
    rows = _rows([0.0, 0.0, -2.0], [1.0, 1.5, 6.5])
    monkeypatch.setattr(blades, "collect_bags", lambda *args: (bags, rows))
    found = blades.collect("KHDC", None, [], None)
    assert list(found["flight_id"]) == ["f", "f", "g"]
    assert list(found["period"]) == ["control", "during", "during"]
    assert list(found["echo_gates"]) == [2, 1, 0]
    assert list(found["wide_6"]) == [False, True, False]
    assert list(found["faint_wide"]) == [False, True, False]
    assert list(found["moving"]) == [True, True, False]


def test_collect_returns_nothing_when_no_sweep_crosses_a_path(monkeypatch):
    empty = (pd.DataFrame(), np.empty((0, len(grids.FEATURE_NAMES))))
    monkeypatch.setattr(blades, "collect_bags", lambda *args: empty)
    assert blades.collect("KHDC", None, [], None).empty


def test_run_logs_every_test_whatever_the_wide_levels(tmp_path, monkeypatch):
    bags = pd.DataFrame({"flight_id": ["f"], "period": ["during"]})
    rates = {"rate_during": 0.5, "rate_control": 0.25}
    monkeypatch.setattr(
        blades, "dataset_with_scans", lambda data_dir: (None, {"TMSY": (["v"], [])})
    )
    monkeypatch.setattr(blades, "collect", lambda *args: bags)
    monkeypatch.setattr(blades, "compare", lambda found: {flag: rates for flag in blades.flags()})
    monkeypatch.setattr(config, "RADARS", {"TMSY": config.ALL_RADARS["TMSY"]})
    monkeypatch.setattr(config, "FAINT_WIDE_M_S", 5.0)  # not one of WIDE_SPECTRUM_M_S
    blades.run(tmp_path, tmp_path / "results")
    assert (tmp_path / "results" / blades.OUTPUT_FILE).exists()
