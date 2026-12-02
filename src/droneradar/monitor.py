"""Live monitor: watch new radar volumes for suspected drone flights over New Orleans.

Each new volume is resampled onto a fixed grid over the city, every gate is
scored by the trained model against that gate's own recent past, and a new,
persistent cluster of high scores raises an alert. Detection is suspended
while there is precipitation over the city. Every alert carries a confidence
grounded in the model's held-out test, not in the alert's own appearance.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

from droneradar import config, flights, geometry, radar
from droneradar.grids import FeatureStream, Sector, build_sector, scan_volume, sweep_hits
from droneradar.model import MODEL_FILE, Logistic
from droneradar.timeutil import iso_utc, nexrad_key_time
from droneradar.tracking import CityMask, Cluster, Tracker, load_boundary

os.environ.setdefault("PYART_QUIET", "1")

log = logging.getLogger(__name__)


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
    the radar's held-out likelihood ratio (1 if there is no calibration).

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
    """Read the per-radar model records, if the model step has been run.

    Args:
        results_dir: Directory holding the calibration file.

    Returns:
        Radar id mapped to its calibration record; empty if there is no file.
    """
    path = results_dir / MODEL_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("radars", {})


_COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def beam_band(cluster: Cluster, site_id: str) -> tuple[float, float]:
    """Height band the radar beam sampled at a cluster's location.

    The radar cannot place a target within its beam, so the band between the
    bottom of the lowest contributing tilt and the top of the highest is the
    most that can be said about height.

    Args:
        cluster: The suspected flight.
        site_id: Radar that produced it.

    Returns:
        Lowest and highest height above mean sea level, metres.
    """
    site = config.RADARS[site_id]
    _, ground = geometry.azimuth_range(site.latitude, site.longitude, cluster.lat, cluster.lon)
    half = site.beamwidth_deg / 2.0
    tilts = cluster.tilts or (site.lowest_tilt_deg,)
    edges = []
    for tilt, offset in ((min(tilts), -half), (max(tilts), half)):
        slant = geometry.slant_range_m(ground, tilt, site.antenna_msl_m)
        edges.append(float(geometry.beam_height_m(slant, tilt + offset, site.antenna_msl_m)[0]))
    return max(edges[0], 0.0), edges[1]


def describe_height(cluster: Cluster, site_id: str) -> str:
    """Say what the radar can tell about a cluster's height.

    Args:
        cluster: The suspected flight.
        site_id: Radar that produced it.

    Returns:
        The beam's height band at that range and the tilts it comes from.
    """
    low, high = beam_band(cluster, site_id)
    tilts = cluster.tilts or (config.RADARS[site_id].lowest_tilt_deg,)
    angles = " and ".join(f"{tilt:.1f}" for tilt in tilts)
    return (
        f"between about {low:.0f} and {high:.0f} m above sea level "
        f"(beam of the {angles} degree tilt{'s' if len(tilts) > 1 else ''} at this range; "
        "not resolved further)"
    )


def describe_velocity(cluster: Cluster) -> str:
    """Say what the radar measured about a cluster's speed.

    Args:
        cluster: The suspected flight.

    Returns:
        The Doppler radial velocity and the apparent ground speed, if any.
    """
    toward = "toward" if cluster.radial_velocity < 0 else "away from"
    radial = (
        f"radial {abs(cluster.radial_velocity):.1f} m/s {toward} the radar "
        f"(mean of hits; mean radial speed {cluster.mean_speed:.1f} m/s)"
    )
    if np.isnan(cluster.track_speed):
        return f"{radial}; ground speed not estimated"
    return f"{radial}; apparent ground speed {cluster.track_speed:.1f} m/s"


def describe_direction(cluster: Cluster) -> str:
    """Say which way a cluster's hits moved between sweeps.

    Args:
        cluster: The suspected flight.

    Returns:
        A heading with a compass point, or a statement that the hits did not
        move by more than the radar can resolve.
    """
    if np.isnan(cluster.track_heading):
        return "not estimated"
    if cluster.track_speed < config.TRACK_MIN_SPEED:
        return "no movement resolved (hits stayed within about one gate)"
    point = _COMPASS[int((cluster.track_heading + 22.5) // 45) % 8]
    return f"heading {cluster.track_heading:.0f} degrees ({point}), from how the hits moved"


def alert_record(
    cluster: Cluster, site_id: str, log_model: FlightLog, calibration: dict[str, Any]
) -> dict[str, Any]:
    """Flatten one alert into a row for the alert log.

    Args:
        cluster: The suspected flight.
        site_id: Radar that produced it.
        log_model: Flight log summary.
        calibration: Output of :func:`load_calibration`.

    Returns:
        Time, radar, location, height band, velocities, heading, echo
        strength, known-site proximity and confidence.
    """
    low, high = beam_band(cluster, site_id)
    nearest = log_model.nearest_site(cluster.lat, cluster.lon)
    return {
        "time_utc": iso_utc(datetime.fromtimestamp(cluster.time, UTC)),
        "radar": site_id,
        "latitude": round(cluster.lat, 5),
        "longitude": round(cluster.lon, 5),
        "height_low_m": round(low),
        "height_high_m": round(high),
        "radial_velocity_m_s": round(cluster.radial_velocity, 2),
        "ground_speed_m_s": round(cluster.track_speed, 2),
        "heading_deg": round(cluster.track_heading, 1),
        "peak_dbz": round(cluster.peak_dbz, 1),
        "sweeps_hit": cluster.sweeps_hit,
        "sweeps_seen": cluster.sweeps_seen,
        "near_known_site": near_known_site(cluster, log_model),
        "known_site_distance_m": round(nearest[1]) if nearest else "",
        "confidence": round(confidence(cluster, site_id, log_model, calibration), 6),
    }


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
        A multi-line alert giving the suspected location, height band,
        velocity and direction, whether it is near a known NOPD launch site,
        and the confidence with its basis.
    """
    record = calibration.get(site_id)
    prior = log_model.base_rate(cluster.lat, cluster.lon)
    ratio = float(record["likelihood_ratio"]) if record else 1.0
    chance = confidence(cluster, site_id, log_model, calibration)
    if record:
        low, high = record["likelihood_ratio_ci95"]
        basis = f"held-out likelihood ratio {ratio:.2f} (95% CI {low:.2f} to {high:.2f}"
        basis += "; not distinguishable from chance)" if low <= 1.0 <= high else ")"
    else:
        basis = "no model calibration found, likelihood ratio assumed 1"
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
            f"Echo:        peak {cluster.peak_dbz:.1f} dBZ",
            f"Height:      {describe_height(cluster, site_id)}",
            f"Velocity:    {describe_velocity(cluster)}",
            f"Direction:   {describe_direction(cluster)}",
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


