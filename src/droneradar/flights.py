"""Flight log access: Socrata attributes, ArcGIS index and paths, sampling."""

from __future__ import annotations

import io
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

from droneradar import config, geometry
from droneradar.timeutil import from_epoch_ms, iso_utc, parse_naive

log = logging.getLogger(__name__)

_TIMEOUT_S = 120
_PAGE = 1000
_PAUSE_S = 0.3


def fetch_socrata(session: requests.Session) -> pd.DataFrame:
    """Download the approved columns of the NOPD flight log.

    Only the columns in :data:`config.SOCRATA_COLUMNS` are requested, so
    incident IDs and activity summaries never reach disk.

    Args:
        session: HTTP session to use.

    Returns:
        One row per logged flight with ``takeoff_utc`` and ``landing_utc``
        added as timezone-aware UTC timestamps.
    """
    response = session.get(
        config.SOCRATA_RESOURCE_URL,
        params={
            "$select": ",".join(config.SOCRATA_COLUMNS),
            "$order": "takeoff_datetime",
            "$limit": 50000,
        },
        timeout=_TIMEOUT_S,
    )
    response.raise_for_status()
    frame = pd.read_csv(io.StringIO(response.text), dtype={"flight_id": str, "serial": str})
    for source, target in (
        ("takeoff_datetime", "takeoff_utc"),
        ("landing_datetime", "landing_utc"),
    ):
        frame[target] = [
            parse_naive(text, config.SOCRATA_TZ) if isinstance(text, str) else pd.NaT
            for text in frame[source]
        ]
        frame[target] = pd.to_datetime(frame[target], utc=True)
    log.info("Socrata: %d flights", len(frame))
    return frame


def _arcgis_query(session: requests.Session, params: dict[str, Any]) -> dict[str, Any]:
    """Run one query against the flight layer and return the decoded body."""
    response = session.get(
        f"{config.ARCGIS_LAYER_URL}/query", params={**params, "f": "json"}, timeout=_TIMEOUT_S
    )
    response.raise_for_status()
    body = response.json()
    if "error" in body:
        raise RuntimeError(f"ArcGIS error: {body['error']}")
    return body


def fetch_arcgis_index(session: requests.Session) -> pd.DataFrame:
    """Download takeoff, landing and path length for every flight on the layer.

    No geometry and no pilot field is requested.

    Args:
        session: HTTP session to use.

    Returns:
        One row per flight with UTC ``takeoff_utc`` and ``landing_utc``.
    """
    rows: list[dict[str, Any]] = []
    while True:
        body = _arcgis_query(
            session,
            {
                "where": "1=1",
                "outFields": ",".join(config.ARCGIS_INDEX_FIELDS),
                "returnGeometry": "false",
                "orderByFields": "takeoff ASC,ObjectId ASC",
                "resultOffset": len(rows),
                "resultRecordCount": _PAGE,
            },
        )
        features = body.get("features", [])
        rows.extend(feature["attributes"] for feature in features)
        if not features or not body.get("exceededTransferLimit"):
            break
        time.sleep(_PAUSE_S)
    frame = pd.DataFrame(rows)
    for source, target in (("takeoff", "takeoff_utc"), ("landing", "landing_utc")):
        frame[target] = pd.to_datetime(
            [from_epoch_ms(ms) if pd.notna(ms) else pd.NaT for ms in frame[source]], utc=True
        )
    log.info("ArcGIS: %d flights", len(frame))
    return frame


def fetch_layer_info(session: requests.Session) -> dict[str, Any]:
    """Read the layer description needed to judge its geometry and time basis.

    Args:
        session: HTTP session to use.

    Returns:
        Geometry type, Z and M flags, declared time reference and edit date.
    """
    response = session.get(config.ARCGIS_LAYER_URL, params={"f": "json"}, timeout=_TIMEOUT_S)
    response.raise_for_status()
    body = response.json()
    edited = (body.get("editingInfo") or {}).get("dataLastEditDate")
    return {
        "geometry_type": body.get("geometryType"),
        "has_z": bool(body.get("hasZ")),
        "has_m": bool(body.get("hasM")),
        "date_time_reference": (body.get("dateFieldsTimeReference") or {}).get("timeZone"),
        "data_last_edit_utc": iso_utc(from_epoch_ms(edited)) if edited else None,
        "field_names": [field["name"] for field in body.get("fields", [])],
    }


