"""What the radar shows where no flight is logged.

The flight log lists NOPD's own flights. It says nothing about anyone else's
drone, a helicopter, a light aircraft or a large bird, and its two copies
disagree about which NOPD flights exist. An echo with no logged flight under
it is therefore unlabelled, not empty: it may be a flight nobody gave us a
record of. This module redoes the parts of the evaluation that treated such
echoes as false alarms.

Reading the data as positive and unlabelled changes three things:

* A rate measured where no flight is logged is an upper bound on the
  false-alarm rate, so every likelihood ratio and AUC built on it is a lower
  bound. How far it can move depends on what share of the unlabelled sweeps
  hold a real object, and the synthetic-target check puts a ceiling on that
  share.
* The share of logged flights the detector finds does not depend on the
  unlabelled data at all. Whether those finds are more than coincidence is
  tested two ways: against the same path in the hour either side, and against
  the flights of other days at the same time of day.
* An alert with no logged flight under it is a candidate, not an error. The
  candidates are described (when, where, how strong, how fast) and checked
  against the other radar, which is the one test of "object or artefact" that
  needs no flight log.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

from droneradar import config, geometry
from droneradar.echoes import Watch, alert_table, coincidence, describe, motion, watch
from droneradar.flights import load_frame
from droneradar.model import FLIGHTS_FILE, MODEL_FILE, Dataset, load_dataset
from droneradar.replay import cached_scans, model_split, wet_times
from droneradar.timeutil import iso_utc, shift_local_days

log = logging.getLogger(__name__)

UNLOGGED_FILE = "unlogged.json"
ALERTS_FILE = "unlogged_alerts.csv"
SENSITIVITY_FILE = "model_sensitivity.json"

LOGGED = "logged flight"
LOGGED_NO_PATH = "logged flight, no path"
UNATTRIBUTED = "no logged flight"


def json_safe(value: Any) -> Any:
    """Replace infinite and NaN numbers with None, so the output is strict JSON.

    ``json.dumps`` writes them as ``Infinity`` and ``NaN``, which most JSON
    readers refuse.

    Args:
        value: Nested dicts, lists and tuples of plain values.

    Returns:
        The same structure with every non-finite float as None.
    """
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(item) for item in value]
    if isinstance(value, float | np.floating):
        return float(value) if np.isfinite(value) else None
    return value


def load_sensitivity(results_dir: Path, model_generated: str | None) -> dict[str, Any]:
    """Read the ``sensitivity`` step's output if it is at least as new as the model file.

    The share ceilings are worked out from it, so a file left from an earlier
    model (another ceiling, other flights) would set them from the wrong run.

    Args:
        results_dir: Directory that may hold the sensitivity file.
        model_generated: The model file's ``generated_utc``.

    Returns:
        Its ``radars`` entry; empty if the file is missing, has no time, or is
        older than the model file.
    """
    path = results_dir / SENSITIVITY_FILE
    if not path.exists():
        return {}
    found = json.loads(path.read_text(encoding="utf-8"))
    made = found.get("generated_utc")
    if model_generated and (not made or made < model_generated):
        log.warning(
            "%s (%s) is older than the model file (%s); share ceilings left out. "
            "Run `drone-radar sensitivity` again.",
            path,
            made,
            model_generated,
        )
        return {}
    return found.get("radars", {})


# --- Bounds that follow from unlabelled data ------------------------------------
def binomial_interval(hits: int, total: int, level: float = 0.95) -> list[float]:
    """Exact (Clopper-Pearson) interval for a proportion.

    Args:
        hits: Successes.
        total: Trials.
        level: Coverage.

    Returns:
        Lower and upper ends; ``[0, 1]`` with no trials.
    """
    if total <= 0:
        return [0.0, 1.0]
    tail = (1.0 - level) / 2.0
    low = 0.0 if hits <= 0 else float(stats.beta.ppf(tail, hits, total - hits + 1))
    high = 1.0 if hits >= total else float(stats.beta.ppf(1.0 - tail, hits + 1, total - hits))
    return [low, high]


def attributable_rate(rate_during: float, rate_control: float) -> float:
    """Share of sweeps on which the logged drone itself produced the detection.

    A sweep taken while a drone is logged can hold a detection for two
    reasons: whatever also produces detections when no drone is logged, or
    the drone. If the first is equally common in both periods, the drone's
    own detection probability is ``(d - c) / (1 - c)``. Nothing in this
    depends on what the background is: noise, birds or someone else's drone.

    Args:
        rate_during: Detection rate while a drone was logged airborne.
        rate_control: Detection rate at the same gates with none logged.

    Returns:
        The attributable rate; negative when the control rate is the higher,
        NaN when the control rate is 1.
    """
    if rate_control >= 1.0:
        return float("nan")
    return float((rate_during - rate_control) / (1.0 - rate_control))


def attributable_summary(table: pd.DataFrame, prefix: str) -> dict[str, Any]:
    """Estimate the logged drone's own detection rate with an interval.

    Args:
        table: One row per flight with ``{prefix}_during``, ``sweeps_during``,
            ``{prefix}_control`` and ``sweeps_control``.
        prefix: Which detection's counts to use.

    Returns:
        Pooled rates, the attributable rate, and its 95% interval from
        resampling flights.
    """
    usable = table[(table["sweeps_during"] > 0) & (table["sweeps_control"] > 0)]
    columns = [f"{prefix}_during", "sweeps_during", f"{prefix}_control", "sweeps_control"]
    counts = usable[columns].to_numpy(dtype=float)
    if counts.size == 0:
        return {"flights": 0}
    rng = np.random.default_rng(config.PERMUTATION_SEED)
    draws = []
    for _ in range(config.BACKTEST_BOOTSTRAP):
        total = counts[rng.integers(0, len(counts), len(counts))].sum(axis=0)
        draws.append(attributable_rate(total[0] / total[1], total[2] / total[3]))
    total = counts.sum(axis=0)
    return {
        "flights": len(usable),
        "rate_during": float(total[0] / total[1]),
        "rate_control": float(total[2] / total[3]),
        "attributable_rate": attributable_rate(total[0] / total[1], total[2] / total[3]),
        "attributable_rate_ci95": [float(v) for v in np.nanpercentile(draws, [2.5, 97.5])],
    }


def auc_given_share(observed: float, share: float) -> float:
    """AUC against truly empty sweeps, given how many unlabelled ones are not.

    If a share ``a`` of the unlabelled sweeps hold an object that scores like
    a logged drone, the measured AUC is ``(1 - a) * true + a / 2``.

    Args:
        observed: AUC measured against unlabelled sweeps.
        share: Share of unlabelled sweeps that hold such an object.

    Returns:
        The implied AUC against empty sweeps, capped at 1; NaN for a share of 1.
    """
    if share >= 1.0:
        return float("nan")
    return float(min((observed - share / 2.0) / (1.0 - share), 1.0))


def share_ceiling(injected_auc: float) -> float:
    """Largest share of unlabelled sweeps that can hold a target of a known strength.

    The synthetic-target check adds a target to every airborne sweep and
    measures the AUC against the real, unlabelled control sweeps. No AUC
    against empty sweeps can exceed 1, so ``auc <= 1 - a / 2``: if the control
    sweeps were full of such targets the injected ones could not stand out.

    Args:
        injected_auc: Held-out AUC with the synthetic target added.

    Returns:
        The ceiling on the share, between 0 and 1.
    """
    return float(np.clip(2.0 * (1.0 - injected_auc), 0.0, 1.0))


def ratio_given_share(rate_during: float, rate_control: float, share: float) -> float:
    """Likelihood ratio against truly empty sweeps for a given unlabelled share.

    Args:
        rate_during: Detection rate while a drone was logged airborne.
        rate_control: Detection rate with none logged.
        share: Share of unlabelled sweeps holding an object the detector
            finds as often as it finds a logged drone.

    Returns:
        The ratio; infinite when the share alone would account for every
        control detection, NaN for a share of 1. Both are written to
        ``unlogged.json`` as null.
    """
    if share >= 1.0:
        return float("nan")
    empty = (rate_control - share * rate_during) / (1.0 - share)
    return float(rate_during / empty) if empty > 0 else float("inf")


def path_bounds(
    record: dict[str, Any], flights: pd.DataFrame, levels: dict[str, Any]
) -> dict[str, Any]:
    """Restate one radar's path-level result for unlabelled control sweeps.

    Args:
        record: The radar's entry in the model file.
        flights: Its rows of the per-flight count table, held-out flights only.
        levels: Its entry in the sensitivity file: synthetic strength (dBZ, as
            text) mapped to a record with ``test_auc``.

    Returns:
        The drone's own detection rate, the AUC and likelihood ratio for a
        range of unlabelled shares, the ceiling on that share at each
        synthetic strength, and the AUC at that ceiling.
    """
    hit = record["test_model_hit"]
    low, high = record["test_auc_ci95"]
    by_share = {
        f"{share:g}": {
            "auc": auc_given_share(record["test_auc"], share),
            "auc_ci95": [auc_given_share(low, share), auc_given_share(high, share)],
            "likelihood_ratio": ratio_given_share(hit["rate_during"], hit["rate_control"], share),
        }
        for share in config.UNLABELLED_SHARES
    }
    ceilings = {}
    for strength, level in levels.items():
        share = share_ceiling(level["test_auc"])
        ceilings[strength] = {
            "injected_auc": level["test_auc"],
            "share_ceiling": share,
            "auc_at_ceiling": auc_given_share(record["test_auc"], share),
            "auc_upper_at_ceiling": auc_given_share(high, share),
        }
    return {
        "model": attributable_summary(flights, "model_hit"),
        "auc": record["test_auc"],
        "auc_ci95": [low, high],
        "by_unlabelled_share": by_share,
        "by_target_strength_dbz": ceilings,
    }


# --- Which alerts a logged flight could explain -----------------------------------
def path_distance(lat: float, lon: float, path: tuple[np.ndarray, np.ndarray]) -> float:
    """Distance from a point to the nearest point of a densified path, metres."""
    return float(geometry.local_distance_m(lat, lon, path[0], path[1]).min())


def flights_without_path(data: Dataset, socrata: pd.DataFrame) -> pd.DataFrame:
    """List the logged flights that have no path, with a launch point if one is logged.

    Args:
        data: Flights, paths and every logged interval.
        socrata: The cached Socrata log.

    Returns:
        Columns ``flight_id``, ``start``, ``end``, ``latitude`` and
        ``longitude``; the last two are NaN where the log gives no point.
    """
    ids, start, end = data.others
    table = pd.DataFrame({"flight_id": ids, "start": start, "end": end})
    table = table[~table["flight_id"].isin(set(data.paths))]
    points = socrata.drop_duplicates("flight_id")[["flight_id", "latitude", "longitude"]]
    return table.merge(points, on="flight_id", how="left").reset_index(drop=True)


def attribute(alerts: pd.DataFrame, data: Dataset, pathless: pd.DataFrame) -> pd.DataFrame:
    """Say which alerts a logged flight could explain, and which none can.

    An alert is put down to a logged flight when it lies within
    :data:`config.BACKTEST_MATCH_M` of the flight's path while the flight is
    airborne or within one cluster window of landing (an alert needs hits on
    several sweeps, so it can complete after the drone is down). A flight with
    no path is matched by its launch point and :data:`config.KNOWN_SITE_NEAR_M`.

    Args:
        alerts: One row per alert with ``time``, ``lat`` and ``lon``.
        data: Flights and paths.
        pathless: Output of :func:`flights_without_path`.

    Returns:
        The alerts with ``attribution``, ``flight_id``, ``relation``
        (``"airborne"`` or ``"just after"``), ``flight_distance_m``, and, for
        alerts no flight explains, the flight whose control hour and path
        they fall in (``control_flight_id``).
    """
    window = config.CLUSTER_WINDOW_MIN * 60.0
    takeoff = data.flights["takeoff"].to_numpy()
    landing = data.flights["landing"].to_numpy()
    ids = data.flights["flight_id"].to_numpy()
    margin = config.CONTROL_MINUTES * 60.0
    rows = []
    for alert in alerts.itertuples():
        row: dict[str, Any] = {
            "attribution": UNATTRIBUTED,
            "flight_id": "",
            "relation": "",
            "flight_distance_m": np.nan,
            "control_flight_id": "",
        }
        active = np.flatnonzero((takeoff <= alert.time) & (alert.time <= landing + window))
        near = [(path_distance(alert.lat, alert.lon, data.paths[ids[i]]), i) for i in active]
        near = [item for item in near if item[0] <= config.BACKTEST_MATCH_M]
        if near:
            distance, i = min(near)
            row.update(
                attribution=LOGGED,
                flight_id=ids[i],
                relation="airborne" if alert.time <= landing[i] else "just after",
                flight_distance_m=distance,
            )
        else:
            live = pathless[
                (pathless["start"] <= alert.time) & (alert.time <= pathless["end"] + window)
            ].dropna(subset=["latitude"])
            reach = geometry.local_distance_m(
                alert.lat, alert.lon, live["latitude"], live["longitude"]
            )
            if len(live) and reach.min() <= config.KNOWN_SITE_NEAR_M:
                best = int(np.argmin(reach))
                row.update(
                    attribution=LOGGED_NO_PATH,
                    flight_id=live["flight_id"].iloc[best],
                    relation="airborne" if alert.time <= live["end"].iloc[best] else "just after",
                    flight_distance_m=float(reach[best]),
                )
        if row["attribution"] == UNATTRIBUTED:
            around = np.flatnonzero(
                (takeoff - margin <= alert.time) & (alert.time <= landing + margin)
            )
            control = [
                (path_distance(alert.lat, alert.lon, data.paths[ids[i]]), i)
                for i in around
                if data.period(data.flights.iloc[i], alert.time) == "control"
            ]
            control = [item for item in control if item[0] <= config.BACKTEST_MATCH_M]
            if control:
                row["control_flight_id"] = ids[min(control)[1]]
        rows.append(row)
    added = pd.DataFrame(
        rows,
        columns=["attribution", "flight_id", "relation", "flight_distance_m", "control_flight_id"],
    )
    return pd.concat([alerts.reset_index(drop=True), added], axis=1)


def label_alerts(raised: pd.DataFrame, data: Dataset, pathless: pd.DataFrame) -> pd.DataFrame:
    """Attribute the alerts and mark the sky and motion each was raised under.

    Args:
        raised: Alerts from :func:`echoes.alert_table`, every radar together.
        data: Flights and paths.
        pathless: Output of :func:`flights_without_path`.

    Returns:
        :func:`attribute`'s table with ``clear_sky`` and ``motion`` added;
        every column is there even when there is no alert.
    """
    alerts = attribute(raised, data, pathless)
    alerts["clear_sky"] = (alerts["sky_hits"] <= config.CROWDED_SKY_HITS).astype(bool)
    alerts["motion"] = motion(alerts)
    return alerts


def exposure(watched: Watch, data: Dataset) -> pd.DataFrame:
    """Count the armed sweeps each flight offers in its own window and its control hour.

    Args:
        watched: One radar's replay.
        data: Flights and exclusions.

    Returns:
        One row per flight with ``flight_id``, ``sweeps_flight`` (airborne or
        within one cluster window of landing) and ``sweeps_control``.
    """
    window = config.CLUSTER_WINDOW_MIN * 60.0
    margin = config.CONTROL_MINUTES * 60.0
    times = watched.times[watched.armed]
    rows = []
    for flight in data.flights.itertuples():
        lo = np.searchsorted(times, flight.takeoff - margin)
        hi = np.searchsorted(times, flight.landing + margin, side="right")
        near = times[lo:hi]
        own = (near >= flight.takeoff) & (near <= flight.landing + window)
        control = sum(data.period(flight, moment) == "control" for moment in near[~own])
        rows.append(
            {
                "flight_id": flight.flight_id,
                "sweeps_flight": int(own.sum()),
                "sweeps_control": int(control),
            }
        )
    return pd.DataFrame(rows, columns=["flight_id", "sweeps_flight", "sweeps_control"])


def exposure_test(strata: pd.DataFrame) -> dict[str, Any]:
    """Test whether alerts at a path favour the flight over its control hour.

    Under the null hypothesis an alert at a flight's path is as likely on any
    armed sweep, so of a flight's ``n`` alerts the number that fall in its own
    window is binomial with probability equal to that window's share of the
    flight's armed sweeps. The total over flights is compared with the exact
    distribution of the sum.

    Args:
        strata: One row per flight and radar with ``alerts_flight``,
            ``alerts_control``, ``sweeps_flight`` and ``sweeps_control``.

    Returns:
        Alerts in the flights' own windows, the number expected, the one-sided
        p-value, and the alert and sweep totals. Flights with no armed sweep
        in one of the two periods cannot inform the test and are left out.
    """
    used = strata[
        (strata["alerts_flight"] + strata["alerts_control"] > 0)
        & (strata["sweeps_flight"] > 0)
        & (strata["sweeps_control"] > 0)
    ]
    share = used["sweeps_flight"] / (used["sweeps_flight"] + used["sweeps_control"])
    total = (used["alerts_flight"] + used["alerts_control"]).astype(int)
    spread = np.array([1.0])
    for count, chance in zip(total, share, strict=True):
        spread = np.convolve(spread, stats.binom.pmf(np.arange(count + 1), count, chance))
    observed = int(used["alerts_flight"].sum())
    return {
        "flights_with_an_alert_at_their_path": len(used),
        "alerts_in_flight_window": observed,
        "alerts_in_control_hour": int(used["alerts_control"].sum()),
        "expected_in_flight_window": float((total * share).sum()),
        "p_greater": float(spread[observed:].sum()),
        "armed_sweeps_flight_window": int(strata["sweeps_flight"].sum()),
        "armed_sweeps_control_hour": int(strata["sweeps_control"].sum()),
        "alerts_left_out_no_exposure": int(
            (strata["alerts_flight"] + strata["alerts_control"]).sum() - total.sum()
        ),
    }


def placebo_test(alerts: pd.DataFrame, data: Dataset) -> dict[str, Any]:
    """Test alerts against the flights of other days at the same time of day.

    Each alert keeps its place and is moved a whole number of local days
    earlier or later, to the same local wall-clock time, so a shift across a
    daylight-saving change does not move it an hour. If a flight is airborne
    (or just landed) at the moved time, the alert either lies at that
    flight's path or it does not. Alerts that only
    gather near launch sites, or at the hours NOPD flies, lie at the paths of
    other days' flights as often as at their own day's. Flights that are in
    the air together tend to be at one scene; moving whole days keeps that
    pattern, which shuffling paths between flights would break.

    Args:
        alerts: One row per alert with ``time``, ``lat`` and ``lon``.
        data: Flights and paths.

    Returns:
        The alerts raised while a flight was airborne or just landed, how many
        lie at such a flight's path, the same share with the alerts moved to
        other days, and the one-sided binomial p-value for the true share
        being the higher.
    """
    window = config.CLUSTER_WINDOW_MIN * 60.0
    flights = data.flights
    takeoff = flights["takeoff"].to_numpy()[None, :]
    landing = flights["landing"].to_numpy()[None, :] + window
    moment = alerts["time"].to_numpy(dtype=float)[:, None]
    lat, lon = alerts["lat"].to_numpy(dtype=float), alerts["lon"].to_numpy(dtype=float)
    reach = config.BACKTEST_MATCH_M
    pad_lat, pad_lon = reach / 110_850.0, reach / (111_320.0 * np.cos(np.radians(config.CITY_LAT)))
    placed = np.zeros((len(alerts), len(flights)), dtype=bool)
    for j, flight_id in enumerate(flights["flight_id"]):
        path = data.paths[flight_id]
        box = (
            (lat >= path[0].min() - pad_lat)
            & (lat <= path[0].max() + pad_lat)
            & (lon >= path[1].min() - pad_lon)
            & (lon <= path[1].max() + pad_lon)
        )
        for a in np.flatnonzero(box):
            placed[a, j] = path_distance(lat[a], lon[a], path) <= reach

    instants = [datetime.fromtimestamp(value, UTC) for value in moment[:, 0]]

    def tally(days: int) -> tuple[int, int]:
        moved = np.array(
            [shift_local_days(instant, days).timestamp() for instant in instants], dtype=float
        )[:, None]
        timed = (takeoff <= moved) & (moved <= landing)
        return int((timed & placed).any(axis=1).sum()), int(timed.any(axis=1).sum())

    found, during = tally(0)
    moved = np.array(
        [tally(sign * days) for days in config.PLACEBO_DAY_SHIFTS for sign in (-1, 1)]
    ).reshape(-1, 2)
    chance = float(moved[:, 0].sum() / moved[:, 1].sum()) if moved[:, 1].sum() else float("nan")
    return {
        "alerts_while_a_flight_was_up": during,
        "of_those_at_its_path": found,
        "share": found / during if during else float("nan"),
        "moved_alerts_while_a_flight_was_up": int(moved[:, 1].sum()),
        "moved_of_those_at_its_path": int(moved[:, 0].sum()),
        "moved_share": chance,
        "expected_at_path": chance * during if during else float("nan"),
        "p_greater": float(stats.binomtest(found, during, chance, alternative="greater").pvalue)
        if during and 0.0 < chance < 1.0
        else float("nan"),
    }


def implied_flights(unattributed: int, found: int, scorable: int, hours: float) -> dict[str, Any]:
    """How many unlogged flights it would take to explain the unattributed alerts.

    If the alerts with no logged flight were drones like NOPD's, the monitor
    would find them as rarely as it finds NOPD's. Dividing the alerts by that
    recall gives the number of such flights there would have to be.

    Args:
        unattributed: Alerts no logged flight explains.
        found: Logged flights with an alert at their path, airborne or just after.
        scorable: Logged flights with an armed sweep in that window.
        hours: Hours the tracker was armed.

    Returns:
        The recall with its exact 95% interval, and the fewest flights (and
        flights per armed hour) needed, taken at the top of that interval.
    """
    low, high = binomial_interval(found, scorable)
    return {
        "recall": found / scorable if scorable else float("nan"),
        "recall_ci95": [low, high],
        "unattributed_alerts": unattributed,
        "fewest_flights_needed": unattributed / high if high > 0 else float("inf"),
        "fewest_flights_needed_per_armed_hour": unattributed / high / hours
        if high > 0 and hours > 0
        else float("nan"),
        "armed_hours": hours,
    }


def association(alerts: pd.DataFrame, watches: dict[str, Watch], data: Dataset) -> dict[str, Any]:
    """Test whether alerts go with logged flights, for one set of flights.

    Args:
        alerts: Attributed alerts from every radar.
        watches: Each radar's replay.
        data: Flights and paths to test (all, or the held-out ones).

    Returns:
        The flights found, the exposure test and the other-days test.
    """
    wanted = set(data.flights["flight_id"])
    strata = []
    for site_id, watched in watches.items():
        mine = alerts[alerts["site"] == site_id]
        table = exposure(watched, data)
        own = mine.loc[mine["attribution"] == LOGGED, "flight_id"].value_counts()
        control = mine.loc[mine["control_flight_id"] != "", "control_flight_id"].value_counts()
        strata.append(
            table.assign(
                site=site_id,
                alerts_flight=table["flight_id"].map(own).fillna(0).astype(int),
                alerts_control=table["flight_id"].map(control).fillna(0).astype(int),
            )
        )
    table = pd.concat(strata)
    per_flight = table.groupby("flight_id")[["sweeps_flight", "alerts_flight"]].sum()
    return {
        "flights": len(wanted),
        "flights_with_an_armed_sweep_in_their_window": int((per_flight["sweeps_flight"] > 0).sum()),
        "flights_with_an_alert_at_their_path": int((per_flight["alerts_flight"] > 0).sum()),
        "versus_control_hour": exposure_test(table),
        "versus_other_days": placebo_test(alerts, data),
    }


def candidates(unattributed: pd.DataFrame, sites: list[str]) -> dict[str, Any]:
    """Count what is left when every check that needs no flight log has been applied.

    Args:
        unattributed: Alerts no logged flight explains, with ``clear_sky`` and
            ``motion`` set.
        sites: Radar identifiers.

    Returns:
        The alerts raised under a clear sky, sorted by how their echo moved,
        for all radars and for each.
    """
    clear = unattributed[unattributed["clear_sky"]]

    def split(rows: pd.DataFrame) -> dict[str, Any]:
        return {
            "under_clear_sky": len(rows),
            "under_clear_sky_by_motion": rows["motion"].value_counts().to_dict(),
        }

    return {
        "unattributed": len(unattributed),
        **split(clear),
        "by_radar": {site_id: split(clear[clear["site"] == site_id]) for site_id in sites},
    }


def radar_record(watched: Watch, mine: pd.DataFrame, data: Dataset) -> dict[str, Any]:
    """Summarise one radar's alerts.

    Args:
        watched: The radar's replay.
        mine: Its attributed alerts.
        data: Flights and paths.

    Returns:
        Alert counts by attribution, the armed hours and gates watched, how
        many unlogged flights the unattributed alerts would imply, and a
        description of those alerts.
    """
    nobody = mine[mine["attribution"] == UNATTRIBUTED]
    return {
        "alerts": len(mine),
        "armed_hours": round(watched.armed_hours(), 2),
        "gates_in_envelope": int(watched.view[0].size),
        "sweeps": int(watched.times.size),
        "by_attribution": mine["attribution"].value_counts().to_dict(),
        "if_unattributed_were_drones_like_nopds": implied_flights(
            len(nobody),
            mine.loc[mine["attribution"] == LOGGED, "flight_id"].nunique(),
            int((exposure(watched, data)["sweeps_flight"] > 0).sum()),
            watched.armed_hours(),
        ),
        "unattributed": describe(nobody, [watched], data),
    }


def replay_radars(
    data_dir: Path,
    results_dir: Path,
    data: Dataset,
    calibration: dict[str, Any],
    model_generated: str | None = None,
) -> tuple[dict[str, Watch], pd.DataFrame, dict[str, Any], set[str]]:
    """Replay every radar that has a model and cached scans.

    Args:
        data_dir: Cache directory with the scans.
        results_dir: Holds the per-flight table and, if the ``sensitivity``
            step has run, its output.
        data: Flights, paths and exclusions; the wet times are set here.
        calibration: The model file's entry for each radar.
        model_generated: When the model file was written; a sensitivity file
            older than this is not used (:func:`load_sensitivity`).

    Returns:
        Each radar's replay, every alert as one table, each radar's path-level
        bounds, and the flights held out by every radar's model.
    """
    scan_dir = data_dir / "scan"
    cached = cached_scans(scan_dir)
    data.wet_starts = wet_times(cached)
    sensitivity = load_sensitivity(results_dir, model_generated)
    per_flight = pd.read_csv(results_dir / FLIGHTS_FILE, dtype={"flight_id": str})
    watches: dict[str, Watch] = {}
    bounds: dict[str, Any] = {}
    tables = []
    held_out: set[str] | None = None
    for site_id in config.RADARS:
        if site_id not in calibration or not cached.get(site_id, ([], []))[0]:
            continue
        split = model_split(data, calibration[site_id], site_id)
        train_dates = set(split.flights.loc[split.flights["train"], "date"])
        ids = set(split.flights.loc[~split.flights["train"], "flight_id"])
        held_out = ids if held_out is None else held_out & ids
        rows = per_flight[(per_flight["site"] == site_id) & ~per_flight["train"].astype(bool)]
        bounds[site_id] = path_bounds(calibration[site_id], rows, sensitivity.get(site_id, {}))
        watches[site_id] = watch(site_id, calibration[site_id], scan_dir, cached[site_id][0], split)
        tables.append(alert_table(watches[site_id], train_dates))
        log.info("%s: %d alerts replayed", site_id, len(watches[site_id].alerts))
    if not watches:
        raise RuntimeError(f"no cached scans under {scan_dir} for {'/'.join(calibration)}")
    return watches, pd.concat(tables, ignore_index=True), bounds, held_out or set()


def run(data_dir: Path, results_dir: Path) -> None:
    """Redo the evaluation with unlogged flights allowed for, and write it out.

    Args:
        data_dir: Cache directory holding the flights, paths, radar plan and
            the scans cached by the ``model`` step.
        results_dir: Holds the model file, the per-flight table and, if the
            ``sensitivity`` step has run, its output; receives
            ``unlogged.json`` and ``unlogged_alerts.csv``.

    Raises:
        RuntimeError: If there is no model file or per-flight table, or no
            cached scan for any radar it has a model for.
    """
    for needed in (MODEL_FILE, FLIGHTS_FILE):
        if not (results_dir / needed).exists():
            raise RuntimeError(f"{results_dir / needed} not found; run `drone-radar model` first")
    model_path = results_dir / MODEL_FILE
    model_file = json.loads(model_path.read_text(encoding="utf-8"))
    data, _ = load_dataset(data_dir)
    watches, raised, bounds, held_out_ids = replay_radars(
        data_dir, results_dir, data, model_file["radars"], model_file.get("generated_utc")
    )
    pathless = flights_without_path(data, load_frame(data_dir / "flights" / "socrata.csv"))
    alerts = label_alerts(raised, data, pathless)
    held_out = Dataset(
        data.flights[data.flights["flight_id"].isin(held_out_ids)],
        data.paths,
        data.others,
        data.boundary,
        data.wet_starts,
        data.sites,
    )
    unattributed = alerts[alerts["attribution"] == UNATTRIBUTED]
    everyone = list(watches.values())
    output: dict[str, Any] = {
        "generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")),
        "model_generated_utc": model_file.get("generated_utc"),
        "max_altitude_m": config.MAX_ALTITUDE_M,
        "path_level": bounds,
        "logged_flights_without_a_path": {
            "flights": len(pathless),
            "with_a_launch_point": int(pathless["latitude"].notna().sum()),
        },
        "alerts": {
            "total": len(alerts),
            "by_attribution": alerts["attribution"].value_counts().to_dict(),
            "by_relation": alerts.loc[alerts["relation"] != "", "relation"]
            .value_counts()
            .to_dict(),
        },
        "association": {
            "all_flights": association(alerts, watches, data),
            "held_out_flights": association(
                alerts[alerts["held_out"].astype(bool)], watches, held_out
            ),
        },
        "candidates": candidates(unattributed, list(watches)),
        "unattributed": describe(unattributed, everyone, data),
        "unattributed_clear_sky": describe(unattributed[unattributed["clear_sky"]], everyone, data),
        "attributed": describe(alerts[alerts["attribution"] != UNATTRIBUTED], everyone, data),
        "radars": {
            site_id: radar_record(watched, alerts[alerts["site"] == site_id], data)
            for site_id, watched in watches.items()
        },
        "cross_radar": {
            f"{first}_confirmed_by_{second}": {
                "model_hits": coincidence(watches[first], watches[second], "hits"),
                "model_hits_clear_sky": coincidence(watches[first], watches[second], "hits", True),
                "strict_rule_hits": coincidence(watches[first], watches[second], "strict"),
            }
            for first in watches
            for second in watches
            if first != second
        },
    }
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / UNLOGGED_FILE).write_text(
        json.dumps(json_safe(output), indent=2, default=str, allow_nan=False), encoding="utf-8"
    )
    alerts.drop(columns=["time"]).to_csv(results_dir / ALERTS_FILE, index=False)
    found = output["association"]["all_flights"]
    log.info(
        "%d alerts: %d at a logged flight, %d with none; %d of %d flights found; "
        "versus control hour p=%.4f, versus other days p=%.4f",
        len(alerts),
        len(alerts) - len(unattributed),
        len(unattributed),
        found["flights_with_an_alert_at_their_path"],
        found["flights_with_an_armed_sweep_in_their_window"],
        found["versus_control_hour"]["p_greater"],
        found["versus_other_days"]["p_greater"],
    )
