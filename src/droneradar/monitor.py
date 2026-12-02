"""Live monitor: watch new radar volumes for suspected drone flights over New Orleans.

The monitor applies the experiment's strict point-echo criterion to every gate
inside the NOPD police district boundaries, then looks for a new cluster of
hits that persists across sweeps. The experiment found that the per-sweep
criterion alone does not separate drones from background, so every alert
carries a confidence that is grounded in the backtest, not in the alert's own
appearance.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests
from matplotlib.path import Path as Polygon
from numpy.typing import NDArray

from droneradar import config, flights, geometry, radar
from droneradar.detect import hit_cells
from droneradar.geometry import FloatArray
from droneradar.timeutil import iso_utc, nexrad_key_time

os.environ.setdefault("PYART_QUIET", "1")

log = logging.getLogger(__name__)

_SECTOR_MARGIN_DEG = 1.5
_SECTOR_MARGIN_GATES = 3
CALIBRATION_FILE = "monitor_calibration.json"


class CityMask:
    """Point-in-polygon test for "over New Orleans".

    Attributes:
        polygons: Outer rings of the boundary, each an ``(n, 2)`` array of
            ``lon, lat``.
    """

    def __init__(self, polygons: list[np.ndarray]) -> None:
        """Build the mask.

        Args:
            polygons: Outer rings, each an ``(n, 2)`` array of ``lon, lat``.
        """
        self.polygons = [np.asarray(ring, dtype=float)[:, :2] for ring in polygons]
        self._paths = [Polygon(ring) for ring in self.polygons]

    def contains(self, lats: FloatArray, lons: FloatArray) -> NDArray[np.bool_]:
        """Test which points fall inside the boundary.

        Args:
            lats: Latitudes, degrees north.
            lons: Longitudes, degrees east.

        Returns:
            Boolean array with the shape of the inputs.
        """
        points = np.column_stack([np.ravel(lons), np.ravel(lats)])
        inside = np.zeros(len(points), dtype=bool)
        for path in self._paths:
            inside |= path.contains_points(points)
        return inside.reshape(np.shape(lats))

    def vertices(self) -> tuple[FloatArray, FloatArray]:
        """Return every boundary vertex.

        Returns:
            Tuple of latitudes and longitudes.
        """
        stacked = np.vstack(self.polygons)
        return stacked[:, 1], stacked[:, 0]


def parse_boundary(geojson: dict[str, Any]) -> list[np.ndarray]:
    """Pull the outer rings out of a GeoJSON feature collection.

    Args:
        geojson: Feature collection of Polygon or MultiPolygon features.

    Returns:
        One ``(n, 2)`` array of ``lon, lat`` per outer ring. Holes are ignored.
    """
    rings: list[np.ndarray] = []
    for feature in geojson.get("features", []):
        shape = feature.get("geometry") or {}
        if shape.get("type") == "Polygon":
            rings.append(np.asarray(shape["coordinates"][0], dtype=float))
        elif shape.get("type") == "MultiPolygon":
            rings.extend(np.asarray(part[0], dtype=float) for part in shape["coordinates"])
    return rings


def load_boundary(data_dir: Path, session: requests.Session) -> list[np.ndarray]:
    """Load the NOPD police district boundaries, fetching them once.

    Args:
        data_dir: Cache directory; the file is kept under ``monitor/``.
        session: HTTP session used if the file is not cached yet.

    Returns:
        Outer rings of the eight districts.

    Raises:
        RuntimeError: If the source returns no polygons.
    """
    cache = data_dir / "monitor" / "police_districts.geojson"
    if not cache.exists():
        response = session.get(config.CITY_BOUNDARY_URL, params={"$limit": 100}, timeout=120)
        response.raise_for_status()
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(response.text, encoding="utf-8")
    rings = parse_boundary(json.loads(cache.read_text(encoding="utf-8")))
    if not rings:
        raise RuntimeError("city boundary source returned no polygons")
    return rings


@dataclass(frozen=True)
class SweepHits:
    """Strict-criterion hits over the city on one Doppler sweep.

    Attributes:
        time: Mean time of the sector's radials, seconds since the Unix epoch.
        elevation: Mean elevation of the sweep, degrees.
        lat: Latitude of each hit gate.
        lon: Longitude of each hit gate.
        dbz: Reflectivity of each hit gate, dBZ.
        velocity: Radial velocity of each hit gate, m/s.
    """

    time: float
    elevation: float
    lat: FloatArray
    lon: FloatArray
    dbz: FloatArray
    velocity: FloatArray


def _sector(site: config.RadarSite, mask: CityMask) -> tuple[float, float, float, float]:
    """Centre azimuth, half-width and surface-distance span of the city from a radar."""
    lats, lons = mask.vertices()
    azimuth, ground = geometry.azimuth_range(site.latitude, site.longitude, lats, lons)
    centre = float(np.degrees(np.angle(np.exp(1j * np.radians(azimuth)).mean())) % 360.0)
    half = float(np.abs(geometry.relative_azimuth(azimuth, centre)).max())
    return centre, half + _SECTOR_MARGIN_DEG, float(ground.min()), float(ground.max())


def scan_sweep(volume: Any, sweep: int, site: config.RadarSite, mask: CityMask) -> SweepHits:
    """Find strict-criterion hits over the city on one sweep.

    Args:
        volume: Py-ART radar object.
        sweep: Sweep index.
        site: Radar the volume came from.
        mask: City boundary.

    Returns:
        The hits, which may be empty.
    """
    centre, half, ground_lo, ground_hi = _sector(site, mask)
    rays = volume.get_slice(sweep)
    elevation = float(np.mean(volume.elevation["data"][rays]))
    rel = geometry.relative_azimuth(volume.azimuth["data"][rays], centre)
    order = np.argsort(rel)
    picked = rays.start + order[np.abs(rel[order]) <= half]
    ranges = volume.range["data"]
    spacing = float(ranges[1] - ranges[0])
    slants = geometry.slant_range_m([ground_lo, ground_hi], elevation, site.antenna_msl_m)
    bounds = geometry.gate_index(slants, float(ranges[0]), spacing)
    gates = slice(
        max(int(bounds[0]) - _SECTOR_MARGIN_GATES, 0),
        min(int(bounds[1]) + _SECTOR_MARGIN_GATES, ranges.size - 1) + 1,
    )
    empty = np.empty(0)
    moment = float(
        datetime.strptime(volume.time["units"].rsplit(" ", 1)[-1], "%Y-%m-%dT%H:%M:%SZ")
        .replace(tzinfo=UTC)
        .timestamp()
    )
    if picked.size == 0 or gates.stop <= gates.start:
        return SweepHits(moment, elevation, empty, empty, empty, empty)
    moment += float(np.mean(volume.time["data"][picked]))
    refl = np.ma.filled(
        volume.fields["reflectivity"]["data"][picked][:, gates].astype(np.float32), np.nan
    )
    velocity = np.ma.filled(
        volume.fields["velocity"]["data"][picked][:, gates].astype(np.float32), np.nan
    )
    ground = geometry.ground_range_m(ranges[gates], elevation, site.antenna_msl_m)
    lat, lon = geometry.gate_positions(
        site.latitude, site.longitude, volume.azimuth["data"][picked], ground
    )
    hits = hit_cells(refl, velocity, mask.contains(lat, lon), np.ones(refl.shape))["strict"]
    return SweepHits(
        time=moment,
        elevation=elevation,
        lat=lat[hits],
        lon=lon[hits],
        dbz=refl[hits].astype(float),
        velocity=velocity[hits].astype(float),
    )


def scan_volume(
    path: str, site_id: str, boundary: list[np.ndarray]
) -> tuple[str, list[SweepHits], str]:
    """Scan every low-tilt Doppler sweep of one volume for hits over the city.

    Args:
        path: Local path of the Level II file.
        site_id: Radar identifier.
        boundary: City boundary rings from :func:`load_boundary`.

    Returns:
        The path, the per-sweep hits in time order, and an error message
        (empty if the volume was read).
    """
    import pyart  # noqa: PLC0415  pylint: disable=import-outside-toplevel

    site = config.RADARS[site_id]
    mask = CityMask(boundary)
    try:
        volume = pyart.io.read_nexrad_archive(path, linear_interp=False)
    except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
        return path, [], f"{type(exc).__name__}: {exc}"
    fixed = np.round(volume.fixed_angle["data"], 1)
    lowest = np.unique(fixed)[: config.N_LOWEST_TILTS]
    sweeps = []
    for sweep in np.flatnonzero(np.isin(fixed, lowest)):
        rays = volume.get_slice(int(sweep))
        if "velocity" not in volume.fields:
            continue
        if np.ma.getmaskarray(volume.fields["velocity"]["data"][rays]).all():
            continue
        sweeps.append(scan_sweep(volume, int(sweep), site, mask))
    return path, sorted(sweeps, key=lambda item: item.time), ""


@dataclass(frozen=True)
class Cluster:
    """A new, persistent group of hits: one suspected flight.

    Attributes:
        time: Time of the sweep that completed the cluster, Unix seconds.
        lat: Mean latitude of the supporting hits.
        lon: Mean longitude of the supporting hits.
        sweeps_hit: Recent sweeps with a hit inside the cluster radius.
        sweeps_seen: Recent sweeps examined.
        peak_dbz: Strongest supporting hit, dBZ.
        mean_speed: Mean absolute radial velocity of the supporting hits, m/s.
    """

    time: float
    lat: float
    lon: float
    sweeps_hit: int
    sweeps_seen: int
    peak_dbz: float
    mean_speed: float


class Tracker:
    """Turns per-sweep hits from one radar into clusters and alerts."""

    def __init__(self) -> None:
        """Start with no history."""
        self._sweeps: deque[SweepHits] = deque()
        self._alerted: list[Cluster] = []

    def _split(self, now: float) -> tuple[list[SweepHits], list[SweepHits]]:
        """Split history into the recent window and the quiet window before it."""
        window = config.CLUSTER_WINDOW_MIN * 60.0
        quiet = config.CLUSTER_QUIET_MIN * 60.0
        recent = [s for s in self._sweeps if now - window <= s.time <= now]
        before = [s for s in self._sweeps if now - window - quiet <= s.time < now - window]
        return recent, before

    def armed(self, now: float) -> bool:
        """Report whether enough history exists to judge a spot as quiet.

        Args:
            now: Time of the latest sweep, Unix seconds.

        Returns:
            True once the quiet window holds enough sweeps.
        """
        return len(self._split(now)[1]) >= config.CLUSTER_MIN_QUIET_SWEEPS

    def add(self, sweep: SweepHits) -> list[Cluster]:
        """Add one sweep and return the clusters that are active at it.

        Args:
            sweep: Hits from the next sweep in time order.

        Returns:
            Active clusters, strongest support first, at most one per
            cluster radius. Empty until the tracker is armed.
        """
        self._sweeps.append(sweep)
        horizon = sweep.time - (config.CLUSTER_WINDOW_MIN + config.CLUSTER_QUIET_MIN + 5.0) * 60.0
        while self._sweeps and self._sweeps[0].time < horizon:
            self._sweeps.popleft()
        recent, before = self._split(sweep.time)
        if len(before) < config.CLUSTER_MIN_QUIET_SWEEPS or sweep.lat.size == 0:
            return []
        support = sum((_near_any(sweep, past) for past in recent), np.zeros(sweep.lat.size, int))
        quiet_hits = sum((_near_any(sweep, past) for past in before), np.zeros(sweep.lat.size, int))
        eligible = (support >= config.CLUSTER_MIN_SWEEPS) & (
            quiet_hits <= config.CLUSTER_MAX_QUIET_HITS
        )
        clusters: list[Cluster] = []
        taken = np.zeros(sweep.lat.size, dtype=bool)
        for i in np.lexsort((-sweep.dbz, -support)):
            if not eligible[i] or taken[i]:
                continue
            taken |= (
                geometry.local_distance_m(sweep.lat[i], sweep.lon[i], sweep.lat, sweep.lon)
                <= config.CLUSTER_RADIUS_M
            )
            clusters.append(_summarise(sweep, int(i), recent, int(support[i])))
        return clusters

    def new_alerts(self, clusters: list[Cluster]) -> list[Cluster]:
        """Filter clusters down to those not already alerted on.

        A cluster is dropped if an alert was raised within twice the cluster
        radius during the refractory period.

        Args:
            clusters: Output of :meth:`add`.

        Returns:
            Clusters to alert on now.
        """
        fresh = []
        for cluster in clusters:
            cutoff = cluster.time - config.ALERT_REFRACTORY_MIN * 60.0
            self._alerted = [past for past in self._alerted if past.time >= cutoff]
            repeat = any(
                geometry.local_distance_m(cluster.lat, cluster.lon, [past.lat], [past.lon])[0]
                <= 2.0 * config.CLUSTER_RADIUS_M
                for past in self._alerted
            )
            if not repeat:
                self._alerted.append(cluster)
                fresh.append(cluster)
        return fresh


def _near_any(sweep: SweepHits, past: SweepHits) -> NDArray[np.bool_]:
    """For each hit in a sweep, whether an earlier sweep has a hit close to it."""
    if past.lat.size == 0:
        return np.zeros(sweep.lat.size, dtype=bool)
    north = (sweep.lat[:, None] - past.lat[None, :]) * 110_850.0
    east = (
        (sweep.lon[:, None] - past.lon[None, :])
        * 111_320.0
        * np.cos(np.radians(sweep.lat))[:, None]
    )
    return (np.hypot(north, east) <= config.CLUSTER_RADIUS_M).any(axis=1)


def _summarise(sweep: SweepHits, seed: int, recent: list[SweepHits], support: int) -> Cluster:
    """Describe the cluster around one seed hit from its supporting hits."""
    lats, lons, dbz, speed = [], [], [], []
    for past in recent:
        if past.lat.size == 0:
            continue
        near = (
            geometry.local_distance_m(sweep.lat[seed], sweep.lon[seed], past.lat, past.lon)
            <= config.CLUSTER_RADIUS_M
        )
        lats.append(past.lat[near])
        lons.append(past.lon[near])
        dbz.append(past.dbz[near])
        speed.append(np.abs(past.velocity[near]))
    return Cluster(
        time=sweep.time,
        lat=float(np.concatenate(lats).mean()),
        lon=float(np.concatenate(lons).mean()),
        sweeps_hit=support,
        sweeps_seen=len(recent),
        peak_dbz=float(np.concatenate(dbz).max()),
        mean_speed=float(np.concatenate(speed).mean()),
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
            A probability, never below :data:`config.PRIOR_FLOOR`.
        """
        near = geometry.local_distance_m(lat, lon, self.lat, self.lon) <= config.PRIOR_RADIUS_M
        return float(max(self.duration_s[near].sum() / self.span_s, config.PRIOR_FLOOR))


