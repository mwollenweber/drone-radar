"""Radar volume selection and download from the public NEXRAD Level II bucket."""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import pandas as pd
from botocore import UNSIGNED
from botocore.config import Config

from droneradar import config
from droneradar.flights import load_frame, logged_intervals
from droneradar.timeutil import iso_utc, local_date, nexrad_key_time, shift_local_days

log = logging.getLogger(__name__)

_DOWNLOAD_THREADS = 24
FLIGHT_WINDOW = "flight"


@dataclass(frozen=True)
class Window:
    """A span of time over which radar data is wanted for one flight.

    Attributes:
        flight_id: Flight the window belongs to.
        window_id: ``"flight"`` for the flight and its surrounding hour, or
            ``"ctrl_YYYY-MM-DD"`` for a no-flight control day.
        start: First instant of interest (UTC).
        end: Last instant of interest (UTC).
        shift_days: Local days between the flight and this window.
    """

    flight_id: str
    window_id: str
    start: datetime
    end: datetime
    shift_days: int


def volume_root(data_dir: Path) -> Path:
    """Directory that radar volume paths in a plan are relative to.

    Normally the data directory itself. Setting :data:`config.VOLUME_DIR`
    lets several data directories share one volume cache.

    Args:
        data_dir: Cache directory of the current run.

    Returns:
        The shared volume directory if one is configured, else ``data_dir``.
    """
    return config.VOLUME_DIR if config.VOLUME_DIR is not None else data_dir


def s3_client() -> Any:
    """Create an S3 client that makes unsigned (anonymous) requests.

    Returns:
        A boto3 S3 client.
    """
    settings = Config(signature_version=UNSIGNED, max_pool_connections=_DOWNLOAD_THREADS * 2)
    return boto3.client("s3", region_name="us-east-1", config=settings)


def list_day_live(client: Any, site: str, day: datetime) -> list[dict[str, Any]]:
    """List one site's volumes for one UTC day straight from the bucket.

    Args:
        client: S3 client from :func:`s3_client`.
        site: Radar identifier.
        day: Any instant within the UTC day wanted.

    Returns:
        ``{"key", "size"}`` records sorted by key, without ``_MDM`` objects.
    """
    prefix = f"{day:%Y/%m/%d}/{site}/"
    records: list[dict[str, Any]] = []
    for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=config.NEXRAD_BUCKET, Prefix=prefix
    ):
        records.extend(
            {"key": item["Key"], "size": item["Size"]}
            for item in page.get("Contents", [])
            if not item["Key"].endswith("_MDM")
        )
    records.sort(key=lambda record: record["key"])
    return records


def list_day(client: Any, site: str, day: datetime, index_dir: Path) -> list[dict[str, Any]]:
    """List one site's volumes for one UTC day, caching the listing on disk.

    Args:
        client: S3 client from :func:`s3_client`.
        site: Radar identifier.
        day: Any instant within the UTC day wanted.
        index_dir: Directory for cached listings.

    Returns:
        ``{"key", "size"}`` records sorted by key. Metadata objects ending in
        ``_MDM`` are left out.
    """
    cache = index_dir / f"{site}_{day:%Y%m%d}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    records = list_day_live(client, site, day)
    index_dir.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(records), encoding="utf-8")
    return records


def control_windows(
    flight_id: str,
    takeoff: datetime,
    landing: datetime,
    intervals: pd.DataFrame,
    horizon: tuple[datetime, datetime],
) -> list[Window]:
    """Pick the nearest no-flight days and shift the flight window onto them.

    A day qualifies when no logged flight took off on that local calendar day
    and no logged flight overlaps the shifted flight interval padded by the
    control margin. Days outside the span of the log are never used, because
    "nothing logged" there may only mean "not logged yet".

    Args:
        flight_id: Flight being controlled.
        takeoff: Flight takeoff (UTC).
        landing: Flight landing (UTC).
        intervals: Every logged interval, from
            :func:`droneradar.flights.logged_intervals`.
        horizon: First and last logged takeoff (UTC).

    Returns:
        Up to :data:`config.N_CONTROL_DAYS` windows, nearest day first.
    """
    flown_dates = {local_date(start) for start in intervals["start"]}
    margin = timedelta(minutes=config.CONTROL_MINUTES)
    windows: list[Window] = []
    offsets = [s * n for n in range(1, config.MAX_CONTROL_DAY_OFFSET + 1) for s in (1, -1)]
    for offset in offsets:
        start = shift_local_days(takeoff, offset)
        end = shift_local_days(landing, offset)
        if start < horizon[0] or end > horizon[1]:
            continue
        if local_date(start) in flown_dates:
            continue
        overlap = (intervals["start"] <= end + margin) & (intervals["end"] >= start - margin)
        if overlap.any():
            continue
        windows.append(
            Window(flight_id, f"ctrl_{local_date(start).isoformat()}", start, end, offset)
        )
        if len(windows) == config.N_CONTROL_DAYS:
            break
    return windows


