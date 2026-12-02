"""Backtest the live monitor against logged flights.

The monitor's cluster logic is replayed over the radar volumes cached for the
experiment. For each flight it asks: on how many sweeps was a cluster active
within reach of the logged path while the drone was airborne, and on how many
in the surrounding hour when it was not? The ratio of those two rates is the
likelihood ratio the monitor uses for its confidence.
"""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

from droneradar import config, geometry
from droneradar.detect import paired_permutation
from droneradar.flights import load_frame, load_paths, logged_epochs
from droneradar.monitor import CALIBRATION_FILE, SweepHits, Tracker, load_boundary, scan_volume
from droneradar.radar import FLIGHT_WINDOW
from droneradar.timeutil import iso_utc

log = logging.getLogger(__name__)

_MAX_WORKERS = 8


def likelihood_ratio(
    active_during: float, sweeps_during: float, active_control: float, sweeps_control: float
) -> float:
    """Ratio of the cluster rate with a drone logged to the rate without.

    Half a count is added to each numerator so that a zero does not produce
    zero or infinity.

    Args:
        active_during: Sweeps with a cluster at the path while airborne.
        sweeps_during: Armed sweeps while airborne.
        active_control: Sweeps with a cluster at the path in the control.
        sweeps_control: Armed sweeps in the control.

    Returns:
        The likelihood ratio.
    """
    during = (active_during + 0.5) / (sweeps_during + 1.0)
    control = (active_control + 0.5) / (sweeps_control + 1.0)
    return float(during / control)


def bootstrap_ratio(table: pd.DataFrame) -> tuple[float, float]:
    """Bootstrap a 95% interval for the likelihood ratio by resampling flights.

    Args:
        table: One row per flight with ``active_during``, ``sweeps_during``,
            ``active_control`` and ``sweeps_control``.

    Returns:
        The 2.5th and 97.5th percentiles.
    """
    rng = np.random.default_rng(config.PERMUTATION_SEED)
    values = table[["active_during", "sweeps_during", "active_control", "sweeps_control"]]
    counts = values.to_numpy(dtype=float)
    ratios = []
    for _ in range(config.BACKTEST_BOOTSTRAP):
        draw = counts[rng.integers(0, len(counts), len(counts))].sum(axis=0)
        ratios.append(likelihood_ratio(*draw))
    low, high = np.percentile(ratios, [2.5, 97.5])
    return float(low), float(high)


def replay_flight(
    sweeps: list[SweepHits],
    path: tuple[np.ndarray, np.ndarray],
    airborne: tuple[float, float],
    others: pd.DataFrame,
) -> dict[str, float]:
    """Replay one flight's radar window through a fresh tracker.

    A sweep counts toward "during" if it falls between takeoff and landing.
    It counts toward "control" if it is within the hour either side, at least
    one cluster window after landing, and not within one cluster window of any
    other logged flight. Only sweeps taken once the tracker is armed count.

    Args:
        sweeps: Every Doppler sweep in the window, in time order.
        path: Latitudes and longitudes of the densified flight path.
        airborne: Takeoff and landing times, Unix seconds.
        others: Other logged flights' ``start`` and ``end``, Unix seconds.

    Returns:
        Armed sweep counts and sweeps with a cluster at the path for each
        period, plus city-wide alert counts and armed minutes.
    """
    path_lat, path_lon = path
    takeoff, landing = airborne
    tracker = Tracker()
    window = config.CLUSTER_WINDOW_MIN * 60.0
    margin = config.CONTROL_MINUTES * 60.0
    starts, ends = others["start"].to_numpy(), others["end"].to_numpy() + window
    out = dict.fromkeys(
        ("sweeps_during", "active_during", "sweeps_control", "active_control", "alerts"), 0.0
    )
    armed_times = []
    for sweep in sweeps:
        clusters = tracker.add(sweep)
        if not tracker.armed(sweep.time):
            continue
        out["alerts"] += len(tracker.new_alerts(clusters))
        armed_times.append(sweep.time)
        at_path = any(
            geometry.local_distance_m(c.lat, c.lon, path_lat, path_lon).min()
            <= config.BACKTEST_MATCH_M
            for c in clusters
        )
        if takeoff <= sweep.time <= landing:
            period = "during"
        elif (takeoff - margin <= sweep.time < takeoff) or (
            landing + window < sweep.time <= landing + margin
        ):
            if np.any((starts <= sweep.time) & (sweep.time <= ends)):
                continue
            period = "control"
        else:
            continue
        out[f"sweeps_{period}"] += 1
        out[f"active_{period}"] += float(at_path)
    out["armed_minutes"] = (armed_times[-1] - armed_times[0]) / 60.0 if armed_times else 0.0
    return out