class RadarState:
    """Per-radar state of the live monitor.

    Attributes:
        model: Fitted gate model.
        threshold: Score a gate must exceed to count as a hit.
        stream: Rolling per-gate baseline.
        tracker: Cluster tracker.
        sectors: Sector grid per tilt.
    """

    def __init__(self, record: dict[str, Any]) -> None:
        """Set up from one radar's entry in the model file.

        Args:
            record: The radar's record, holding ``model`` and ``threshold``.
        """
        self.model = Logistic.from_dict(record["model"])
        self.threshold = float(record["threshold"])
        self.stream = FeatureStream()
        self.tracker = Tracker()
        self.sectors: dict[float, Sector] = {}

    def clusters(self, grid: Any, site: config.RadarSite, mask: CityMask) -> list[Cluster]:
        """Score one sweep and return the clusters that are new enough to alert on.

        Args:
            grid: The sweep on its sector grid.
            site: Radar site.
            mask: City boundary.

        Returns:
            Clusters not already alerted on; empty until a baseline exists.
        """
        result = self.stream.push(grid)
        if result is None:
            return []
        if grid.tilt not in self.sectors:
            self.sectors[grid.tilt] = build_sector(site, mask, grid.tilt)
        sector = self.sectors[grid.tilt]
        if sector.lat.shape != grid.refl.shape:
            return []
        features, usable = result
        hit = np.where(usable & sector.in_city, self.model.score(features), 0.0) > self.threshold
        sweep = sweep_hits(grid, sector, hit)
        return self.tracker.new_alerts(self.tracker.add(sweep))


