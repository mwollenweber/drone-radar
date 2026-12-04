"""Flight envelope: what the logs and the rules say a NOPD flight can look like."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from pyproj import Geod

from droneradar import config, geometry
from droneradar.flights import FlightLog, load_frame, load_paths
from droneradar.timeutil import iso_utc

log = logging.getLogger(__name__)

_GEOD = Geod(ellps="WGS84")
_QUANTILES = (0.5, 0.95, 0.99, 1.0)

SOURCES = {
    "nopd_policy": "NOPD Operations Manual Chapter 43.5, sUAS / Drones, revised 2026-07-01, "
    "paragraph 50(d): 400 feet above ground level ceiling. No speed or distance limit stated.",
    "faa": "14 CFR 107.51: groundspeed at most 87 knots (100 mph); altitude at most 400 feet "
    "above ground level, or within 400 feet of a structure and no more than 400 feet above it.",
    "airframe": "Skydio X10 published specifications: maximum horizontal speed 20 m/s (45 mph).",
    "ceiling": "Ceiling in force: 400 feet above the tallest building in New Orleans, the "
    "Hancock Whitney Center (697 feet), applied over the whole city. 14 CFR 107.51(b) allows "
    "the extra height only within 400 feet of a structure, so this is an upper bound.",
    "logs": "Socrata dataset ay9z-ynxz and the ArcGIS path layer record no altitude and no "
    "speed; paths are longitude and latitude only.",
}


def flight_measures(
    parts: list[np.ndarray],
    duration_s: float,
    log_model: FlightLog,
    launch: tuple[float, float] | None = None,
) -> dict:
    """Measure one flight's speed and reach from its path.

    Args:
        parts: Polyline parts, each an ``(n, 2)`` array of ``lon, lat``.
        duration_s: Logged flight duration, seconds.
        log_model: Flight log summary, for the known launch sites.
        launch: Logged takeoff latitude and longitude. A path's parts are not
            stored in flight order, so its first point is often somewhere
            along the route; it is used only when the log gives no takeoff
            point.

    Returns:
        Average ground speed, the longest and 99th-percentile step between
        consecutive path points, the farthest point from the launch point,
        whether that point came from the log, and the farthest point from any
        known launch site.
    """
    lon = np.concatenate([part[:, 0] for part in parts])
    lat = np.concatenate([part[:, 1] for part in parts])
    logged = launch is not None and bool(np.isfinite(launch).all())
    start = launch if logged else (lat[0], lon[0])
    steps = [
        np.asarray(_GEOD.inv(part[:-1, 0], part[:-1, 1], part[1:, 0], part[1:, 1])[2])
        for part in parts
        if len(part) > 1
    ]
    step = np.concatenate(steps) if steps else np.zeros(1)
    length = sum(geometry.path_length_m(part[:, 0], part[:, 1]) for part in parts)
    to_site = np.full(lat.size, np.inf)
    for site in log_model.sites:
        to_site = np.minimum(to_site, geometry.local_distance_m(site.lat, site.lon, lat, lon))
    return {
        "average_speed_m_s": length / duration_s if duration_s > 0 else np.nan,
        "longest_step_m": float(step.max()),
        "p99_step_m": float(np.quantile(step, 0.99)),
        "max_from_launch_m": float(geometry.local_distance_m(*start, lat, lon).max()),
        "launch_logged": logged,
        "max_from_known_site_m": float(to_site.max()),
    }


def summarise(table: pd.DataFrame) -> dict[str, Any]:
    """Pool per-flight measures into the envelope record.

    Args:
        table: One row per flight from :func:`flight_measures`.

    Returns:
        Quantiles of each measure, how many flights had a logged takeoff
        point to measure from, the share of flights that stay within the
        configured distance of a known launch site, and the bounds in force.
    """
    record: dict[str, Any] = {"flights": len(table)}
    for column in ("average_speed_m_s", "p99_step_m", "max_from_launch_m", "max_from_known_site_m"):
        values = table[column].dropna()
        record[column] = {f"p{round(q * 100)}": float(np.quantile(values, q)) for q in _QUANTILES}
    record["flights_with_logged_launch"] = int(table["launch_logged"].sum())
    record["share_of_flights_within_site_distance"] = float(
        (table["max_from_known_site_m"] <= config.MAX_SITE_DISTANCE_M).mean()
    )
    record["bounds"] = {
        "max_altitude_m": config.MAX_ALTITUDE_M,
        "max_altitude_ft": config.MAX_ALTITUDE_FT,
        "max_speed_m_s": config.MAX_DRONE_SPEED,
        "faa_max_speed_m_s": config.FAA_MAX_SPEED_M_S,
        "max_site_distance_m": config.MAX_SITE_DISTANCE_M,
    }
    return record


def run(data_dir: Path, results_dir: Path) -> None:
    """Measure the flight envelope from every logged path and record its sources.

    Args:
        data_dir: Cache directory with the flight log and paths.
        results_dir: Receives ``flight_envelope.json``.
    """
    flights_dir = data_dir / "flights"
    sample = load_frame(flights_dir / "sample.csv")
    paths = load_paths(data_dir)
    log_model = FlightLog(load_frame(flights_dir / "socrata.csv"))
    rows = [
        flight_measures(
            paths[flight.flight_id],
            flight.duration_s,
            log_model,
            (getattr(flight, "latitude", np.nan), getattr(flight, "longitude", np.nan)),
        )
        for flight in sample.itertuples()
        if paths.get(flight.flight_id)
    ]
    record = summarise(pd.DataFrame(rows))
    record["generated_utc"] = iso_utc(pd.Timestamp.now(tz="UTC"))
    record["known_launch_sites"] = len(log_model.sites)
    record["sources"] = SOURCES
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / "flight_envelope.json").write_text(
        json.dumps(record, indent=2), encoding="utf-8"
    )
    farthest = record["max_from_launch_m"]["p100"]
    log.info("Farthest any flight went from its launch point: %.0f m", farthest)
    if farthest > config.MAX_SITE_DISTANCE_M:
        log.warning(
            "Measured reach %.0f m exceeds MAX_SITE_DISTANCE_M (%.0f m); update the bound",
            farthest,
            config.MAX_SITE_DISTANCE_M,
        )