def summarise(table: pd.DataFrame) -> dict[str, Any]:
    """Pool one radar's per-flight replay results into a calibration record.

    Args:
        table: One row per flight from :func:`replay_flight`.

    Returns:
        Pooled rates, the likelihood ratio with its bootstrap interval, a
        paired permutation test on per-flight rates and the city-wide alert
        rate per hour.
    """
    usable = table[(table["sweeps_during"] > 0) & (table["sweeps_control"] > 0)]
    totals = usable[["active_during", "sweeps_during", "active_control", "sweeps_control"]].sum()
    minutes = float(table["armed_minutes"].sum())
    return {
        "flights": len(usable),
        "sweeps_during": int(totals["sweeps_during"]),
        "active_during": int(totals["active_during"]),
        "rate_during": float(totals["active_during"] / max(totals["sweeps_during"], 1)),
        "sweeps_control": int(totals["sweeps_control"]),
        "active_control": int(totals["active_control"]),
        "rate_control": float(totals["active_control"] / max(totals["sweeps_control"], 1)),
        "likelihood_ratio": likelihood_ratio(*totals.to_numpy(dtype=float)),
        "likelihood_ratio_ci95": list(bootstrap_ratio(usable)) if len(usable) else [0.0, 0.0],
        "flights_with_cluster_during": int((usable["active_during"] > 0).sum()),
        "flights_with_cluster_control": int((usable["active_control"] > 0).sum()),
        "permutation": paired_permutation(
            (usable["active_during"] / usable["sweeps_during"]).to_numpy(),
            (usable["active_control"] / usable["sweeps_control"]).to_numpy(),
        ),
        "citywide_alerts": int(table["alerts"].sum()),
        "citywide_armed_hours": minutes / 60.0,
        "citywide_alerts_per_hour": float(table["alerts"].sum() / (minutes / 60.0))
        if minutes
        else None,
    }


def scan_all(
    plan: pd.DataFrame, data_dir: Path, boundary: list[np.ndarray]
) -> dict[str, list[SweepHits]]:
    """Scan every planned volume once, in parallel.

    Args:
        plan: Download plan rows to scan.
        data_dir: Cache directory the plan's paths are relative to.
        boundary: City boundary rings.

    Returns:
        Local path mapped to that volume's per-sweep hits.
    """
    unique = plan.drop_duplicates("local_path")
    log.info("Scanning %d volumes", len(unique))
    scanned: dict[str, list[SweepHits]] = {}
    with ProcessPoolExecutor(max_workers=min(_MAX_WORKERS, os.cpu_count() or 1)) as pool:
        jobs = pool.map(
            scan_volume,
            [str(data_dir / local) for local in unique["local_path"]],
            unique["site"],
            [boundary] * len(unique),
            chunksize=4,
        )
        for local, (_, sweeps, error) in zip(unique["local_path"], jobs, strict=True):
            if error:
                log.warning("Could not read %s: %s", local, error)
            scanned[local] = sweeps
    return scanned


def run(data_dir: Path, results_dir: Path) -> None:
    """Replay every dry sampled flight and write the monitor's calibration.

    Args:
        data_dir: Cache directory with the experiment's flights and volumes.
        results_dir: Directory holding ``flights.csv``; receives
            ``monitor_backtest.csv`` and ``monitor_calibration.json``.
    """
    flights_dir = data_dir / "flights"
    sample = load_frame(flights_dir / "sample.csv")
    results = pd.read_csv(results_dir / "flights.csv")
    dry = set(results.loc[results["dropped"].isna(), "flight_id"])
    sample = sample[sample["flight_id"].isin(dry)]
    paths = load_paths(data_dir)
    plan = pd.read_csv(data_dir / "radar" / "plan.csv")
    plan = plan[(plan["window_id"] == FLIGHT_WINDOW) & plan["flight_id"].isin(dry)]
    epoch = logged_epochs(flights_dir)
    with requests.Session() as session:
        boundary = load_boundary(data_dir, session)

    scanned = scan_all(plan, data_dir, boundary)

    rows = []
    for flight in sample.itertuples():
        parts = paths[flight.flight_id]
        dense = [geometry.densify(p[:, 0], p[:, 1], config.PATH_DENSIFY_M) for p in parts]
        path_lon = np.concatenate([lon for lon, _ in dense])
        path_lat = np.concatenate([lat for _, lat in dense])
        others = epoch[epoch["flight_id"] != flight.flight_id]
        for site_id in config.RADARS:
            mine = plan[(plan["flight_id"] == flight.flight_id) & (plan["site"] == site_id)]
            sweeps = sorted(
                (sweep for local in mine["local_path"] for sweep in scanned[local]),
                key=lambda item: item.time,
            )
            row = replay_flight(
                sweeps,
                (path_lat, path_lon),
                (flight.takeoff_utc.timestamp(), flight.landing_utc.timestamp()),
                others,
            )
            rows.append(
                {
                    "flight_id": flight.flight_id,
                    "takeoff_utc": iso_utc(flight.takeoff_utc),
                    "site": site_id,
                    **row,
                }
            )
    table = pd.DataFrame(rows)
    results_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(results_dir / "monitor_backtest.csv", index=False, float_format="%.3f")
    calibration = {
        "generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")),
        "parameters": {
            name: getattr(config, name)
            for name in (
                "CLUSTER_WINDOW_MIN",
                "CLUSTER_MIN_SWEEPS",
                "CLUSTER_RADIUS_M",
                "CLUSTER_QUIET_MIN",
                "CLUSTER_MAX_QUIET_HITS",
                "CLUSTER_MIN_QUIET_SWEEPS",
                "ALERT_REFRACTORY_MIN",
                "BACKTEST_MATCH_M",
            )
        },
        "radars": {
            site_id: summarise(table[table["site"] == site_id]) for site_id in config.RADARS
        },
    }
    (results_dir / CALIBRATION_FILE).write_text(json.dumps(calibration, indent=2), encoding="utf-8")
    for site_id, record in calibration["radars"].items():
        log.info("%s backtest: %s", site_id, json.dumps(record))