def posterior(prior: float, likelihood_ratio: float) -> float:
    """Update a base rate with a likelihood ratio.

    Args:
        prior: Probability a drone is present before seeing the alert.
        likelihood_ratio: How many times likelier an alert is with a drone
            present than without.

    Returns:
        Probability a drone is present given the alert.
    """
    odds = prior / (1.0 - prior) * likelihood_ratio
    return odds / (1.0 + odds)


def confidence_label(probability: float) -> str:
    """Put a probability into words.

    Args:
        probability: Value from :func:`posterior`.

    Returns:
        ``"very low"``, ``"low"``, ``"moderate"`` or ``"high"``.
    """
    for limit, label in ((0.05, "very low"), (0.25, "low"), (0.60, "moderate")):
        if probability < limit:
            return label
    return "high"


def percent(probability: float) -> str:
    """Format a probability so that very small values stay readable.

    Args:
        probability: Value between 0 and 1.

    Returns:
        ``"<0.01%"`` below one in ten thousand, two decimals below 10%, and a
        whole percentage otherwise.
    """
    if probability < 1e-4:
        return "<0.01%"
    return f"{probability:.2%}" if probability < 0.1 else f"{probability:.0%}"


def confidence(
    cluster: Cluster, site_id: str, log_model: FlightLog, calibration: dict[str, Any]
) -> float:
    """Estimate the probability that a cluster is a logged-style NOPD flight.

    The base rate of logged flights launched near the spot is updated with
    the radar's backtest likelihood ratio (1 if there is no calibration).

    Args:
        cluster: The suspected flight.
        site_id: Radar that produced it.
        log_model: Flight log summary.
        calibration: Output of :func:`load_calibration`.

    Returns:
        A probability between 0 and 1.
    """
    record = calibration.get(site_id)
    ratio = float(record["likelihood_ratio"]) if record else 1.0
    return posterior(log_model.base_rate(cluster.lat, cluster.lon), ratio)


