"""Test for drones the detector cannot see because they barely move along the beam.

The detector scores only echoes with a radial speed of at least
:data:`config.HIT_MIN_ABS_VELOCITY`, because slower echo is where ground
clutter sits. That throws away a hovering drone, and also one flying across
the beam, whose speed toward the radar is near zero whatever its ground speed.
A police drone sent to a scene spends much of its flight doing one or the
other.

This module repeats the path-level test with the speed floor removed. For two
speed bands, ``slow`` (below the floor) and ``any`` (zero up to the top speed),
it compares the echoes under each logged path while the flight was airborne
with the hour around it: by simple counts, by the trained gate model on
held-out days, and after adding synthetic targets of known strength.

Two limits apply to every number here. Both radars filter echo near zero
velocity before the public data is written, and the synthetic targets are
added after that filter, so the sensitivity figures are what the test could
see if a hovering drone's echo survived, not evidence that it does. And the
logged flights are the only labels: an echo with no logged flight may be an
aircraft that is not in the log.

Added on 2026-12-03 with every earlier result known. Read it as a check on
one untested case, not a planned test.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from droneradar import config
from droneradar.grids import FEATURE_NAMES
from droneradar.model import (
    RATE_KEYS,
    Dataset,
    collect_bags,
    evaluate_path,
    per_flight,
    rate_summary,
    trainable,
)
from droneradar.replay import dataset_with_scans
from droneradar.timeutil import iso_utc

log = logging.getLogger(__name__)

OUTPUT_FILE = "slow_echo.json"
FLAGS = ("echo", "raised", "new")

_RATES = (*RATE_KEYS, "permutation")


def bands() -> dict[str, tuple[float, float]]:
    """Radial-speed bands to test, as inclusive ``(low, high)`` in m/s.

    ``slow`` stops just short of the detector's floor, so the two never score
    the same echo. ``any`` is the detector's band with the floor removed.
    Velocities are stored as 32-bit floats, so "just short" is taken at that
    precision; a limit any closer would round up to the floor when compared.
    """
    floor = np.float32(config.HIT_MIN_ABS_VELOCITY)
    return {
        "slow": (0.0, float(np.nextafter(floor, np.float32(0.0)))),
        "any": (0.0, config.MAX_DRONE_SPEED),
    }


@contextmanager
def speed_band(low: float, high: float) -> Iterator[None]:
    """Make the detector score echoes whose radial speed is in ``[low, high]``.

    The gate mask (:func:`grids.gate_features`) and the synthetic targets
    (:func:`model.collect_bags`) read their speed limits from
    :mod:`config` when called, so the limits are swapped for the duration and
    always put back.

    Args:
        low: Slowest radial speed to score, m/s.
        high: Fastest radial speed to score, m/s.
    """
    kept = config.HIT_MIN_ABS_VELOCITY, config.MAX_DRONE_SPEED
    config.HIT_MIN_ABS_VELOCITY, config.MAX_DRONE_SPEED = low, high
    try:
        yield
    finally:
        config.HIT_MIN_ABS_VELOCITY, config.MAX_DRONE_SPEED = kept


def measure(rows: np.ndarray) -> dict[str, Any]:
    """Describe the echoes in one sweep's path gates.

    Args:
        rows: Feature rows (:data:`grids.FEATURE_NAMES`) of the gates under
            the path, inside the flight envelope, holding an echo in the speed
            band being tested.

    Returns:
        Whether there is any such echo (``echo``), one at least
        :data:`config.RAISED_ECHO_DB` above its gate's median over the past
        hour (``raised``), and one in a gate that held a velocity on no more
        than ``1 - config.NEW_ECHO_SHARE`` of the past hour's sweeps
        (``new``); with the number of echo gates.
    """
    rise = rows[:, FEATURE_NAMES.index("dz")]
    fresh = rows[:, FEATURE_NAMES.index("new_valid")]
    return {
        "echo": bool(len(rows)),
        "raised": bool((rise >= config.RAISED_ECHO_DB).any()),
        "new": bool((fresh >= config.NEW_ECHO_SHARE).any()),
        "echo_gates": len(rows),
    }


def counts(bags: pd.DataFrame, rows: np.ndarray) -> dict[str, Any]:
    """Compare each simple test while airborne with the control hour.

    Args:
        bags: Bag table of :func:`model.collect_bags`.
        rows: Feature rows the bags index into.

    Returns:
        For each name in :data:`FLAGS`, the pooled rates, likelihood ratio and
        paired permutation test of :func:`model.rate_summary`; with the number
        of sweeps and the mean number of echo gates per sweep in each period.
    """
    found = pd.DataFrame(
        [
            measure(rows[start:end])
            for start, end in zip(bags["row_start"], bags["row_end"], strict=True)
        ]
    )
    table = pd.concat([bags[["flight_id", "period"]].reset_index(drop=True), found], axis=1)
    out: dict[str, Any] = {"sweeps": len(table)}
    for flag in FLAGS:
        summary = rate_summary(per_flight(table, flag), flag)
        out[flag] = {key: summary[key] for key in _RATES}
    gates = table.groupby("period")["echo_gates"].mean()
    out["echo_gates_per_sweep"] = {
        period: float(gates.get(period, float("nan"))) for period in ("during", "control")
    }
    return out


def trained(bags: pd.DataFrame, rows: np.ndarray) -> dict[str, Any]:
    """Fit the gate model on the training days and test it on the held-out days.

    Args:
        bags: Bag table of :func:`model.collect_bags`.
        rows: Feature rows the bags index into.

    Returns:
        The held-out AUC with its interval and the held-out hit rates of
        :func:`model.evaluate_path`; empty if there is too little to train on.
    """
    if not trainable(bags):
        return {}
    _, record, _ = evaluate_path(bags, rows)
    hit = record["test_model_hit"]
    return {
        "test_flights": record["test_flights"],
        "test_auc": record["test_auc"],
        "test_auc_ci95": record["test_auc_ci95"],
        "test_mean_score": record["test_mean_score"],
        "test_model_hit": {key: hit[key] for key in _RATES},
        "coefficients": record["coefficients"],
    }


def run_band(site_id: str, scan_dir: Path, volumes: list[str], data: Dataset) -> dict[str, Any]:
    """Run every test for one radar in the speed band currently in force.

    Args:
        site_id: Radar identifier.
        scan_dir: Directory of cached scans.
        volumes: Volume file names for this radar.
        data: Flights, paths and exclusions.

    Returns:
        ``counts`` (:func:`counts`), ``model`` (:func:`trained`) and
        ``injected``, the held-out result after adding a synthetic target of
        each strength in :data:`config.SLOW_INJECT_DBZ`, moving at a speed in
        the band, to every airborne sweep; empty if no sweep crosses a path.
    """
    bags, rows = collect_bags(site_id, scan_dir, volumes, data)
    if bags.empty:
        return {}
    out: dict[str, Any] = {
        "counts": counts(bags, rows),
        "model": trained(bags, rows),
        "injected": {},
    }
    for dbz in config.SLOW_INJECT_DBZ:
        fake_bags, fake_rows = collect_bags(site_id, scan_dir, volumes, data, dbz)
        result = trained(fake_bags, fake_rows)
        if result:
            out["injected"][f"{dbz:g}"] = {
                "test_auc": result["test_auc"],
                "test_auc_ci95": result["test_auc_ci95"],
                "rate_during": result["test_model_hit"]["rate_during"],
                "rate_control": result["test_model_hit"]["rate_control"],
            }
    return out


def run(data_dir: Path, results_dir: Path) -> None:
    """Test whether slow or hovering drones show under their logged paths.

    Args:
        data_dir: Cache directory with flights, paths and cached scans.
        results_dir: Receives ``slow_echo.json``.
    """
    data, cached = dataset_with_scans(data_dir)
    output: dict[str, Any] = {
        "bands_m_s": {name: list(limits) for name, limits in bands().items()},
        "raised_echo_db": config.RAISED_ECHO_DB,
        "new_echo_share": config.NEW_ECHO_SHARE,
        "max_altitude_ft": config.MAX_ALTITUDE_FT,
        "generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")),
        "radars": {},
    }
    for site_id in config.RADARS:
        volumes = cached.get(site_id, ([], []))[0]
        output["radars"][site_id] = {}
        for name, (low, high) in bands().items():
            with speed_band(low, high):
                found = run_band(site_id, data_dir / "scan", volumes, data) if volumes else {}
            if not found:
                log.warning("%s %s band: no sweeps at any flight path", site_id, name)
                continue
            output["radars"][site_id][name] = found
            log.info(
                "%s %s: echo on %.1f%% of airborne sweeps, %.1f%% of control sweeps; AUC %s",
                site_id,
                name,
                100.0 * found["counts"]["echo"]["rate_during"],
                100.0 * found["counts"]["echo"]["rate_control"],
                found["model"].get("test_auc"),
            )
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / OUTPUT_FILE).write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(f"slow: wrote {results_dir / OUTPUT_FILE}")