def plan_windows(
    sample: pd.DataFrame, intervals: pd.DataFrame, control_days: bool = True
) -> list[Window]:
    """Build the flight window and control-day windows for every sampled flight.

    Args:
        sample: Sampled flights with ``takeoff_utc`` and ``landing_utc``.
        intervals: Every logged interval.
        control_days: Also plan the no-flight-day control windows.

    Returns:
        All windows, flight windows included.
    """
    margin = timedelta(minutes=config.CONTROL_MINUTES)
    horizon = (
        intervals["start"].min().to_pydatetime(),
        intervals["start"].max().to_pydatetime(),
    )
    windows: list[Window] = []
    for row in sample.itertuples():
        takeoff = row.takeoff_utc.to_pydatetime()
        landing = row.landing_utc.to_pydatetime()
        windows.append(Window(row.flight_id, FLIGHT_WINDOW, takeoff - margin, landing + margin, 0))
        if control_days:
            windows.extend(control_windows(row.flight_id, takeoff, landing, intervals, horizon))
    return windows


def volumes_for_window(
    client: Any, site: str, window: Window, index_dir: Path
) -> list[dict[str, Any]]:
    """Select the volumes whose scans can fall inside a window.

    A volume is named for its start time and runs until the next one starts,
    so the selection reaches back a few minutes before the window opens.

    Args:
        client: S3 client.
        site: Radar identifier.
        window: Window of interest.
        index_dir: Directory for cached listings.

    Returns:
        ``{"key", "size", "volume_start"}`` records in time order.
    """
    first = window.start - timedelta(minutes=config.VOLUME_LOOKBACK_MINUTES)
    day = first.replace(hour=0, minute=0, second=0, microsecond=0)
    selected: list[dict[str, Any]] = []
    while day <= window.end:
        for record in list_day(client, site, day, index_dir):
            started = nexrad_key_time(record["key"])
            if first <= started <= window.end:
                selected.append({**record, "volume_start": started})
        day += timedelta(days=1)
    return selected


def download(client: Any, key: str, size: int, dest: Path) -> bool:
    """Fetch one object unless a complete copy is already cached.

    Args:
        client: S3 client.
        key: Object key in the NEXRAD bucket.
        size: Expected size in bytes.
        dest: Local destination path.

    Returns:
        True if the object was downloaded, False if it was already cached.
    """
    if dest.exists() and dest.stat().st_size == size:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + ".part")
    client.download_file(config.NEXRAD_BUCKET, key, str(partial))
    partial.replace(dest)
    return True


def run(data_dir: Path, control_days: bool = True) -> None:
    """Plan and download every volume the analysis needs.

    Args:
        data_dir: Cache directory. Volumes go under ``radar/SITE/YYYYMMDD/``
            and the plan, one row per (flight, window, site, volume), is
            written to ``radar/plan.csv``.
        control_days: Also fetch the no-flight-day control windows.
    """
    flights_dir = data_dir / "flights"
    radar_dir = data_dir / "radar"
    sample = load_frame(flights_dir / "sample.csv")
    intervals = logged_intervals(
        load_frame(flights_dir / "socrata.csv"), load_frame(flights_dir / "arcgis_index.csv")
    )
    windows = plan_windows(sample, intervals, control_days)
    client = s3_client()
    rows: list[dict[str, Any]] = []
    for window in windows:
        for site in config.RADARS:
            for record in volumes_for_window(client, site, window, radar_dir / "index"):
                name = record["key"].rsplit("/", 1)[-1]
                rows.append(
                    {
                        "flight_id": window.flight_id,
                        "window_id": window.window_id,
                        "shift_days": window.shift_days,
                        "window_start_utc": iso_utc(window.start),
                        "window_end_utc": iso_utc(window.end),
                        "site": site,
                        "key": record["key"],
                        "size": record["size"],
                        "volume_start_utc": iso_utc(record["volume_start"]),
                        "local_path": str(
                            Path("radar") / site / f"{record['volume_start']:%Y%m%d}" / name
                        ),
                    }
                )
    plan = pd.DataFrame(rows)
    radar_dir.mkdir(parents=True, exist_ok=True)
    plan.to_csv(radar_dir / "plan.csv", index=False)
    unique = plan.drop_duplicates("key").sort_values("site", ascending=False)  # TMSY first
    log.info(
        "Plan: %d windows, %d unique volumes, %.2f GB",
        len(windows),
        len(unique),
        unique["size"].sum() / 1e9,
    )
    with ThreadPoolExecutor(max_workers=_DOWNLOAD_THREADS) as pool:
        fetched = list(
            pool.map(
                lambda row: download(
                    client, row.key, int(row.size), volume_root(data_dir) / row.local_path
                ),
                unique.itertuples(),
            )
        )
    log.info("Downloaded %d volumes, %d already cached", sum(fetched), len(fetched) - sum(fetched))
