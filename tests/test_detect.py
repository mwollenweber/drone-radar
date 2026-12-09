"""Tests for the hit definition, controls and permutation test."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from droneradar import config, detect, extract, radar


def _grid(value=np.nan):
    return np.full((7, 9), value, dtype=np.float32)


def test_neighbour_count_isolated_and_extended():
    refl = _grid()
    refl[3, 4] = 10.0
    assert detect.neighbour_count(refl, 6.0)[3, 4] == 0
    refl[2:5, 3:6] = 10.0
    assert detect.neighbour_count(refl, 6.0)[3, 4] == 8
    assert detect.neighbour_count(refl, 6.0)[2, 3] == 3


def test_neighbour_count_ignores_much_weaker_neighbours():
    refl = _grid(-10.0)
    refl[3, 4] = 10.0
    assert detect.neighbour_count(refl, 6.0)[3, 4] == 0
    refl[3, 5] = 5.0
    assert detect.neighbour_count(refl, 6.0)[3, 4] == 1


def _hit_inputs():
    refl, vel = _grid(), _grid()
    buffered = np.zeros((7, 9), dtype=bool)
    buffered[2:5, 3:6] = True
    alignment = np.ones((7, 9))
    refl[3, 4], vel[3, 4] = 10.0, 6.0
    return refl, vel, buffered, alignment


def test_hit_cells_accepts_isolated_moving_echo_on_path():
    hits = detect.hit_cells(*_hit_inputs())
    assert hits["strict"].sum() == 1
    assert hits["strict"][3, 4]
    assert hits["loose"][3, 4]


def test_hit_cells_rejects_stationary_echo():
    refl, vel, buffered, alignment = _hit_inputs()
    vel[3, 4] = 0.5
    hits = detect.hit_cells(refl, vel, buffered, alignment)
    assert not hits["strict"].any()
    assert not hits["loose"].any()


def test_hit_cells_rejects_echo_outside_mask_and_outside_band():
    refl, vel, buffered, alignment = _hit_inputs()
    refl[0, 0], vel[0, 0] = 10.0, 6.0
    refl[3, 4] = 45.0
    hits = detect.hit_cells(refl, vel, buffered, alignment)
    assert not hits["strict"].any()
    assert not hits["loose"].any()


def test_hit_cells_rejects_censored_velocity():
    refl, vel, buffered, alignment = _hit_inputs()
    vel[3, 4] = np.nan
    assert not detect.hit_cells(refl, vel, buffered, alignment)["loose"].any()


def test_hover_takes_only_the_reflectivity_only_gate():
    refl, vel, buffered, alignment = _hit_inputs()
    hits = detect.hit_cells(refl, vel, buffered, alignment)
    assert not hits["hover"].any()  # it has a velocity: the moving criteria own it
    vel[3, 4] = np.nan
    hits = detect.hit_cells(refl, vel, buffered, alignment)
    assert hits["hover"].sum() == 1 and hits["hover"][3, 4]
    assert not hits["strict"].any() and not hits["loose"].any()


def test_hover_needs_the_band_the_mask_and_a_point_echo():
    refl, vel, buffered, alignment = _hit_inputs()
    vel[:] = np.nan
    refl[3, 4] = config.HIT_DBZ_MAX + 1.0
    assert not detect.hit_cells(refl, vel, buffered, alignment)["hover"].any()
    refl[3, 4] = 10.0
    refl[0, 0] = 10.0  # outside the path mask
    assert detect.hit_cells(refl, vel, buffered, alignment)["hover"].sum() == 1
    refl[2:5, 3:6] = 10.0  # an extended echo: its middle is not a point
    assert not detect.hit_cells(refl, vel, buffered, alignment)["hover"][3, 4]


def test_hit_cells_path_consistency():
    refl, vel, buffered, alignment = _hit_inputs()
    alignment[:] = 0.1  # path runs almost across the beam: at most 2 + 1 m/s radial
    vel[3, 4] = 6.0
    hits = detect.hit_cells(refl, vel, buffered, alignment)
    assert hits["loose"][3, 4]
    assert not hits["strict"][3, 4]
    vel[3, 4] = -2.5
    assert detect.hit_cells(refl, vel, buffered, alignment)["strict"][3, 4]


def test_hit_cells_rejects_extended_echo():
    refl, vel, buffered, alignment = _hit_inputs()
    refl[2:5, 3:6], vel[2:5, 3:6] = 10.0, 6.0
    hits = detect.hit_cells(refl, vel, buffered, alignment)
    assert hits["loose"].sum() == 9
    assert not hits["strict"][3, 4]


def test_paired_permutation_detects_a_consistent_shift():
    rng = np.random.default_rng(0)
    control = rng.uniform(0.0, 0.2, 20)
    result = detect.paired_permutation(control + 0.3, control)
    assert result["n_pairs"] == 20
    assert result["mean_difference"] == pytest.approx(0.3)
    assert result["p_greater"] < 0.001
    assert result["p_two_sided"] < 0.001


def test_paired_permutation_null_is_not_significant():
    rng = np.random.default_rng(1)
    first, second = rng.uniform(0, 1, 25), rng.uniform(0, 1, 25)
    result = detect.paired_permutation(first, second)
    assert result["p_two_sided"] > 0.05


def test_paired_permutation_identical_rates_give_p_one():
    rates = np.array([0.0, 0.0, 0.0, 0.0])
    result = detect.paired_permutation(rates, rates)
    assert result["mean_difference"] == 0.0
    assert result["p_greater"] == 1.0


def test_paired_permutation_needs_two_pairs():
    result = detect.paired_permutation(np.array([0.5]), np.array([0.1]))
    assert result["n_pairs"] == 1
    assert np.isnan(result["p_greater"])


def test_flight_rates_counts_only_doppler_sweeps():
    sweeps = pd.DataFrame(
        {
            "period": ["during", "during", "during", "prepost", "prepost", "ctrlday"],
            "has_velocity": [True, True, False, True, True, True],
            "n_strict": [1, 0, 5, 0, 0, 2],
            "n_loose": [3, 0, 5, 1, 0, 2],
            "n_hover": [0, 2, 9, 0, 0, 0],
            "n_gates": [10, 10, 10, 10, 10, 10],
            "n_velocity_valid": [5, 0, 0, 10, 0, 2],
            "max_refl_moving": [12.0, np.nan, 40.0, 4.0, np.nan, 8.0],
        }
    )
    rates = detect.flight_rates(sweeps)
    assert rates["sweeps_during"] == 2
    assert rates["hits_strict_during"] == 1
    assert rates["rate_strict_during"] == 0.5
    assert rates["rate_loose_prepost"] == 0.5
    assert rates["rate_strict_prepost"] == 0.0
    assert rates["rate_strict_ctrlday"] == 1.0
    assert rates["rate_hover_during"] == 0.5  # the sweep without velocity does not count
    assert rates["rate_hover_prepost"] == 0.0
    assert rates["velocity_coverage_during"] == 0.25
    assert rates["mean_peak_dbz_during"] == 12.0
    assert rates["mean_peak_dbz_prepost"] == 4.0


def test_flight_rates_empty():
    rates = detect.flight_rates(pd.DataFrame())
    assert rates["sweeps_during"] == 0
    assert np.isnan(rates["rate_strict_during"])


def test_flight_geometry_places_the_city_low_in_the_beam():
    downtown = [np.array([[-90.07, 29.95], [-90.06, 29.955]])]
    khdc = detect.flight_geometry(config.KHDC, downtown)
    tmsy = detect.flight_geometry(config.TMSY, downtown)
    assert khdc["range_km"] == pytest.approx(71, abs=1.5)
    assert tmsy["range_km"] == pytest.approx(30.5, abs=1.5)
    for geo in (khdc, tmsy):
        assert geo["beam_bottom_m"] < geo["beam_centre_m"]
        assert geo["prior_dbz_centre"] - geo["prior_dbz_lower_edge"] == pytest.approx(
            6.02, abs=0.01
        )
        assert geo["prior_dbz_at_60m"] < geo["prior_dbz_at_120m"] < geo["prior_dbz_centre"]


def _intervals(*spans):
    return pd.DataFrame(
        {
            "flight_id": [f"f{i}" for i in range(len(spans))],
            "start": [pd.Timestamp(a, tz="UTC") for a, _ in spans],
            "end": [pd.Timestamp(b, tz="UTC") for _, b in spans],
        }
    )


def test_control_windows_skip_days_with_logged_flights():
    takeoff = datetime(2026, 6, 10, 20, 0, tzinfo=UTC)
    landing = datetime(2026, 6, 10, 20, 20, tzinfo=UTC)
    intervals = _intervals(
        ("2026-06-10 20:00", "2026-06-10 20:20"),
        ("2026-06-11 15:00", "2026-06-11 15:10"),  # the day after has a flight
        ("2026-06-09 02:00", "2026-06-09 02:10"),  # 8 June local evening
    )
    horizon = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 11, 28, tzinfo=UTC))
    windows = radar.control_windows("f0", takeoff, landing, intervals, horizon)
    assert [w.shift_days for w in windows] == [-1, 2, 3]
    assert windows[0].window_id == "ctrl_2026-06-09"
    assert windows[0].start == datetime(2026, 6, 9, 20, 0, tzinfo=UTC)
    assert windows[0].end - windows[0].start == landing - takeoff


def test_control_windows_stay_inside_the_log():
    takeoff = datetime(2026, 11, 27, 20, 0, tzinfo=UTC)
    landing = datetime(2026, 11, 27, 20, 20, tzinfo=UTC)
    intervals = _intervals(("2026-11-27 20:00", "2026-11-27 20:20"))
    horizon = (datetime(2026, 11, 20, tzinfo=UTC), datetime(2026, 11, 28, 23, 0, tzinfo=UTC))
    windows = radar.control_windows("f0", takeoff, landing, intervals, horizon)
    assert [w.shift_days for w in windows] == [1, -1, -2]


def test_wet_windows_prefers_khdc_and_falls_back_to_tmsy():
    plan = pd.DataFrame(
        {
            "flight_id": ["a", "a", "b", "c"],
            "window_id": ["flight"] * 4,
            "site": ["KHDC", "TMSY", "TMSY", "KHDC"],
            "key": ["x/K1", "x/T1", "x/T2", "x/K3"],
        }
    )
    volumes = pd.DataFrame(
        {
            "site": ["KHDC", "TMSY", "TMSY", "KHDC"],
            "volume": ["K1", "T1", "T2", "K3"],
            "precip_fraction": [0.0, 0.5, 0.5, np.nan],
        }
    )
    wet = detect.wet_windows(plan, volumes).set_index("flight_id")
    assert wet.loc["a", "wet"] is False or not wet.loc["a", "wet"]
    assert wet.loc["a", "precip_radar"] == "KHDC"
    assert wet.loc["b", "wet"]
    assert wet.loc["b", "precip_radar"] == "TMSY"
    assert wet.loc["c", "wet"] is None


def test_pad_stack_pads_with_fill():
    stacked = extract.pad_stack([np.ones((2, 3)), np.ones((1, 4))], np.nan, np.float32)
    assert stacked.shape == (2, 2, 4)
    assert np.isnan(stacked[0, 0, 3])
    assert np.isnan(stacked[1, 1, 0])
    assert np.nansum(stacked) == 10


def test_make_footprint_centre_azimuth():
    parts = [np.array([[-90.07, 29.95], [-90.06, 29.95]])]
    footprint = extract.make_footprint(config.TMSY, "x", parts)
    assert footprint.centre_azimuth == pytest.approx(87.7, abs=1.0)
    assert footprint.ground.size == footprint.azimuth.size == footprint.alignment.size
    assert footprint.ground.size >= 20  # ~965 m densified at 50 m
    assert np.all(footprint.alignment > 0.95)  # east-west leg seen from due west
