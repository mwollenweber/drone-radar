"""Step 1: check the assumptions the experiment rests on before building on them."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import requests

from droneradar import config, flights, radar
from droneradar.timeutil import iso_utc

os.environ.setdefault("PYART_QUIET", "1")

log = logging.getLogger(__name__)

SAMPLE_DAYS = ("2026-01-13", "2026-06-15", "2026-10-20", "2026-11-05")
_PARSE_DAY = "2026-10-20"
_SPEED_OF_LIGHT = 299_792_458.0


def check_flight_sources(session: requests.Session) -> dict[str, Any]:
    """Check the Socrata time basis and the ArcGIS path geometry.

    Args:
        session: HTTP session to use.

    Returns:
        Row counts, the timezone comparison, the layer's Z and M flags and the
        number of values per vertex on the longest path.
    """
    socrata = flights.fetch_socrata(session)
    arcgis = flights.fetch_arcgis_index(session)
    layer = flights.fetch_layer_info(session)
    longest = arcgis.loc[arcgis["Shape__Length"].idxmax()]
    parts = flights.fetch_path(session, int(longest["ObjectId"]))
    return {
        "socrata_rows": len(socrata),
        "arcgis_rows": len(arcgis),
        "flights_in_both": int(socrata["flight_id"].isin(arcgis["flight_id"]).sum()),
        "socrata_last_takeoff_utc": iso_utc(socrata["takeoff_utc"].max()),
        "arcgis_last_landing_utc": iso_utc(arcgis["landing_utc"].max()),
        "timezone_check": flights.timezone_check(socrata, arcgis),
        "layer": layer,
        "values_per_vertex": sorted({len(vertex) for part in parts for vertex in part}),
    }


def check_bucket(data_dir: Path) -> dict[str, dict[str, int]]:
    """Count volumes in the public bucket on a few 2026 days for each radar.

    Args:
        data_dir: Cache directory (listings are cached under ``radar/index``).

    Returns:
        Site mapped to ``{day: volume count}``.
    """
    client = radar.s3_client()
    counts: dict[str, dict[str, int]] = {}
    for site in config.RADARS:
        counts[site] = {}
        for day in SAMPLE_DAYS:
            moment = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
            counts[site][day] = len(radar.list_day(client, site, moment, data_dir / "radar/index"))
    return counts


def check_parse(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Download one volume per radar and parse it with Py-ART.

    Args:
        data_dir: Cache directory (volumes are stored under ``verify/``).

    Returns:
        Site mapped to what the parsed file contains: moments, lowest tilts,
        gate spacing, antenna position, and a wavelength derived from the
        file's Nyquist velocity and unambiguous range where both are present.
    """
    import pyart  # noqa: PLC0415  pylint: disable=import-outside-toplevel

    client = radar.s3_client()
    moment = datetime.strptime(_PARSE_DAY, "%Y-%m-%d").replace(tzinfo=UTC)
    out: dict[str, dict[str, Any]] = {}
    for site in config.RADARS:
        listing = radar.list_day(client, site, moment, data_dir / "radar/index")
        record = listing[len(listing) // 2]
        dest = data_dir / "verify" / record["key"].rsplit("/", 1)[-1]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            client.download_file(config.NEXRAD_BUCKET, record["key"], str(dest))
        volume = pyart.io.read_nexrad_archive(str(dest), linear_interp=False)
        ranges = volume.range["data"]
        params = volume.instrument_parameters or {}
        nyquist = np.asarray(params.get("nyquist_velocity", {}).get("data", [0.0]))
        unambiguous = np.asarray(params.get("unambiguous_range", {}).get("data", [0.0]))
        doppler = nyquist > 0
        wavelength = (
            float(np.median(8.0 * unambiguous[doppler] * nyquist[doppler] / _SPEED_OF_LIGHT))
            if doppler.any()
            else None
        )
        out[site] = {
            "key": record["key"],
            "fields": sorted(volume.fields),
            "sweeps": int(volume.nsweeps),
            "fixed_angles_deg": [round(float(a), 2) for a in volume.fixed_angle["data"]],
            "gate_spacing_m": float(ranges[1] - ranges[0]),
            "first_gate_m": float(ranges[0]),
            "file_latitude": round(float(volume.latitude["data"][0]), 4),
            "file_longitude": round(float(volume.longitude["data"][0]), 4),
            "file_altitude_m": round(float(volume.altitude["data"][0]), 2),
            "max_nyquist_m_s": round(float(nyquist.max()), 2),
            "derived_wavelength_m": round(wavelength, 4) if wavelength else None,
        }
    return out


def run(data_dir: Path, results_dir: Path) -> None:
    """Run every Step 1 check and stop if an assumption fails.

    Args:
        data_dir: Cache directory.
        results_dir: Output directory for ``verification.json``.

    Raises:
        RuntimeError: If the Socrata time basis cannot be determined, if it
            disagrees with :data:`config.SOCRATA_TZ`, or if either radar has
            no 2026 volumes.
    """
    with requests.Session() as session:
        report: dict[str, Any] = {"flight_sources": check_flight_sources(session)}
    report["bucket_volume_counts"] = check_bucket(data_dir)
    report["parse"] = check_parse(data_dir)
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / "verification.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    verdict = report["flight_sources"]["timezone_check"]["verdict"]
    log.info("Socrata timestamps are %s (configured: %s)", verdict, config.SOCRATA_TZ)
    log.info(
        "Path layer hasZ=%s hasM=%s",
        *(report["flight_sources"]["layer"][k] for k in ("has_z", "has_m")),
    )
    if verdict != config.SOCRATA_TZ:
        raise RuntimeError(f"Socrata time basis is {verdict}, config says {config.SOCRATA_TZ}")
    for site, counts in report["bucket_volume_counts"].items():
        if not any(counts.values()):
            raise RuntimeError(f"no 2026 volumes found for {site}")