def near_known_site(cluster: Cluster, log_model: FlightLog) -> bool:
    """Report whether a cluster is close to a known NOPD launch site.

    Args:
        cluster: The suspected flight.
        log_model: Flight log summary.

    Returns:
        True if a known site lies within :data:`config.KNOWN_SITE_NEAR_M`.
    """
    nearest = log_model.nearest_site(cluster.lat, cluster.lon)
    return nearest is not None and nearest[1] <= config.KNOWN_SITE_NEAR_M


def load_calibration(results_dir: Path) -> dict[str, Any]:
    """Read the backtest calibration, if the backtest has been run.

    Args:
        results_dir: Directory holding the calibration file.

    Returns:
        Radar id mapped to its calibration record; empty if there is no file.
    """
    path = results_dir / CALIBRATION_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("radars", {})


def format_alert(
    cluster: Cluster, site_id: str, log_model: FlightLog, calibration: dict[str, Any]
) -> str:
    """Render one alert as text.

    Args:
        cluster: The suspected flight.
        site_id: Radar that produced it.
        log_model: Flight log summary, for known sites and the base rate.
        calibration: Output of :func:`load_calibration`.

    Returns:
        A multi-line alert giving the suspected location, whether it is near a
        known NOPD launch site, and the confidence with its basis.
    """
    record = calibration.get(site_id)
    prior = log_model.base_rate(cluster.lat, cluster.lon)
    ratio = float(record["likelihood_ratio"]) if record else 1.0
    chance = confidence(cluster, site_id, log_model, calibration)
    if record:
        low, high = record["likelihood_ratio_ci95"]
        basis = f"backtest likelihood ratio {ratio:.2f} (95% CI {low:.2f} to {high:.2f}"
        basis += "; not distinguishable from chance)" if low <= 1.0 <= high else ")"
    else:
        basis = "no backtest calibration found, likelihood ratio assumed 1"
    nearest = log_model.nearest_site(cluster.lat, cluster.lon)
    if nearest is None:
        where = "no known NOPD launch sites loaded"
    elif nearest[1] <= config.KNOWN_SITE_NEAR_M:
        where = (
            f"NEAR a known NOPD launch site: {nearest[1]:.0f} m from "
            f"{nearest[0].lat:.4f}, {nearest[0].lon:.4f} ({nearest[0].launches} logged launches)"
        )
    else:
        where = (
            f"not near a known NOPD launch site (nearest is {nearest[1] / 1000:.1f} km away, "
            f"{nearest[0].launches} logged launches)"
        )
    stamp = iso_utc(datetime.fromtimestamp(cluster.time, UTC))
    return "\n".join(
        [
            f"=== SUSPECTED DRONE FLIGHT {stamp} ===",
            f"Radar:       {site_id}, hits on {cluster.sweeps_hit} of {cluster.sweeps_seen} "
            f"Doppler sweeps in the last {config.CLUSTER_WINDOW_MIN:.0f} min",
            f"Location:    {cluster.lat:.5f}, {cluster.lon:.5f} "
            f"(within about {config.CLUSTER_RADIUS_M:.0f} m)",
            f"Echo:        peak {cluster.peak_dbz:.1f} dBZ, "
            f"mean radial speed {cluster.mean_speed:.1f} m/s",
            f"NOPD site:   {where}",
            f"Confidence:  {percent(chance)} ({confidence_label(chance)}); "
            f"base rate {percent(prior)} x {basis}",
        ]
    )