def fetch_path(session: requests.Session, object_id: int) -> list[list[list[float]]]:
    """Download the full path geometry of one flight.

    Z and M values are requested explicitly so that their absence is a finding
    rather than an artefact of the query.

    Args:
        session: HTTP session to use.
        object_id: ``ObjectId`` of the flight on the layer.

    Returns:
        The polyline as a list of parts, each a list of vertices. A vertex is
        ``[lon, lat]`` plus any Z or M value the server returned.
    """
    body = _arcgis_query(
        session,
        {
            "objectIds": object_id,
            "outFields": "ObjectId,flight_id",
            "returnGeometry": "true",
            "returnZ": "true",
            "returnM": "true",
            "outSR": 4326,
        },
    )
    features = body.get("features", [])
    if not features or "geometry" not in features[0]:
        return []
    return features[0]["geometry"].get("paths", [])


def timezone_check(socrata: pd.DataFrame, arcgis: pd.DataFrame) -> dict[str, Any]:
    """Compare Socrata wall-clock times with the ArcGIS UTC epoch times.

    The Socrata columns carry no offset. For every flight present in both
    sources this measures the gap between the Socrata value read as UTC and
    the ArcGIS instant. A gap near zero in every month means the Socrata
    values are UTC; a gap of -6 h in winter and -5 h in summer would mean
    US Central.

    Args:
        socrata: Output of :func:`fetch_socrata`.
        arcgis: Output of :func:`fetch_arcgis_index`.

    Returns:
        Number of flights compared, the median gap in hours overall and by
        month, the largest absolute gap in minutes, and the verdict.
    """
    merged = socrata.merge(arcgis, on="flight_id", suffixes=("_soc", "_arc"))
    naive = pd.to_datetime(merged["takeoff_datetime"])
    as_utc = naive.dt.tz_localize("UTC")
    gap_h = (as_utc - merged["takeoff_utc_arc"]).dt.total_seconds() / 3600.0
    month = merged["takeoff_utc_arc"].dt.strftime("%Y-%m")
    by_month = gap_h.groupby(month).median().round(3).to_dict()
    median = float(gap_h.median())
    if abs(median) < 0.1 and all(abs(v) < 0.1 for v in by_month.values()):
        verdict = "UTC"
    elif all(-6.1 < v < -4.9 for v in by_month.values()):
        verdict = "America/Chicago"
    else:
        verdict = "undetermined"
    return {
        "flights_compared": len(merged),
        "median_gap_hours": round(median, 4),
        "median_gap_hours_by_month": by_month,
        "max_abs_gap_minutes": round(float(gap_h.abs().max() * 60.0), 2),
        "verdict": verdict,
    }


def sample_flights(
    socrata: pd.DataFrame, arcgis: pd.DataFrame, everything: bool = False
) -> pd.DataFrame:
    """Draw the analysis sample, favouring long paths.

    Candidates are flights present in both sources that lasted at least
    :data:`config.MIN_FLIGHT_SECONDS`. Flights are drawn without replacement
    with probability proportional to path length, using a fixed seed.

    Args:
        socrata: Output of :func:`fetch_socrata`.
        arcgis: Output of :func:`fetch_arcgis_index`.
        everything: Skip sampling and return every flight on the path layer
            that has a path and a positive duration, whether or not Socrata
            also lists it.

    Returns:
        The sampled flights, sorted by takeoff. Takeoff and landing instants
        come from ArcGIS (millisecond resolution); the Socrata values, which
        are truncated to the minute, are kept alongside for comparison.
    """
    merged = arcgis.merge(
        socrata[
            [
                "flight_id",
                "serial",
                "latitude",
                "longitude",
                "total_flight_time",
                "deployment_purpose",
                "takeoff_utc",
                "landing_utc",
            ]
        ].rename(
            columns={"takeoff_utc": "socrata_takeoff_utc", "landing_utc": "socrata_landing_utc"}
        ),
        on="flight_id",
        how="left" if everything else "inner",
    )
    duration = (merged["landing_utc"] - merged["takeoff_utc"]).dt.total_seconds()
    merged["duration_s"] = duration
    eligible = merged[
        (duration >= config.MIN_FLIGHT_SECONDS)
        & (merged["total_flight_time"] >= config.MIN_FLIGHT_SECONDS)
        & (merged["Shape__Length"] > 0)
    ].reset_index(drop=True)
    if everything:
        usable = merged[(duration > 0) & (merged["Shape__Length"] > 0)]
        log.info("Using all %d flights that have a path", len(usable))
        return usable.sort_values("takeoff_utc").reset_index(drop=True)
    weights = eligible["Shape__Length"].to_numpy(dtype=float)
    rng = np.random.default_rng(config.SAMPLE_SEED)
    count = min(config.SAMPLE_SIZE, len(eligible))
    picked = rng.choice(len(eligible), size=count, replace=False, p=weights / weights.sum())
    sample = eligible.iloc[np.sort(picked)].sort_values("takeoff_utc").reset_index(drop=True)
    log.info("Sampled %d of %d eligible flights", len(sample), len(eligible))
    return sample