class Monitor:
    """Polls the bucket and feeds new volumes through the model and trackers."""

    def __init__(self, data_dir: Path, results_dir: Path) -> None:
        """Load the boundary, flight log and trained model.

        Args:
            data_dir: Cache directory; volumes are kept under ``monitor/``.
            results_dir: Directory holding the model file.

        Raises:
            RuntimeError: If the model file is missing.
        """
        self.data_dir = data_dir
        self.calibration = load_calibration(results_dir)
        if not self.calibration:
            raise RuntimeError(
                f"{results_dir / MODEL_FILE} not found or empty; run `drone-radar model` first"
            )
        with requests.Session() as session:
            self.boundary = load_boundary(data_dir, session)
            self.flight_log = load_flight_log(data_dir, session)
        self.mask = CityMask(self.boundary)
        self.client = radar.s3_client()
        self.states = {site_id: RadarState(record) for site_id, record in self.calibration.items()}
        self.seen: set[str] = set()
        self.alerts = 0
        self.suppressed = 0
        self.min_confidence = 0.0
        self.near_only = False
        self.wet_until = 0.0

    def poll(self, now: datetime) -> None:
        """Process every volume that has appeared since the last poll.

        Args:
            now: Current time (UTC).
        """
        since = now - timedelta(minutes=config.MONITOR_PRIME_MIN)
        for site_id in self.states:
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
            "Monitoring %s over %d boundary polygons; %d known NOPD launch sites",
            "/".join(self.states),
            len(self.boundary),
            len(self.flight_log.sites),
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
        """Download one volume, score it and print any new alerts."""
        dest = self.data_dir / "monitor" / site_id / record["key"].rsplit("/", 1)[-1]
        radar.download(self.client, record["key"], int(record["size"]), dest)
        grids, precip, error = scan_volume(str(dest), site_id, self.boundary)
        if error:
            log.warning("Could not read %s: %s", dest.name, error)
            return
        started = nexrad_key_time(dest.name).timestamp()
        if precip > config.PRECIP_AREA_FRACTION:
            if started > self.wet_until:
                log.warning(
                    "Precipitation over the city (%s, %.1f%% of the area): detection suspended",
                    dest.name,
                    100.0 * precip,
                )
            self.wet_until = max(self.wet_until, started + config.PRECIP_HOLD_MIN * 60.0)
        oldest = now.timestamp() - config.ALERT_MAX_AGE_MIN * 60.0
        state = self.states[site_id]
        for grid in grids:
            if grid.time <= self.wet_until:
                continue
            for cluster in state.clusters(grid, config.RADARS[site_id], self.mask):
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
                self._log_alert(alert_record(cluster, site_id, self.flight_log, self.calibration))
        log.info("%s: %d Doppler sweeps processed", dest.name, len(grids))

    def _log_alert(self, record: dict[str, Any]) -> None:
        """Append one alert to the alert log, writing the header on first use."""
        path = self.data_dir / "monitor" / config.ALERT_LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists()
        with path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(record))
            if fresh:
                writer.writeheader()
            writer.writerow(record)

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
        results_dir: Directory holding the model file.
        interval_s: Seconds between polls.
        once: Process what is available now and return.
        min_confidence: Print only alerts at or above this probability.
        near_only: Print only alerts near a known NOPD launch site.
    """
    watcher = Monitor(data_dir, results_dir)
    watcher.min_confidence = min_confidence
    watcher.near_only = near_only
    watcher.watch(interval_s, once)