def emit(text: str) -> None:
    """Print an alert to standard output.

    Alerts are the program's output, so they go to stdout; diagnostics go to
    the log.

    Args:
        text: Alert text.
    """
    sys.stdout.write(text + "\n\n")
    sys.stdout.flush()


def load_flight_log(data_dir: Path, session: requests.Session) -> FlightLog:
    """Load the Socrata flight log from cache, fetching it if needed.

    Args:
        data_dir: Cache directory.
        session: HTTP session used if the log is not cached.

    Returns:
        The flight log summary.
    """
    cache = data_dir / "flights" / "socrata.csv"
    if cache.exists():
        return FlightLog(flights.load_frame(cache))
    frame = flights.fetch_socrata(session)
    cache.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(cache, index=False)
    return FlightLog(frame)


class Monitor:
    """Polls the bucket and feeds new volumes through the trackers."""

    def __init__(self, data_dir: Path, results_dir: Path) -> None:
        """Load the boundary, flight log and calibration.

        Args:
            data_dir: Cache directory; volumes are kept under ``monitor/``.
            results_dir: Directory holding the backtest calibration.
        """
        self.data_dir = data_dir
        with requests.Session() as session:
            self.boundary = load_boundary(data_dir, session)
            self.flight_log = load_flight_log(data_dir, session)
        self.calibration = load_calibration(results_dir)
        self.client = radar.s3_client()
        self.trackers = {site_id: Tracker() for site_id in config.RADARS}
        self.seen: set[str] = set()
        self.alerts = 0
        self.suppressed = 0
        self.min_confidence = 0.0
        self.near_only = False

    def poll(self, now: datetime) -> None:
        """Process every volume that has appeared since the last poll.

        Args:
            now: Current time (UTC).
        """
        since = now - timedelta(minutes=config.MONITOR_PRIME_MIN)
        for site_id in config.RADARS:
            records = []
            for day in sorted({since.date(), now.date()}):
                moment = datetime(day.year, day.month, day.day, tzinfo=UTC)
                records.extend(radar.list_day_live(self.client, site_id, moment))
            fresh = [
                record
                for record in sorted(records, key=lambda item: item["key"])
                if record["key"] not in self.seen and nexrad_key_time(record["key"]) >= since
            ]
            for record in fresh:
                self.seen.add(record["key"])
                self._process(site_id, record, now)
            self._prune(site_id, now)

    def watch(self, interval_s: float, once: bool) -> None:
        """Poll until interrupted, printing alerts as they arise.

        Args:
            interval_s: Seconds between polls.
            once: Process what is available now and return.
        """
        log.info(
            "Monitoring %s over %d boundary polygons; %d known NOPD launch sites; calibration: %s",
            "/".join(config.RADARS),
            len(self.boundary),
            len(self.flight_log.sites),
            "loaded" if self.calibration else "none (run `drone-radar backtest`)",
        )
        try:
            while True:
                self.poll(datetime.now(UTC))
                if once:
                    break
                time.sleep(interval_s)
        except KeyboardInterrupt:
            log.info("Stopped")
        log.info("Alerts printed: %d (suppressed by filters: %d)", self.alerts, self.suppressed)

    def _process(self, site_id: str, record: dict[str, Any], now: datetime) -> None:
        """Download one volume, scan it and print any new alerts."""
        dest = self.data_dir / "monitor" / site_id / record["key"].rsplit("/", 1)[-1]
        radar.download(self.client, record["key"], int(record["size"]), dest)
        _, sweeps, error = scan_volume(str(dest), site_id, self.boundary)
        if error:
            log.warning("Could not read %s: %s", dest.name, error)
            return
        tracker = self.trackers[site_id]
        oldest = now.timestamp() - config.ALERT_MAX_AGE_MIN * 60.0
        for sweep in sweeps:
            for cluster in tracker.new_alerts(tracker.add(sweep)):
                if cluster.time < oldest:
                    continue
                chance = confidence(cluster, site_id, self.flight_log, self.calibration)
                if chance < self.min_confidence or (
                    self.near_only and not near_known_site(cluster, self.flight_log)
                ):
                    self.suppressed += 1
                    continue
                self.alerts += 1
                emit(format_alert(cluster, site_id, self.flight_log, self.calibration))
        log.info(
            "%s: %d Doppler sweeps, %d hit gates over the city",
            dest.name,
            len(sweeps),
            sum(sweep.lat.size for sweep in sweeps),
        )

    def _prune(self, site_id: str, now: datetime) -> None:
        """Delete this monitor's own cached volumes once they are no longer needed."""
        cutoff = now - timedelta(minutes=config.MONITOR_RETAIN_MIN)
        for path in (self.data_dir / "monitor" / site_id).glob(f"{site_id}*"):
            try:
                if nexrad_key_time(path.name) < cutoff:
                    path.unlink()
            except ValueError:
                continue


def run(
    data_dir: Path,
    results_dir: Path,
    *,
    interval_s: float = config.MONITOR_INTERVAL_S,
    once: bool = False,
    min_confidence: float = 0.0,
    near_only: bool = False,
) -> None:
    """Watch the radar bucket and print an alert for each suspected flight.

    Args:
        data_dir: Cache directory.
        results_dir: Directory holding the backtest calibration.
        interval_s: Seconds between polls.
        once: Process what is available now and return.
        min_confidence: Print only alerts at or above this probability.
        near_only: Print only alerts near a known NOPD launch site.
    """
    watcher = Monitor(data_dir, results_dir)
    watcher.min_confidence = min_confidence
    watcher.near_only = near_only
    watcher.watch(interval_s, once)