def run(data_dir: Path, everything: bool = False) -> None:
    """Fetch the flight log, choose flights and cache their path geometry.

    Path fetching resumes from any paths already cached.

    Args:
        data_dir: Cache directory; files are written under ``flights/``.
        everything: Use every flight that has a path instead of a sample.
    """
    out = data_dir / "flights"
    out.mkdir(parents=True, exist_ok=True)
    cache = out / "paths.json"
    paths: dict[str, list[list[list[float]]]] = (
        json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
    )
    with requests.Session() as session:
        socrata = fetch_socrata(session)
        arcgis = fetch_arcgis_index(session)
        sample = sample_flights(socrata, arcgis, everything)
        socrata.to_csv(out / "socrata.csv", index=False)
        arcgis.to_csv(out / "arcgis_index.csv", index=False)
        sample.to_csv(out / "sample.csv", index=False)
        try:
            for count, row in enumerate(sample.itertuples(), start=1):
                if row.flight_id not in paths:
                    paths[row.flight_id] = fetch_path(session, int(row.ObjectId))
                    time.sleep(_PAUSE_S)
                if count % 100 == 0:
                    _save_paths(cache, paths)
                    log.info("Paths: %d of %d", count, len(sample))
        finally:
            # Also on a failed fetch, so the next run resumes from every path fetched.
            _save_paths(cache, paths)
    log.info("Wrote flight cache to %s", out)


def _save_paths(cache: Path, paths: dict[str, list[list[list[float]]]]) -> None:
    """Write the path cache under a temporary name, then rename it into place."""
    partial = cache.with_name(cache.name + ".part")
    partial.write_text(json.dumps(paths), encoding="utf-8")
    partial.replace(cache)


def load_frame(path: Path) -> pd.DataFrame:
    """Read a cached flight table, restoring UTC timestamp columns.

    Args:
        path: CSV written by :func:`run`.

    Returns:
        The table with every ``*_utc`` column parsed as UTC.
    """
    frame = pd.read_csv(path, dtype={"flight_id": str, "serial": str})
    for column in frame.columns:
        if column.endswith("_utc"):
            frame[column] = pd.to_datetime(frame[column], utc=True, format="ISO8601")
    return frame


def load_paths(data_dir: Path) -> dict[str, list[np.ndarray]]:
    """Read cached path geometry.

    Args:
        data_dir: Cache directory used by :func:`run`.

    Returns:
        Flight id mapped to a list of ``(n, 2)`` arrays of ``lon, lat``.
    """
    raw = json.loads((data_dir / "flights" / "paths.json").read_text(encoding="utf-8"))
    return {
        flight_id: [np.asarray(part, dtype=float)[:, :2] for part in parts if len(part) > 0]
        for flight_id, parts in raw.items()
    }


def logged_intervals(socrata: pd.DataFrame, arcgis: pd.DataFrame) -> pd.DataFrame:
    """List every logged flight interval from either source.

    Socrata times are truncated to the minute, so their intervals are widened
    by one minute at the landing end.

    Args:
        socrata: Output of :func:`fetch_socrata` or its cached copy.
        arcgis: Output of :func:`fetch_arcgis_index` or its cached copy.

    Returns:
        Columns ``flight_id``, ``start`` and ``end`` as UTC timestamps.
    """
    from_arc = arcgis[["flight_id", "takeoff_utc", "landing_utc"]].rename(
        columns={"takeoff_utc": "start", "landing_utc": "end"}
    )
    only_soc = socrata[~socrata["flight_id"].isin(arcgis["flight_id"])]
    from_soc = only_soc[["flight_id", "takeoff_utc", "landing_utc"]].rename(
        columns={"takeoff_utc": "start", "landing_utc": "end"}
    )
    from_soc = from_soc.assign(end=from_soc["end"] + pd.Timedelta(minutes=1))
    both = pd.concat([from_arc, from_soc], ignore_index=True).dropna(subset=["start"])
    both["end"] = both["end"].fillna(both["start"])
    return both


def logged_epochs(flights_dir: Path) -> pd.DataFrame:
    """Load every logged flight interval from the cache as Unix seconds.

    Args:
        flights_dir: Directory holding ``socrata.csv`` and ``arcgis_index.csv``.

    Returns:
        Columns ``flight_id``, ``start`` and ``end``, the last two in seconds
        since the Unix epoch.
    """
    intervals = logged_intervals(
        load_frame(flights_dir / "socrata.csv"), load_frame(flights_dir / "arcgis_index.csv")
    )
    return intervals.assign(
        start=intervals["start"].map(pd.Timestamp.timestamp),
        end=intervals["end"].map(pd.Timestamp.timestamp),
    )


