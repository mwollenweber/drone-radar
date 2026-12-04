"""Tests for the evaluation that allows for flights the log does not list."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from droneradar import config, echoes, model, tracking, unlogged

LAT, LON = 29.95, -90.07
FAR_LAT = LAT + 0.05  # about 5.5 km north: well outside the match distance
DAY = 86_400.0
WINDOW_S = config.CLUSTER_WINDOW_MIN * 60.0
NO_HITS = tracking.SweepHits(0.0, 0.3, np.empty(0), np.empty(0), np.empty(0), np.empty(0))


def _dataset(days=6):
    """One 20 minute flight a day at the same hour: even days at one place, odd at another."""
    takeoff = 3600.0 + DAY * np.arange(days)
    ids = [f"f{i}" for i in range(days)]
    table = pd.DataFrame(
        {
            "flight_id": ids,
            "takeoff": takeoff,
            "landing": takeoff + 1200.0,
            "date": [date(2026, 1, 1 + i) for i in range(days)],
            "train": [False] * days,
        }
    )
    paths = {
        name: (np.array([LAT if i % 2 == 0 else FAR_LAT] * 2), np.array([LON, LON + 0.001]))
        for i, name in enumerate(ids)
    }
    others = (np.array(ids), takeoff, takeoff + 1200.0)
    return model.Dataset(table, paths, others, [], np.empty(0), (np.array([LAT]), np.array([LON])))


def _alerts(rows):
    return pd.DataFrame(rows, columns=["time", "lat", "lon"])


def _hits(moment, lats, lons):
    count = len(lats)
    return tracking.SweepHits(
        moment, 0.3, np.array(lats, float), np.array(lons, float), np.zeros(count), np.ones(count)
    )


def _watch(times, hits, alerts=(), armed=None):
    times = np.asarray(times, dtype=float)
    return echoes.Watch(
        "TMSY",
        times,
        np.ones(times.size, bool) if armed is None else np.asarray(armed, bool),
        list(hits),
        list(hits),
        list(alerts),
        [0] * len(alerts),
        (np.array([LAT]), np.array([LON])),
    )


def test_binomial_interval_is_exact_at_the_edges():
    low, high = unlogged.binomial_interval(0, 10)
    assert low == 0.0
    assert high == pytest.approx(1 - 0.025 ** (1 / 10))
    assert unlogged.binomial_interval(10, 10)[1] == 1.0
    assert unlogged.binomial_interval(0, 0) == [0.0, 1.0]
    low, high = unlogged.binomial_interval(5, 10)
    assert low == pytest.approx(1 - high)


def test_attributable_rate_removes_what_the_background_explains():
    assert unlogged.attributable_rate(0.5, 0.25) == pytest.approx(1 / 3)
    assert unlogged.attributable_rate(0.2, 0.2) == 0.0
    assert unlogged.attributable_rate(0.1, 0.2) < 0.0
    assert np.isnan(unlogged.attributable_rate(1.0, 1.0))


def test_attributable_summary_pools_flights_and_brackets_the_estimate():
    table = pd.DataFrame(
        {
            "model_hit_during": [2.0, 1.0, 0.0, 3.0],
            "sweeps_during": [10.0, 10.0, 10.0, 0.0],
            "model_hit_control": [2.0, 2.0, 2.0, 1.0],
            "sweeps_control": [20.0, 20.0, 20.0, 5.0],
        }
    )
    record = unlogged.attributable_summary(table, "model_hit")
    assert record["flights"] == 3  # the flight with no airborne sweep is left out
    assert record["rate_during"] == pytest.approx(0.1)
    assert record["rate_control"] == pytest.approx(0.1)
    assert record["attributable_rate"] == pytest.approx(0.0)
    low, high = record["attributable_rate_ci95"]
    assert low <= 0.0 <= high
    assert unlogged.attributable_summary(table.iloc[3:], "model_hit") == {"flights": 0}


def test_auc_given_share_inverts_the_mixture():
    true_auc, share = 0.8, 0.4
    observed = (1 - share) * true_auc + share / 2
    assert unlogged.auc_given_share(observed, share) == pytest.approx(true_auc)
    assert unlogged.auc_given_share(0.53, 0.0) == pytest.approx(0.53)
    assert unlogged.auc_given_share(0.9, 0.5) == 1.0  # capped
    assert np.isnan(unlogged.auc_given_share(0.5, 1.0))


def test_share_ceiling_follows_from_an_auc_no_greater_than_one():
    assert unlogged.share_ceiling(0.87) == pytest.approx(0.26)
    assert unlogged.share_ceiling(1.0) == 0.0
    assert unlogged.share_ceiling(0.4) == 1.0
    # A share at the ceiling is the one that makes the true AUC exactly 1.
    assert unlogged.auc_given_share(0.87, unlogged.share_ceiling(0.87)) == pytest.approx(1.0)


def test_ratio_given_share_grows_with_the_share():
    assert unlogged.ratio_given_share(0.2, 0.1, 0.0) == pytest.approx(2.0)
    assert unlogged.ratio_given_share(0.2, 0.1, 0.25) == pytest.approx(0.2 / (0.05 / 0.75))
    assert unlogged.ratio_given_share(0.2, 0.1, 0.5) == float("inf")
    assert np.isnan(unlogged.ratio_given_share(0.2, 0.1, 1.0))


def test_path_bounds_restates_one_radar():
    record = {
        "test_auc": 0.53,
        "test_auc_ci95": [0.50, 0.56],
        "test_model_hit": {"rate_during": 0.11, "rate_control": 0.09},
    }
    flights = pd.DataFrame(
        {
            "model_hit_during": [1.0, 1.0],
            "sweeps_during": [10.0, 10.0],
            "model_hit_control": [1.0, 2.0],
            "sweeps_control": [20.0, 20.0],
        }
    )
    bounds = unlogged.path_bounds(record, flights, {"10": {"test_auc": 0.87}})
    assert bounds["by_unlabelled_share"]["0"]["auc"] == pytest.approx(0.53)
    assert bounds["by_unlabelled_share"]["0.5"]["auc"] == pytest.approx(0.56)
    strength = bounds["by_target_strength_dbz"]["10"]
    assert strength["share_ceiling"] == pytest.approx(0.26)
    assert strength["auc_at_ceiling"] == pytest.approx((0.53 - 0.13) / 0.74)
    assert bounds["model"]["flights"] == 2


def test_attribute_sorts_alerts_by_what_a_logged_flight_could_explain():
    data = _dataset()
    pathless = pd.DataFrame(
        {
            "flight_id": ["p"],
            "start": [50_000.0],
            "end": [51_000.0],
            "latitude": [FAR_LAT],
            "longitude": [LON],
        }
    )
    alerts = _alerts(
        [
            (4000.0, LAT, LON),  # at f0's path while it is up
            (4800.0 + 300.0, LAT, LON),  # at f0's path five minutes after landing
            (4000.0, LAT + 0.02, LON),  # f0 is up, but 2 km away
            (50_500.0, FAR_LAT, LON + 0.002),  # by the launch point of a flight with no path
            (4800.0 + WINDOW_S + 600.0, LAT, LON),  # at f0's path in its control hour
        ]
    )
    out = unlogged.attribute(alerts, data, pathless)
    assert list(out["attribution"]) == [
        unlogged.LOGGED,
        unlogged.LOGGED,
        unlogged.UNATTRIBUTED,
        unlogged.LOGGED_NO_PATH,
        unlogged.UNATTRIBUTED,
    ]
    assert list(out["relation"]) == ["airborne", "just after", "", "airborne", ""]
    assert list(out["flight_id"]) == ["f0", "f0", "", "p", ""]
    assert list(out["control_flight_id"]) == ["", "", "", "", "f0"]
    assert out["flight_distance_m"].iloc[0] == pytest.approx(0.0, abs=1.0)


def test_flights_without_path_keeps_a_launch_point_where_the_log_has_one():
    data = _dataset(2)
    data.others = (
        np.array(["f0", "f1", "x", "y"]),
        np.array([0.0, 1.0, 2.0, 3.0]),
        np.array([10.0, 11.0, 12.0, 13.0]),
    )
    socrata = pd.DataFrame({"flight_id": ["x"], "latitude": [LAT], "longitude": [LON]})
    table = unlogged.flights_without_path(data, socrata)
    assert list(table["flight_id"]) == ["x", "y"]
    assert table["latitude"].notna().tolist() == [True, False]


def test_exposure_counts_armed_sweeps_in_the_flight_window_and_the_control_hour():
    data = _dataset(1)
    times = np.arange(0.0, 9000.0, 300.0)
    armed = times >= 1500.0
    table = unlogged.exposure(_watch(times, [NO_HITS] * times.size, armed=armed), data)
    row = table.iloc[0]
    # Airborne 3600 to 4800 plus one cluster window after landing.
    own = armed & (times >= 3600.0) & (times <= 4800.0 + WINDOW_S)
    before = armed & (times >= 0.0) & (times < 3600.0)
    after = (times > 4800.0 + WINDOW_S) & (times <= 4800.0 + 3600.0)
    assert row["sweeps_flight"] == own.sum()
    assert row["sweeps_control"] == before.sum() + after.sum()


def test_exposure_test_weighs_alerts_by_each_flights_armed_sweeps():
    planted = pd.DataFrame(
        {
            "alerts_flight": [3, 0],
            "alerts_control": [0, 0],
            "sweeps_flight": [10, 10],
            "sweeps_control": [40, 40],
        }
    )
    result = unlogged.exposure_test(planted)
    assert result["alerts_in_flight_window"] == 3
    assert result["expected_in_flight_window"] == pytest.approx(0.6)
    assert result["p_greater"] == pytest.approx(0.2**3)
    spread = pd.DataFrame(
        {
            "alerts_flight": [1, 0, 2],
            "alerts_control": [3, 4, 0],
            "sweeps_flight": [10, 10, 5],
            "sweeps_control": [30, 30, 0],
        }
    )
    result = unlogged.exposure_test(spread)
    assert result["alerts_in_flight_window"] == 1
    assert result["alerts_in_control_hour"] == 7
    assert result["alerts_left_out_no_exposure"] == 2  # no control sweeps to compare with
    assert result["p_greater"] > 0.5


def test_placebo_test_finds_alerts_that_follow_their_own_days_flight():
    data = _dataset(6)
    takeoff = data.flights["takeoff"].to_numpy()
    # Every alert is at the path of the flight that is up that day.
    planted = _alerts([(takeoff[i] + 600.0, LAT if i % 2 == 0 else FAR_LAT, LON) for i in range(6)])
    result = unlogged.placebo_test(planted, data)
    assert result["alerts_while_a_flight_was_up"] == 6
    assert result["of_those_at_its_path"] == 6
    assert 0.0 < result["moved_share"] < 1.0  # other days' flights are sometimes at the same place
    assert result["p_greater"] < 0.05
    # Every alert is at the one place, whichever flight is up: no better than other days.
    fixed = _alerts([(takeoff[i] + 600.0, LAT, LON) for i in range(6)])
    result = unlogged.placebo_test(fixed, data)
    assert result["of_those_at_its_path"] == 3
    assert result["p_greater"] > 0.3
    # Alerts with no flight up at all cannot inform the test.
    idle = _alerts([(takeoff[0] + 40_000.0, LAT, LON)])
    result = unlogged.placebo_test(idle, data)
    assert result["alerts_while_a_flight_was_up"] == 0
    assert np.isnan(result["p_greater"])


def test_coincidence_sees_objects_both_radars_hold_and_ignores_unrelated_hits():
    rng = np.random.default_rng(1)
    times = np.arange(0.0, 6 * 3600.0, 300.0)
    # A new spot on every sweep, somewhere within a few hundred metres of the common view.
    lats = LAT + rng.uniform(-0.003, 0.003, times.size)
    lons = LON + rng.uniform(-0.003, 0.003, times.size)
    first = _watch(times, [_hits(t, [a], [o]) for t, a, o in zip(times, lats, lons, strict=True)])
    # The second radar sees the same spot a minute later, and one stray hit 3 km away.
    shared = _watch(
        times + 60.0,
        [
            _hits(t + 60.0, [a, LAT + 0.03], [o, LON])
            for t, a, o in zip(times, lats, lons, strict=True)
        ],
    )
    result = echoes.coincidence(first, shared, "hits")
    assert result["hits_in_common_view"] == times.size
    assert result["confirmed_share"] == 1.0
    stray = _watch(times + 60.0, [_hits(t + 60.0, [LAT + 0.03], [LON]) for t in times])
    result = echoes.coincidence(first, stray, "hits")
    assert result["confirmed"] == 0
    assert echoes.coincidence(first, _watch([], []), "hits") == {"hits_in_common_view": 0}


def test_coincidence_treats_echo_that_is_always_there_as_chance():
    times = np.arange(0.0, 6 * 3600.0, 300.0)
    first = _watch(times, [_hits(t, [LAT], [LON]) for t in times])
    second = _watch(times + 60.0, [_hits(t + 60.0, [LAT], [LON]) for t in times])
    result = echoes.coincidence(first, second, "hits")
    assert result["confirmed_share"] == 1.0
    assert result["confirmed_share_shifted"] == 1.0
    assert result["ratio"] == pytest.approx(1.0)


def test_coincidence_can_leave_out_crowded_sweeps():
    times = np.arange(0.0, 4 * 3600.0, 300.0)
    crowd = config.CROWDED_SKY_HITS + 1
    busy = [_hits(t, [LAT] * crowd, [LON] * crowd) for t in times]
    second = _watch(times, [_hits(t, [LAT], [LON]) for t in times])
    assert echoes.coincidence(_watch(times, busy), second, "hits")["hits_in_common_view"] > 0
    assert echoes.coincidence(_watch(times, busy), second, "hits", True) == {
        "hits_in_common_view": 0
    }


def test_motion_sorts_alerts_by_whether_movement_matches_doppler():
    alerts = pd.DataFrame(
        {
            "doppler_m_s": [2.0, 8.0, 0.5, np.nan],
            "radial_speed_m_s": [2.0, 8.0, 6.0, 5.0],
            "range_rate_m_s": [1.5, 0.2, 0.1, np.nan],
        }
    )
    assert list(echoes.motion(alerts)) == [
        "steady course",  # moves the way its Doppler velocity says
        "stream",  # every hit goes one way, yet the echo stays put
        "back and forth",  # hits go both ways
        "back and forth",  # nothing known: not called a steady course
    ]
    record = echoes.kinematics(alerts)
    assert record["alerts"] == 3
    assert record["share_hits_all_one_way"] == pytest.approx(2 / 3)
    assert record["share_one_way_and_matching"] == pytest.approx(1 / 3)
    assert echoes.kinematics(alerts.iloc[3:]) == {"alerts": 0}


def test_alert_table_gives_range_rate_the_sign_doppler_uses():
    # TMSY is west of the city, so a track heading east is moving away from it.
    away = tracking.Cluster(
        1000.0, LAT, LON, 3, 4, 5.0, 3.0, radial_velocity=3.0, track_speed=3.0, track_heading=90.0
    )
    toward = tracking.Cluster(
        1000.0, LAT, LON, 3, 4, 5.0, 3.0, radial_velocity=-3.0, track_speed=3.0, track_heading=270.0
    )
    watched = _watch([1000.0], [_hits(1000.0, [LAT, LAT], [LON, LON])], [away, toward])
    table = echoes.alert_table(watched, {date(1970, 1, 1)})
    assert table["range_rate_m_s"].iloc[0] == pytest.approx(3.0, abs=0.1)
    assert table["range_rate_m_s"].iloc[1] == pytest.approx(-3.0, abs=0.1)
    assert list(echoes.motion(table)) == ["steady course", "steady course"]
    assert list(table["sky_hits"]) == [2, 2]
    assert not table["held_out"].any() or table["local_date"].iloc[0] != date(1970, 1, 1)


def test_armed_hours_leaves_out_long_gaps_and_unarmed_sweeps():
    times = np.array([0.0, 600.0, 1200.0, 1200.0 + config.TRACKER_RESET_GAP_S + 1.0, 9000.0])
    watched = _watch(times, [NO_HITS] * 5, armed=[True, True, True, True, False])
    assert watched.armed_hours() == pytest.approx(1200.0 / 3600.0)
    keep = np.array([True, True, False, True, True])
    assert watched.armed_hours(keep) == pytest.approx(600.0 / 3600.0)


def test_rates_by_divides_alerts_by_the_hours_armed_in_each_part_of_the_day():
    # 2026-01-01 12:00 to 16:00 UTC is 06:00 to 10:00 local: all "morning".
    start = pd.Timestamp("2026-01-01T12:00:00Z").timestamp()
    times = start + np.arange(0.0, 4 * 3600.0 + 1.0, 600.0)
    watched = _watch(times, [NO_HITS] * times.size)
    alerts = pd.DataFrame({"local_hour": [6, 7, 8], "month": [1, 1, 1]})
    record = echoes.rates_by(alerts, [watched], "day_part")
    assert list(record["groups"]) == ["morning"]
    assert record["groups"]["morning"]["alerts"] == 3
    assert record["groups"]["morning"]["per_hour"] == pytest.approx(0.75)
    assert np.isnan(record["p_same_rate"])  # one group: nothing to compare


def test_hot_spots_lists_the_places_alerts_return_to():
    alerts = pd.DataFrame(
        {
            "lat": [LAT, LAT + 0.0001, LAT, FAR_LAT],
            "lon": [LON, LON, LON + 0.0001, LON],
            "local_date": ["a", "b", "b", "c"],
            "site": ["KHDC", "TMSY", "TMSY", "KHDC"],
        }
    )
    record = echoes.hot_spots(alerts, top=1)
    assert record["cells_with_an_alert"] == 2
    assert record["cells"][0]["alerts"] == 3
    assert record["cells"][0]["days"] == 2
    assert record["cells"][0]["radars"] == "KHDC/TMSY"
    assert record["share_in_listed_cells"] == pytest.approx(0.75)
    assert echoes.hot_spots(alerts.iloc[:0])["cells"] == []


def test_by_date_ties_alert_rate_to_how_much_of_the_sky_is_lit():
    start = pd.Timestamp("2026-01-01T18:00:00Z").timestamp()
    times, hits, dates = [], [], []
    for day in range(6):
        for step in range(7):
            moment = start + day * DAY + step * 600.0
            times.append(moment)
            hits.append(_hits(moment, [LAT] * (day * 5), [LON] * (day * 5)))
        dates.extend([date(2026, 1, 1 + day)] * (day * 2))  # more alerts on brighter days
    record = echoes.by_date(pd.DataFrame({"local_date": dates}), _watch(times, hits))
    assert record["dates"] == 6
    assert record["dates_with_an_alert"] == 5
    assert record["rate_vs_lit_gates_spearman"] == pytest.approx(1.0)
    assert record["share_on_busiest_tenth_of_dates"] == pytest.approx(10 / 30)


def test_implied_flights_uses_the_top_of_the_recall_interval():
    record = unlogged.implied_flights(unattributed=300, found=3, scorable=600, hours=500.0)
    assert record["recall"] == pytest.approx(0.005)
    high = record["recall_ci95"][1]
    assert record["fewest_flights_needed"] == pytest.approx(300 / high)
    assert record["fewest_flights_needed_per_armed_hour"] == pytest.approx(300 / high / 500.0)


def test_a_replay_with_no_alert_still_gives_every_summary():
    data = _dataset(2)
    watched = _watch(np.arange(0.0, 9000.0, 300.0), [NO_HITS] * 30)
    raised = echoes.alert_table(watched, set())
    assert list(raised.columns) == list(echoes.ALERT_COLUMNS)
    pathless = unlogged.flights_without_path(
        data, pd.DataFrame(columns=["flight_id", "latitude", "longitude"])
    )
    alerts = unlogged.label_alerts(raised, data, pathless)
    assert alerts.empty
    assert {"attribution", "control_flight_id", "clear_sky", "motion"} <= set(alerts.columns)
    unattributed = alerts[alerts["attribution"] == unlogged.UNATTRIBUTED]
    watches = {"TMSY": watched}
    assert (
        unlogged.association(alerts[alerts["held_out"].astype(bool)], watches, data)["flights"] == 2
    )
    assert unlogged.candidates(unattributed, ["TMSY"])["under_clear_sky"] == 0
    assert unlogged.describe(unattributed, [watched], data)["alerts"] == 0
    assert unlogged.radar_record(watched, alerts, data)["alerts"] == 0


def test_alert_table_columns_match_its_rows():
    alert = tracking.Cluster(
        3600.0, LAT, LON, 3, 4, 10.0, 3.0, radial_velocity=3.0, track_speed=2.0, track_heading=0.0
    )
    table = echoes.alert_table(_watch([3600.0], [NO_HITS], [alert]), set())
    assert list(table.columns) == list(echoes.ALERT_COLUMNS)
    assert table.notna().all(axis=None)


def test_placebo_test_moves_alerts_by_local_days_across_a_clock_change(monkeypatch):
    # US clocks went back on 2026-11-01. The flight is at 14:00 local on 2026-11-02;
    # the alert is at its path at 14:10 local three days earlier, under daylight time.
    local = pd.Timestamp("2026-11-02 14:00", tz="America/Chicago")
    takeoff = local.timestamp()
    table = pd.DataFrame(
        {
            "flight_id": ["f"],
            "takeoff": [takeoff],
            "landing": [takeoff + 1200.0],
            "date": [local.date()],
            "train": [False],
        }
    )
    data = model.Dataset(
        table,
        {"f": (np.array([LAT, LAT]), np.array([LON, LON + 0.001]))},
        (np.array(["f"]), np.array([takeoff]), np.array([takeoff + 1200.0])),
        [],
        np.empty(0),
        (np.array([LAT]), np.array([LON])),
    )
    earlier = pd.Timestamp("2026-10-30 14:10", tz="America/Chicago").timestamp()
    monkeypatch.setattr(config, "PLACEBO_DAY_SHIFTS", (3,))
    result = unlogged.placebo_test(_alerts([(earlier, LAT, LON)]), data)
    assert result["moved_alerts_while_a_flight_was_up"] == 1
    assert result["moved_of_those_at_its_path"] == 1


def test_json_safe_turns_infinity_and_nan_into_null():
    found = unlogged.json_safe(
        {"ratio": float("inf"), "auc": [np.float64("nan"), 0.5], "n": 3, "pair": (1.0, -np.inf)}
    )
    assert found == {"ratio": None, "auc": [None, 0.5], "n": 3, "pair": [1.0, None]}


def test_load_sensitivity_skips_a_file_older_than_the_model(tmp_path):
    assert not unlogged.load_sensitivity(tmp_path, "2026-12-03T17:57:59Z")
    record = {"generated_utc": "2026-12-03T18:04:03Z", "radars": {"KHDC": {"-10": {}}}}
    (tmp_path / unlogged.SENSITIVITY_FILE).write_text(json.dumps(record), encoding="utf-8")
    assert unlogged.load_sensitivity(tmp_path, "2026-12-03T17:57:59Z") == record["radars"]
    assert unlogged.load_sensitivity(tmp_path, "2026-12-04T00:00:00Z") == {}


def test_run_asks_for_the_model_step_when_the_per_flight_table_is_missing(tmp_path):
    (tmp_path / unlogged.MODEL_FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="model_flights.csv not found"):
        unlogged.run(tmp_path, tmp_path)
