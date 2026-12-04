"""Replay the monitor's alert rule over archived radar and count what it finds.

The live monitor only reads new volumes. This step runs the same trained
model, score threshold and cluster tracker over the scans the ``model`` step
cached, then counts the alerts raised and the logged flights they fall on.

Two things to keep in mind when reading the counts. The model file is used as
it stands, so flights on training days were seen when the model and its
threshold were fitted; the held-out counts are the ones to read. Which days
those are is read from the model file, not worked out again, so a flight log
that has grown since the model was built cannot move a training day into the
held-out counts. And the period around precipitation is left out before
scoring, where the live monitor scores it and withdraws the alerts afterwards.

The hover channel (reflectivity-only gates, added 2026-12-04) is replayed
alongside the model, with its own alert counts under ``hover`` in each radar's
summary and ``hover_`` columns in the per-flight table. It has no threshold to
calibrate, so this replay is the only measure of its alert rate.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from droneradar import config, geometry
from droneradar.grids import hover_gates, stored_precip, sweep_hits
from droneradar.model import (
    MODEL_FILE,
    Dataset,
    Logistic,
    Timeline,
    alert_totals,
    envelope_sweeps,
    load_dataset,
    replay_city,
)
from droneradar.timeutil import iso_utc, nexrad_key_time
from droneradar.tracking import Tracker

log = logging.getLogger(__name__)

REPLAY_FILE = "monitor_replay.json"
REPLAY_FLIGHTS_FILE = "monitor_replay_flights.csv"

# Per-flight counts. "sweeps" are armed sweeps in the period, "clusters" the
# sweeps among them with an active cluster at the flight's path, and "alerts"
# the alerts raised at the path. "after" is the cluster window after landing,
# when an alert can still be completed by hits from the flight.
_COUNTS = (
    "sweeps_during",
    "clusters_during",
    "alerts_during",
    "alerts_after",
    "sweeps_control",
    "clusters_control",
    "alerts_control",
)
_HOVER_COUNTS = tuple(f"hover_{name}" for name in _COUNTS)


def cached_volumes(scan_dir: Path, site_id: str) -> tuple[list[str], list[float]]:
    """List one radar's cached scans and the wet volumes among them.

    Args:
        scan_dir: Directory of cached scans, one subdirectory per radar.
        site_id: Radar identifier.

    Returns:
        The volume names, and the start times (Unix seconds) of the volumes
        with precipitation over the city. A scan that cannot be read is left
        out, with a warning.
    """
    names, wet = [], []
    for path in sorted((scan_dir / site_id).glob("*.npz")):
        precip = stored_precip(path, "leaving it out of the replay")
        if precip is None:
            continue
        name = path.name.removesuffix(".npz")
        names.append(name)
        if precip > config.PRECIP_AREA_FRACTION:
            wet.append(nexrad_key_time(name).timestamp())
    return names, wet


def replay_hover(site_id: str, scan_dir: Path, volumes: list[str], data: Dataset) -> Timeline:
    """Run the cluster tracker over the hover channel's hits for the whole city.

    The hover channel (:func:`droneradar.grids.hover_gates`) has no model and
    no threshold: a hit is a new, point-like echo with no velocity inside the
    flight envelope. The sweeps, resets and arming match :func:`replay_city`,
    so the two timelines line up sweep for sweep.

    Args:
        site_id: Radar identifier.
        scan_dir: Directory of cached scans.
        volumes: Volume file names for this radar.
        data: Flights, paths and exclusions.

    Returns:
        One entry per sweep that has a gate inside the flight envelope: its
        time, whether the tracker was armed, the active hover clusters and
        the clusters newly alerted on.
    """
    tracker = Tracker("hover")
    timeline: Timeline = []
    for grid, _, _, baseline, sector, eligible, reset in envelope_sweeps(
        site_id, scan_dir, volumes, data
    ):
        if reset:
            tracker = Tracker("hover")
        hit = hover_gates(grid, baseline[0]) & eligible
        clusters = tracker.add(sweep_hits(grid, sector, hit))
        armed = tracker.armed(grid.time)
        alerts = tracker.new_alerts(clusters) if armed else []
        timeline.append((grid.time, armed, clusters, alerts))
    return timeline


def at_path(clusters: list[Any], lat: np.ndarray, lon: np.ndarray) -> int:
    """Count the clusters that lie at a flight's path.

    Args:
        clusters: Clusters from one sweep.
        lat: Latitudes along the path.
        lon: Longitudes along the path.

    Returns:
        How many are within :data:`config.BACKTEST_MATCH_M` of the path.
    """
    return sum(
        geometry.local_distance_m(c.lat, c.lon, lat, lon).min() <= config.BACKTEST_MATCH_M
        for c in clusters
    )


def match_flights(timeline: Timeline, data: Dataset) -> pd.DataFrame:
    """Count one radar's clusters and alerts at each logged flight's path.

    Args:
        timeline: One threshold's output from :func:`droneradar.model.replay_city`.
        data: Flights, paths and exclusions.

    Returns:
        One row per flight with ``flight_id``, ``train`` and the counts for
        the flight itself ("during"), the cluster window after landing
        ("after") and the control hour either side ("control").
    """
    times = np.array([moment for moment, _, _, _ in timeline])
    margin = config.CONTROL_MINUTES * 60.0
    window = config.CLUSTER_WINDOW_MIN * 60.0
    rows = []
    for flight in data.flights.itertuples():
        lat, lon = data.paths[flight.flight_id]
        row = dict.fromkeys(_COUNTS, 0)
        lo, hi = np.searchsorted(times, [flight.takeoff - margin, flight.landing + margin])
        for moment, armed, clusters, alerts in timeline[lo:hi]:
            if not armed:
                continue
            period = data.period(flight, moment)
            if period:
                row[f"sweeps_{period}"] += 1
                row[f"clusters_{period}"] += bool(at_path(clusters, lat, lon))
                row[f"alerts_{period}"] += at_path(alerts, lat, lon)
            elif flight.landing < moment <= flight.landing + window:
                row["alerts_after"] += at_path(alerts, lat, lon)
        rows.append({"flight_id": flight.flight_id, "train": bool(flight.train), **row})
    return pd.DataFrame(rows, columns=["flight_id", "train", *_COUNTS])


def summarise(table: pd.DataFrame) -> dict[str, int]:
    """Total a per-flight table into the counts worth reporting.

    Args:
        table: Rows from :func:`match_flights`.

    Returns:
        How many flights could have been detected (an armed sweep while
        airborne), how many had an alert or a cluster at their path, the same
        for the control hours, and the sweep totals behind them.
    """

    def flights(mask: pd.Series) -> int:
        return int(mask.sum())

    return {
        "flights": len(table),
        "flights_scored_airborne": flights(table["sweeps_during"] > 0),
        "flights_alerted_airborne": flights(table["alerts_during"] > 0),
        "flights_alerted_airborne_or_just_after": flights(
            table["alerts_during"] + table["alerts_after"] > 0
        ),
        "flights_with_cluster_airborne": flights(table["clusters_during"] > 0),
        "flights_scored_control": flights(table["sweeps_control"] > 0),
        "flights_alerted_control": flights(table["alerts_control"] > 0),
        "flights_with_cluster_control": flights(table["clusters_control"] > 0),
        "sweeps_during": int(table["sweeps_during"].sum()),
        "sweeps_with_cluster_during": int(table["clusters_during"].sum()),
        "sweeps_control": int(table["sweeps_control"].sum()),
        "sweeps_with_cluster_control": int(table["clusters_control"].sum()),
    }


def split_summary(table: pd.DataFrame) -> dict[str, dict[str, int]]:
    """Summarise a per-flight table overall and by train/test split.

    Args:
        table: Rows from :func:`match_flights`.

    Returns:
        :func:`summarise` for all flights, the held-out flights and the
        training flights.
    """
    train = table["train"].astype(bool)
    return {
        "all_flights": summarise(table),
        "held_out_flights": summarise(table[~train]),
        "training_flights": summarise(table[train]),
    }


def cached_scans(scan_dir: Path) -> dict[str, tuple[list[str], list[float]]]:
    """List every radar's cached scans.

    Args:
        scan_dir: Directory of cached scans, one subdirectory per radar.

    Returns:
        Radar identifier mapped to the output of :func:`cached_volumes`.
    """
    return {
        path.name: cached_volumes(scan_dir, path.name)
        for path in sorted(scan_dir.glob("*"))
        if path.is_dir()
    }


def wet_times(cached: dict[str, tuple[list[str], list[float]]]) -> np.ndarray:
    """Sorted start times of the wet volumes of every radar in :func:`cached_scans`."""
    return np.sort(np.array([moment for _, wet in cached.values() for moment in wet]))


def dataset_with_scans(
    data_dir: Path,
) -> tuple[Dataset, dict[str, tuple[list[str], list[float]]]]:
    """Load the flights and mark the wet periods from every radar's cached scans.

    Args:
        data_dir: Cache directory with flights, paths and cached scans.

    Returns:
        The dataset with its wet periods filled in, and :func:`cached_scans`.
    """
    data, _ = load_dataset(data_dir)
    cached = cached_scans(data_dir / "scan")
    data.wet_starts = wet_times(cached)
    return data, cached


def model_split(data: Dataset, record: dict[str, Any], site_id: str) -> Dataset:
    """Mark each flight as training or held-out the way one radar's model saw it.

    The split is read from the model file. Working it out again from the
    flight list would give a different split as soon as the list changed, and
    the held-out counts would then include flights the model was fitted on.

    Args:
        data: Flights, paths and exclusions.
        record: The radar's entry in the model file.
        site_id: Radar identifier, for the error message.

    Returns:
        A copy of the dataset whose ``train`` column is True for flights on
        the model's training days. Flights on any other day are held out,
        including days logged after the model was built.

    Raises:
        RuntimeError: If the model file does not record its training days.
    """
    if "train_dates" not in record:
        raise RuntimeError(
            f"the {site_id} model does not record its training days, so held-out flights "
            "cannot be told apart; run `drone-radar model` again"
        )
    train_dates = {date.fromisoformat(day) for day in record["train_dates"]}
    train = [day in train_dates for day in data.flights["date"]]
    return dataclasses.replace(data, flights=data.flights.assign(train=train))


def replay_site(
    site_id: str, record: dict[str, Any], scan_dir: Path, volumes: list[str], data: Dataset
) -> tuple[dict[str, Any], pd.DataFrame]:
    """Replay one radar with the model and threshold the monitor loads.

    Args:
        site_id: Radar identifier.
        record: The radar's entry in the model file.
        scan_dir: Directory of cached scans.
        volumes: Volume names for this radar.
        data: Flights, paths and exclusions, with the wet times set and the
            split from :func:`model_split`.

    Returns:
        The radar's summary and its per-flight table. The hover channel's
        counts sit under ``"hover"`` in the summary and in ``hover_`` columns
        of the table.
    """
    threshold = float(record["threshold"])
    model = Logistic.from_dict(record["model"])
    timeline = replay_city(site_id, scan_dir, volumes, data, model, thresholds=[threshold])[
        threshold
    ]
    table = match_flights(timeline, data)
    train_dates = set(data.flights.loc[data.flights["train"], "date"])
    test_dates = set(data.flights.loc[~data.flights["train"], "date"])

    def totals(found: Timeline) -> dict[str, Any]:
        alerts, hours = alert_totals(found)
        return {
            "sweeps_scored": len(found),
            "sweeps_armed": sum(armed for _, armed, _, _ in found),
            "armed_hours": round(hours, 2),
            "alerts": alerts,
            "alerts_per_hour": round(alerts / hours, 4) if hours else None,
            "alerts_training_days": alert_totals(found, train_dates)[0],
            "alerts_held_out_days": alert_totals(found, test_dates)[0],
        }

    hover_timeline = replay_hover(site_id, scan_dir, volumes, data)
    hover_table = match_flights(hover_timeline, data)
    summary = {
        "threshold": threshold,
        "volumes": len(volumes),
        **totals(timeline),
        **split_summary(table),
        "hover": {**totals(hover_timeline), **split_summary(hover_table)},
    }
    hover_counts = hover_table[list(_COUNTS)].add_prefix("hover_")
    return summary, pd.concat([table, hover_counts], axis=1).assign(site=site_id)


def run(data_dir: Path, results_dir: Path) -> None:
    """Replay the monitor over every cached scan and write the counts.

    Args:
        data_dir: Cache directory holding the flights, paths, radar plan and
            the scans cached by the ``model`` step.
        results_dir: Holds the model file; receives ``monitor_replay.json``
            and ``monitor_replay_flights.csv`` (one row per flight and radar).

    Raises:
        RuntimeError: If there is no model file, no cached scan for any radar
            it has a model for, or a model that does not record its training
            days.
    """
    model_path = results_dir / MODEL_FILE
    model_file = json.loads(model_path.read_text(encoding="utf-8")) if model_path.exists() else {}
    calibration = model_file.get("radars", {})
    if not calibration:
        raise RuntimeError(f"{model_path} not found or empty; run `drone-radar model` first")
    scan_dir = data_dir / "scan"
    cached = cached_scans(scan_dir)
    sites = [s for s in config.RADARS if s in calibration and cached.get(s, ([], []))[0]]
    if not sites:
        raise RuntimeError(
            f"no cached scans under {scan_dir} for {'/'.join(calibration)}; "
            "run `drone-radar model` first"
        )
    data, _ = load_dataset(data_dir)
    # Rain seen by any radar holds them all, as in the model step and the monitor.
    data.wet_starts = wet_times(cached)
    splits = {site_id: model_split(data, calibration[site_id], site_id) for site_id in sites}
    output: dict[str, Any] = {
        "generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")),
        "model_generated_utc": model_file.get("generated_utc"),
        "flights": len(data.flights),
        "volumes_wet": int(data.wet_starts.size),
        "match_distance_m": config.BACKTEST_MATCH_M,
        "just_after_landing_min": config.CLUSTER_WINDOW_MIN,
        "radars": {},
    }
    tables = []
    for site_id in sites:
        summary, table = replay_site(
            site_id, calibration[site_id], scan_dir, cached[site_id][0], splits[site_id]
        )
        output["radars"][site_id] = summary
        tables.append(table)
        everyone = summary["all_flights"]
        log.info(
            "%s: %d alerts in %.0f armed hours; %d of %d flights had an alert at their path "
            "while airborne (%d counting the %.0f minutes after landing), %d in a control hour",
            site_id,
            summary["alerts"],
            summary["armed_hours"],
            everyone["flights_alerted_airborne"],
            everyone["flights"],
            everyone["flights_alerted_airborne_or_just_after"],
            config.CLUSTER_WINDOW_MIN,
            everyone["flights_alerted_control"],
        )
        hover = summary["hover"]
        log.info(
            "%s hover channel: %d alerts in %.0f armed hours; %d of %d flights had a hover "
            "alert at their path while airborne, %d in a control hour",
            site_id,
            hover["alerts"],
            hover["armed_hours"],
            hover["all_flights"]["flights_alerted_airborne"],
            hover["all_flights"]["flights"],
            hover["all_flights"]["flights_alerted_control"],
        )
    per_flight = pd.concat(tables)
    # A flight is a training flight if any radar's model was fitted on its day.
    either = per_flight.groupby("flight_id", as_index=False).agg(
        {"train": "max", **dict.fromkeys(_COUNTS, "sum"), **dict.fromkeys(_HOVER_COUNTS, "sum")}
    )
    output["alerts"] = sum(summary["alerts"] for summary in output["radars"].values())
    output["either_radar"] = split_summary(either)
    output["hover_alerts"] = sum(s["hover"]["alerts"] for s in output["radars"].values())
    hover_either = either[["flight_id", "train", *_HOVER_COUNTS]].rename(
        columns=dict(zip(_HOVER_COUNTS, _COUNTS, strict=True))
    )
    output["hover_either_radar"] = split_summary(hover_either)
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / REPLAY_FILE).write_text(json.dumps(output, indent=2), encoding="utf-8")
    per_flight.to_csv(results_dir / REPLAY_FLIGHTS_FILE, index=False)
    log.info(
        "All radars: %d alerts; %d of %d flights had an alert at their path while airborne",
        output["alerts"],
        output["either_radar"]["all_flights"]["flights_alerted_airborne"],
        len(data.flights),
    )