@dataclass(frozen=True)
class LaunchSite:
    """A spot the public log shows repeated NOPD launches from.

    Attributes:
        lat: Mean latitude of the logged takeoff points.
        lon: Mean longitude of the logged takeoff points.
        launches: Number of logged launches.
    """

    lat: float
    lon: float
    launches: int


class FlightLog:
    """What the public flight log says about where and how often NOPD flies."""

    def __init__(self, socrata: pd.DataFrame) -> None:
        """Summarise the log.

        Args:
            socrata: Output of :func:`droneradar.flights.fetch_socrata` or its
                cached copy.
        """
        located = socrata.dropna(subset=["latitude", "longitude"])
        self.lat = located["latitude"].to_numpy(dtype=float)
        self.lon = located["longitude"].to_numpy(dtype=float)
        self.duration_s = located["total_flight_time"].fillna(0.0).to_numpy(dtype=float)
        span = socrata["takeoff_utc"].max() - socrata["takeoff_utc"].min()
        self.span_s = max(span.total_seconds(), 1.0)
        grid = config.KNOWN_SITE_GRID_DEG
        cells = located.assign(
            cell_lat=(located["latitude"] / grid).round(),
            cell_lon=(located["longitude"] / grid).round(),
        ).groupby(["cell_lat", "cell_lon"])
        self.sites = [
            LaunchSite(
                float(group["latitude"].mean()), float(group["longitude"].mean()), len(group)
            )
            for _, group in cells
            if len(group) >= config.KNOWN_SITE_MIN_LAUNCHES
        ]

    def nearest_site(self, lat: float, lon: float) -> tuple[LaunchSite, float] | None:
        """Find the nearest known launch site.

        Args:
            lat: Latitude, degrees north.
            lon: Longitude, degrees east.

        Returns:
            The site and its distance in metres, or None if the log has none.
        """
        if not self.sites:
            return None
        distance = geometry.local_distance_m(
            lat, lon, [site.lat for site in self.sites], [site.lon for site in self.sites]
        )
        best = int(np.argmin(distance))
        return self.sites[best], float(distance[best])

    def base_rate(self, lat: float, lon: float) -> float:
        """Share of the log's span with a logged flight launched near a point.

        Args:
            lat: Latitude, degrees north.
            lon: Longitude, degrees east.

        Returns:
            A probability, never below :data:`config.PRIOR_FLOOR` and never
            above one minus it. Durations are summed without merging flights
            that overlap, so the sum is capped: a share cannot reach 1, and a
            base rate of 1 has no odds to update.
        """
        near = geometry.local_distance_m(lat, lon, self.lat, self.lon) <= config.PRIOR_RADIUS_M
        share = self.duration_s[near].sum() / self.span_s
        return float(min(max(share, config.PRIOR_FLOOR), 1.0 - config.PRIOR_FLOOR))


def load_flight_log(
    data_dir: Path, session: requests.Session, max_age_s: float | None = None
) -> FlightLog:
    """Load the Socrata flight log for the monitor, refreshing a stale copy.

    The monitor keeps its own copy under ``monitor/``, so refreshing it never
    changes the ``flights/socrata.csv`` that the experiment steps were run on.
    If the log cannot be fetched, the newest copy on disk is used instead.

    Args:
        data_dir: Cache directory.
        session: HTTP session used when the log has to be fetched.
        max_age_s: Fetch again if the monitor's copy is older than this many
            seconds; None accepts a copy of any age.

    Returns:
        The flight log summary.

    Raises:
        requests.RequestException: If the fetch fails and no copy is on disk.
        ValueError: If the fetch returns no flights and no copy is on disk.
        KeyError: If the fetch returns a table without the expected columns
            and no copy is on disk.
    """
    cache = data_dir / "monitor" / "flight_log.csv"
    limit_s = float("inf") if max_age_s is None else max_age_s
    if cache.exists() and time.time() - cache.stat().st_mtime <= limit_s:
        return FlightLog(load_frame(cache))
    try:
        frame = fetch_socrata(session)
        if frame.empty:
            raise ValueError("the flight log source returned no flights")
    except (requests.RequestException, ValueError, KeyError) as exc:
        fallback = cache if cache.exists() else data_dir / "flights" / "socrata.csv"
        if not fallback.exists():
            raise
        log.warning(
            "Could not refresh the flight log (%s: %s); using %s", type(exc).__name__, exc, fallback
        )
        return FlightLog(load_frame(fallback))
    cache.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(cache, index=False)
    return FlightLog(load_frame(cache))
