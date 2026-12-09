"""Live monitor: watch new radar volumes for suspected drone flights over New Orleans.

Each new volume is resampled onto a fixed grid over the city, every gate is
scored by the trained model against that gate's own recent past, and a new,
persistent cluster of high scores raises an alert. Detection is suspended
around precipitation over the city: for a while after a wet volume, and, since
rain cannot be seen coming, by withdrawing the alerts raised just before one.
Every alert carries a confidence grounded in the model's held-out test, not in
the alert's own appearance.

A second channel, added on 2026-12-04, watches the gates the model never
scores: those with reflectivity and no velocity, where a hovering drone would
sit. A new, point-like, velocity-free echo is a hover hit; the same cluster
rule turns hover hits into alerts, labelled as such. The channel has no
held-out calibration, so its confidence is the base rate alone. It is off
unless ``--hover`` is given: replayed over the cached radar it raised about
14 alerts an hour on KHDC and found no more clusters under a flight path
while the drone was airborne than in the hours around it (REPORT.md).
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
import requests

from droneradar import config, geometry, radar
from droneradar.flights import FlightLog, load_flight_log
from droneradar.grids import (
    FeatureStream,
    SectorCache,
    hover_gates,
    scan_volume,
    sweep_hits,
    volume_precip,
)
from droneradar.model import MODEL_FILE, Logistic, is_wet
from droneradar.timeutil import iso_utc, nexrad_key_time
from droneradar.tracking import Cluster, Tracker, load_boundary

os.environ.setdefault("PYART_QUIET", "1")

log = logging.getLogger(__name__)

_LOG_MAX_AGE_S = config.FLIGHT_LOG_MAX_AGE_H * 3600.0
_LOG_CHECK_S = 3600.0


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


def held_out_interval(record: dict[str, Any] | None) -> tuple[float, float] | None:
    """The 95% interval of a radar's held-out likelihood ratio, or None if it has none.

    A held-out test with no usable flights has no interval: ``[null, null]``
    in the model file, or ``[0, 0]`` in older ones (a ratio is always positive).
    """
    low, high = (record or {}).get("likelihood_ratio_ci95") or (None, None)
    if low is None or high is None or not np.isfinite(high) or high <= 0.0:
        return None
    return float(low), float(high)


def applied_ratio(record: dict[str, Any] | None) -> float:
    """Likelihood ratio the monitor may apply for one radar.

    A held-out ratio whose 95% interval includes 1 is not distinguishable
    from chance, so it is not allowed to move the base rate either way.

    Args:
        record: The radar's calibration record, or None if it has none.

    Returns:
        The held-out likelihood ratio if it has an interval excluding 1, else 1.0.
    """
    interval = held_out_interval(record)
    if record is None or interval is None:
        return 1.0
    low, high = interval
    return 1.0 if low <= 1.0 <= high else float(record["likelihood_ratio"])


def confidence(
    cluster: Cluster, site_id: str, log_model: FlightLog, calibration: dict[str, Any]
) -> float:
    """Estimate the probability that a cluster is a logged-style NOPD flight.

    The base rate of logged flights launched near the spot is updated with
    the radar's likelihood ratio from :func:`applied_ratio`.

    Args:
        cluster: The suspected flight.
        site_id: Radar that produced it.
        log_model: Flight log summary.
        calibration: Output of :func:`load_calibration`.

    Returns:
        A probability between 0 and 1. A hover-channel cluster has no
        calibration, so its ratio is 1 and the confidence is the base rate.
    """
    ratio = 1.0 if cluster.channel == "hover" else applied_ratio(calibration.get(site_id))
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


def load_model_file(results_dir: Path) -> dict[str, Any]:
    """Read the model file, if the model step has been run.

    Args:
        results_dir: Directory holding the model file.

    Returns:
        The file's contents; empty if there is no file.
    """
    path = results_dir / MODEL_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def load_calibration(results_dir: Path) -> dict[str, Any]:
    """Read the per-radar model records, if the model step has been run.

    Args:
        results_dir: Directory holding the calibration file.

    Returns:
        Radar id mapped to its calibration record; empty if there is no file.
    """
    return load_model_file(results_dir).get("radars", {})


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


def height_range(cluster: Cluster, site_id: str) -> tuple[float, float, bool]:
    """Height range to report for a cluster, above mean sea level.

    The altitude ceiling is above ground and the beam is measured above sea
    level; the two are compared by taking the ground as sea level
    (:data:`config.MAX_ALTITUDE_MSL_M`).

    Args:
        cluster: The suspected flight.
        site_id: Radar that produced it.

    Returns:
        Lowest and highest height in metres, and whether the beam reaches
        down to the ceiling. When it does, the range runs from the bottom of
        the beam up to the ceiling: where a compliant drone could be. When the
        whole beam is above the ceiling, the range is the beam itself.
    """
    low, high = beam_band(cluster, site_id)
    within = low <= config.MAX_ALTITUDE_MSL_M
    return low, min(high, config.MAX_ALTITUDE_MSL_M) if within else high, within


def describe_height(cluster: Cluster, site_id: str) -> str:
    """Say what the radar and the flight rules together imply about height.

    Args:
        cluster: The suspected flight.
        site_id: Radar that produced it.

    Returns:
        The height range a compliant drone could occupy inside the beam, with
        the full beam span for context, or a statement that the whole beam is
        above the ceiling.
    """
    beam_low, beam_high = beam_band(cluster, site_id)
    low, high, within = height_range(cluster, site_id)
    ceiling, feet = config.MAX_ALTITUDE_M, config.MAX_ALTITUDE_FT
    span = f"beam here spans {beam_low:.0f} to {beam_high:.0f} m above sea level"
    if not within:
        return (
            f"outside the flight envelope: {span}, above the {ceiling:.0f} m ({feet:.0f} ft) "
            "ceiling with the ground taken as sea level"
        )
    return (
        f"between about {low:.0f} and {high:.0f} m above sea level "
        f"({span}; flight is taken to be capped {config.BASE_ALTITUDE_FT:.0f} ft above the city's "
        f"tallest building, {ceiling:.0f} m / {feet:.0f} ft, with the ground taken as sea level)"
    )


def describe_velocity(cluster: Cluster) -> str:
    """Say what the radar measured about a cluster's speed.

    Args:
        cluster: The suspected flight.

    Returns:
        The Doppler radial velocity and the apparent ground speed, if any.
    """
    if np.isnan(cluster.radial_velocity):
        radial = "no Doppler velocity (every hit was a reflectivity-only gate)"
        if np.isnan(cluster.track_speed):
            return f"{radial}; ground speed not estimated"
        return f"{radial}; apparent ground speed {cluster.track_speed:.1f} m/s"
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
        Status, time, radar, location, height range above sea level (see
        :func:`height_range`), velocities, heading, echo strength, known-site
        proximity and confidence.
    """
    low, high, within = height_range(cluster, site_id)
    nearest = log_model.nearest_site(cluster.lat, cluster.lon)
    return {
        "status": "alert",
        "time_utc": iso_utc(datetime.fromtimestamp(cluster.time, UTC)),
        "radar": site_id,
        "channel": cluster.channel,
        "latitude": round(cluster.lat, 5),
        "longitude": round(cluster.lon, 5),
        "height_low_m": round(low),
        "height_high_m": round(high),
        "within_ceiling": within,
        "beam_top_m": round(beam_band(cluster, site_id)[1]),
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
    chance = confidence(cluster, site_id, log_model, calibration)
    interval = held_out_interval(record)
    hovering = cluster.channel == "hover"
    if hovering:
        basis = "likelihood ratio 1 (the hover channel has no held-out calibration)"
    elif not record:
        basis = "no model calibration found, likelihood ratio assumed 1"
    elif interval is None:
        basis = "likelihood ratio 1 (the held-out test had no usable flights to estimate it)"
    else:
        low, high = interval
        held_out = f"{float(record['likelihood_ratio']):.2f}, 95% CI {low:.2f} to {high:.2f}"
        if applied_ratio(record) == 1.0:
            basis = (
                f"likelihood ratio 1 (the held-out estimate, {held_out}, "
                "is not distinguishable from chance)"
            )
        else:
            basis = f"held-out likelihood ratio {held_out}"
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
    what = "SUSPECTED HOVERING DRONE" if hovering else "SUSPECTED DRONE FLIGHT"
    channel = (
        "hover (new point echo with no Doppler velocity; uncalibrated)"
        if hovering
        else "moving (gate model over the score threshold)"
    )
    return "\n".join(
        [
            f"=== {what} {stamp} ===",
            f"Radar:       {site_id}, hits on {cluster.sweeps_hit} of {cluster.sweeps_seen} "
            f"Doppler sweeps in the last {config.CLUSTER_WINDOW_MIN:.0f} min",
            f"Channel:     {channel}",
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


def format_withdrawal(record: dict[str, Any], wet_start: float) -> str:
    """Render the notice that withdraws an alert raised just before precipitation.

    Args:
        record: The alert's row from :func:`alert_record`.
        wet_start: Start time of the wet volume, Unix seconds.

    Returns:
        A multi-line notice naming the alert and the reason.
    """
    stamp = iso_utc(datetime.fromtimestamp(wet_start, UTC))
    return "\n".join(
        [
            f"=== WITHDRAWN: SUSPECTED DRONE FLIGHT {record['time_utc']} ===",
            f"Radar:       {record['radar']}",
            f"Location:    {record['latitude']:.5f}, {record['longitude']:.5f}",
            f"Reason:      precipitation over the city in the volume starting {stamp}. "
            f"Periods within {config.PRECIP_HOLD_MIN:.0f} minutes of a wet volume were left "
            "out when the alert rate was calibrated, so disregard this alert",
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


class RadarState:
    """Per-radar state of the live monitor.

    Attributes:
        model: Fitted gate model.
        threshold: Score a gate must exceed to count as a hit.
        stream: Rolling per-gate baseline.
        tracker: Cluster tracker for the model's hits.
        hover_tracker: Cluster tracker for hits on reflectivity-only gates.
        hover: Whether hover clusters are returned at all. Off unless asked
            for: the replay found the channel separates nothing and alerts
            about 14 times an hour on KHDC.
        cache: Sector grids and the gates that fit the flight envelope.
        armed: Whether the last scored sweep had enough history behind it for
            an alert to be possible.
        previous: Time of the last sweep given to the tracker, Unix seconds.
    """

    def __init__(self, record: dict[str, Any], cache: SectorCache) -> None:
        """Set up from one radar's entry in the model file.

        Args:
            record: The radar's record, holding ``model`` and ``threshold``.
            cache: Sector grids for this radar.
        """
        self.model = Logistic.from_dict(record["model"])
        self.threshold = float(record["threshold"])
        self.stream = FeatureStream()
        self.tracker = Tracker()
        self.hover_tracker = Tracker("hover")
        self.hover = False
        self.cache = cache
        self.armed = False
        self.previous = float("-inf")

    def clusters(self, grid: Any) -> list[Cluster]:
        """Score one sweep and return the clusters that are new enough to alert on.

        Only gates that fit the flight envelope can produce a hit: over the
        city, within reach of a known launch site, and low enough for the
        beam to include the altitude ceiling. A sweep of a tilt with no such
        gate is left out of the tracker: it cannot hold a hit, so it must not
        count as a sweep that saw a spot quiet. A gap of more than
        :data:`config.TRACKER_RESET_GAP_S` since the last such sweep starts
        the tracker over, as the replay that calibrated the threshold does.

        Args:
            grid: The sweep on its sector grid.

        Returns:
            Clusters not already alerted on, the model's first and then the
            hover channel's; empty until a baseline exists.
        """
        result = self.stream.push(grid)
        found = self.cache.get(grid.tilt, grid.refl.shape)
        if result is None or found is None or not found[1].any():
            return []
        sector, eligible = found
        features, usable = result
        if grid.time - self.previous > config.TRACKER_RESET_GAP_S:
            self.tracker = Tracker()
            self.hover_tracker = Tracker("hover")
        self.previous = grid.time
        hit = np.where(usable & eligible, self.model.score(features), 0.0) > self.threshold
        active = self.tracker.add(sweep_hits(grid, sector, hit))
        self.armed = self.tracker.armed(grid.time)
        alerts = self.tracker.new_alerts(active)
        # The hover tracker sees the same sweeps, so it is armed when this one is.
        # A baseline exists whenever push returned features.
        base_refl = self.stream.baseline[0]  # type: ignore[index]
        still = self.hover_tracker.add(
            sweep_hits(grid, sector, hover_gates(grid, base_refl) & eligible)
        )
        if self.hover:
            alerts.extend(self.hover_tracker.new_alerts(still))
        return alerts

    def forget_between(self, start: float, end: float) -> None:
        """Discard the sweeps in a period from the baseline and the tracker.

        Args:
            start: First time to discard, Unix seconds.
            end: Last time to discard, Unix seconds.
        """
        self.stream.forget_between(start, end)
        self.tracker.forget_between(start, end)
        self.hover_tracker.forget_between(start, end)
        self.armed = False


class RainHold:
    """The wet volumes seen so far, from any radar.

    A time is held when a wet volume started within
    :data:`config.PRECIP_HOLD_MIN` of it, before or after: the rule the
    training and test data were filtered with.

    Attributes:
        starts: Start times of the wet volumes, Unix seconds, ascending.
    """

    def __init__(self) -> None:
        """Start with no wet volumes."""
        self.starts: list[float] = []

    @property
    def until(self) -> float:
        """Time the hold after the newest wet volume ends; minus infinity if none."""
        return max(self.starts, default=float("-inf")) + config.PRECIP_HOLD_MIN * 60.0

    def add(self, started: float) -> None:
        """Record a wet volume, dropping those too old to matter.

        Args:
            started: Start time of the wet volume, Unix seconds.
        """
        horizon = max([started, *self.starts]) - config.MONITOR_RETAIN_MIN * 60.0
        self.starts = sorted(moment for moment in {started, *self.starts} if moment >= horizon)

    def covers(self, moment: float) -> bool:
        """Report whether a time is within the hold of any wet volume.

        Args:
            moment: Time to test, Unix seconds.

        Returns:
            True if detection is suspended at that time.
        """
        return bool(is_wet(np.array([moment]), np.array(self.starts))[0])


@dataclass
class Counts:
    """Running totals of one monitor run.

    Attributes:
        alerts: Alerts printed.
        suppressed: Alerts held back by the confidence or known-site filter.
        withdrawn: Printed alerts later withdrawn because rain followed.
        unscored: Volumes downloaded but not scored, or not checked for rain,
            because they could not be read or scoring failed.
        skipped: Volumes given up on after repeated failed downloads.
    """

    alerts: int = 0
    suppressed: int = 0
    withdrawn: int = 0
    unscored: int = 0
    skipped: int = 0


class Monitor:
    """Polls the bucket and feeds new volumes through the model and trackers."""

    def __init__(self, data_dir: Path, results_dir: Path) -> None:
        """Load the boundary, flight log and trained model.

        Only radars that are both selected (:data:`config.RADARS`) and present
        in the model file are scored. Every other radar in
        :data:`config.ALL_RADARS` is still read for precipitation, because the
        threshold was calibrated with rain from any radar holding detection.

        Args:
            data_dir: Cache directory; volumes are kept under ``monitor/``.
            results_dir: Directory holding the model file.

        Raises:
            RuntimeError: If the model file is missing, or holds no model for
                any selected radar.
        """
        self.data_dir = data_dir
        model_file = load_model_file(results_dir)
        self.calibration = model_file.get("radars", {})
        if not self.calibration:
            raise RuntimeError(
                f"{results_dir / MODEL_FILE} not found or empty; run `drone-radar model` first"
            )
        wanted = [site_id for site_id in config.RADARS if site_id in self.calibration]
        if not wanted:
            raise RuntimeError(
                f"{results_dir / MODEL_FILE} has a model for {'/'.join(self.calibration)} "
                f"but not for {'/'.join(config.RADARS)}"
            )
        self.model_sites = model_file.get("bounds", {}).get("known_launch_sites")
        with requests.Session() as session:
            self.boundary = load_boundary(data_dir, session)
            self.flight_log = load_flight_log(data_dir, session, _LOG_MAX_AGE_S)
        self.log_checked = datetime.now(UTC)
        self.client = radar.s3_client()
        self.states = {
            site_id: RadarState(self.calibration[site_id], self._sector_cache(site_id))
            for site_id in wanted
        }
        self._check_sites()
        self.seen: set[str] = set()
        self.failures: dict[str, int] = {}
        self.counts = Counts()
        self.min_confidence = 0.0
        self.near_only = False
        self.rain = RainHold()
        self.recent: list[tuple[float, dict[str, Any]]] = []
        self.latest: dict[str, datetime] = {}

    @property
    def rain_only(self) -> list[str]:
        """Radars read only for precipitation: every known radar not scored."""
        return [site_id for site_id in config.ALL_RADARS if site_id not in self.states]

    def _sector_cache(self, site_id: str) -> SectorCache:
        """Build one radar's sector grids around the log's known launch sites."""
        known = self.flight_log.sites
        launch = (np.array([s.lat for s in known]), np.array([s.lon for s in known]))
        return SectorCache(config.RADARS[site_id], self.boundary, launch)

    def _check_sites(self) -> None:
        """Warn if the launch sites no longer match the ones the model was built with."""
        known = len(self.flight_log.sites)
        if self.model_sites is not None and known != self.model_sites:
            log.warning(
                "The flight log gives %d known launch sites but the alert threshold was "
                "calibrated with %d, so the area watched differs from the one tested; "
                "rebuild the model to recalibrate",
                known,
                self.model_sites,
            )

    def _refresh_flight_log(self, now: datetime) -> None:
        """Re-read the flight log now and then, so sites and base rates follow it."""
        if (now - self.log_checked).total_seconds() <= _LOG_CHECK_S:
            return
        self.log_checked = now
        before = self.flight_log.sites
        with requests.Session() as session:
            self.flight_log = load_flight_log(self.data_dir, session, _LOG_MAX_AGE_S)
        if self.flight_log.sites != before:
            for site_id, state in self.states.items():
                state.cache = self._sector_cache(site_id)
            self._check_sites()

    def _fresh(
        self, site_id: str, since: datetime, now: datetime
    ) -> list[tuple[datetime, str, dict[str, Any]]]:
        """List one radar's volumes that have not been handled yet."""
        records = []
        for day in sorted({since.date(), now.date()}):
            moment = datetime(day.year, day.month, day.day, tzinfo=UTC)
            records.extend(radar.list_day_live(self.client, site_id, moment))
        stamped = [
            (nexrad_key_time(record["key"]), site_id, record)
            for record in records
            if record["key"] not in self.seen
        ]
        return [item for item in stamped if item[0] >= since]

    def poll(self, now: datetime) -> int:
        """Process every volume that has appeared since the last poll.

        Volumes from all radars are handled in one time order, so that rain
        seen by one radar holds the other. A volume that cannot be listed or
        downloaded is left for the next poll, along with the later volumes of
        the same radar, so each radar's sweeps always arrive in order.

        Args:
            now: Current time (UTC).

        Returns:
            Number of new volumes processed. Volumes that failed to score
            count too, and are added to ``counts.unscored``.
        """
        self._refresh_flight_log(now)
        since = now - timedelta(minutes=config.MONITOR_PRIME_MIN)
        queue: list[tuple[datetime, str, dict[str, Any]]] = []
        for site_id in [*self.states, *self.rain_only]:
            try:
                queue.extend(self._fresh(site_id, since, now))
            except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
                log.warning(
                    "Could not list %s volumes (%s: %s); will try again at the next poll",
                    site_id,
                    type(exc).__name__,
                    exc,
                )
        handled = 0
        waiting: set[str] = set()
        for started, site_id, record in sorted(queue, key=lambda item: item[:2]):
            if site_id in waiting:
                continue
            dest = self._fetch(site_id, record)
            if dest is None:
                if record["key"] not in self.seen:
                    waiting.add(site_id)
                continue
            self.seen.add(record["key"])
            try:
                self._score(site_id, dest, now)
            except Exception:  # pylint: disable=broad-exception-caught
                # Part of the volume may already be in the baseline and the
                # tracker, so it is not retried; the volumes behind it go on.
                log.exception("Could not score %s; going on with the next volume", dest.name)
                self.counts.unscored += 1
            self.latest[site_id] = started
            handled += 1
        for site_id in [*self.states, *self.rain_only]:
            self._prune(site_id, now)
        self._forget(since, now)
        return handled

    def _forget(self, since: datetime, now: datetime) -> None:
        """Drop the volume keys and alert records that can no longer matter.

        A volume older than the priming period is never listed as fresh again,
        and an alert older than the retention period is past any rain hold
        that could still withdraw it.
        """
        self.seen = {key for key in self.seen if nexrad_key_time(key) >= since}
        horizon = now.timestamp() - config.MONITOR_RETAIN_MIN * 60.0
        self.recent = [item for item in self.recent if item[0] >= horizon]

    def status(self, handled: int, interval_s: float) -> str:
        """Describe where the monitor stands after a poll.

        Args:
            handled: Number of new volumes the poll processed.
            interval_s: Seconds until the next poll.

        Returns:
            One line giving the new-volume count, the newest volume seen from
            each radar, whether detection is suspended for rain, which radars
            do not have enough history to alert yet, the alert count and when
            the next check happens.
        """
        newest = ", ".join(
            f"{site_id} {self.latest[site_id]:%H:%M:%S}Z"
            if site_id in self.latest
            else f"{site_id} none"
            for site_id in self.states
        )
        latest = max((moment.timestamp() for moment in self.latest.values()), default=0.0)
        rain = "; detection suspended for precipitation" if latest <= self.rain.until else ""
        cold = [site_id for site_id, state in self.states.items() if not state.armed]
        warming = f"; building history, cannot alert yet: {', '.join(cold)}" if cold else ""
        alerts = self.counts.alerts
        return (
            f"{handled} new volume{'' if handled == 1 else 's'}; newest: {newest}{rain}{warming}; "
            f"{alerts} alert{'' if alerts == 1 else 's'} so far; "
            f"next check in {interval_s:.0f} s (radars publish a volume every 5 to 10 minutes)"
        )

    def watch(self, interval_s: float, once: bool) -> None:
        """Poll until interrupted, printing alerts as they arise.

        A poll that fails is logged and the next one goes ahead, so a network
        fault does not end the monitor.

        Args:
            interval_s: Seconds between polls.
            once: Process what is available now and return; a failed poll,
                or a volume that could not be scored, is raised instead.

        Raises:
            RuntimeError: With ``once``, if a volume could not be scored.
        """
        log.info(
            "Monitoring %s over %d boundary polygons; %d known NOPD launch sites",
            "/".join(self.states),
            len(self.boundary),
            len(self.flight_log.sites),
        )
        try:
            while True:
                unscored = self.counts.unscored
                try:
                    handled = self.poll(datetime.now(UTC))
                except Exception:  # pylint: disable=broad-exception-caught
                    if once:
                        raise
                    log.exception("Poll failed; will try again in %.0f s", interval_s)
                else:
                    if once:
                        if self.counts.unscored > unscored:
                            failed = self.counts.unscored - unscored
                            raise RuntimeError(f"could not score {failed} volume(s); see the log")
                        break
                    log.info("Waiting: %s", self.status(handled, interval_s))
                time.sleep(interval_s)
        except KeyboardInterrupt:
            log.info("Stopped")
        undownloaded = len(self.failures) + self.counts.skipped
        if undownloaded:
            log.warning(
                "%d volumes could not be downloaded and were neither scored nor checked for rain",
                undownloaded,
            )
        if self.counts.unscored:
            log.warning("%d volumes were downloaded but could not be scored", self.counts.unscored)
        log.info(
            "Alerts printed: %d (withdrawn for rain: %d; suppressed by filters: %d)",
            self.counts.alerts,
            self.counts.withdrawn,
            self.counts.suppressed,
        )

    def _fetch(self, site_id: str, record: dict[str, Any]) -> Path | None:
        """Download one volume, or count the failed attempt and return None.

        After :data:`config.MONITOR_MAX_ATTEMPTS` failures the volume is
        marked as seen, so it stops holding up the volumes behind it.
        """
        key = record["key"]
        dest = self.data_dir / "monitor" / site_id / key.rsplit("/", 1)[-1]
        try:
            radar.download(self.client, key, int(record["size"]), dest)
        except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
            attempts = self.failures[key] = self.failures.get(key, 0) + 1
            reason = f"{type(exc).__name__}: {exc}"
            if attempts < config.MONITOR_MAX_ATTEMPTS:
                log.warning(
                    "Could not download %s (%s); attempt %d of %d, will retry at the next poll",
                    dest.name,
                    reason,
                    attempts,
                    config.MONITOR_MAX_ATTEMPTS,
                )
            else:
                del self.failures[key]
                self.seen.add(key)
                self.counts.skipped += 1
                log.error(
                    "Skipping %s after %d failed downloads (%s); it was not checked for rain",
                    dest.name,
                    attempts,
                    reason,
                )
            return None
        self.failures.pop(key, None)
        return dest

    def _score(self, site_id: str, dest: Path, now: datetime) -> None:
        """Scan one downloaded volume, score it and print any new alerts.

        A rain-only radar's volume is only measured for precipitation. A volume
        that cannot be read is counted in ``counts.unscored``.
        """
        if site_id not in self.states:
            precip, error = volume_precip(str(dest), site_id)
            if error:
                log.warning("Could not read %s to check it for rain: %s", dest.name, error)
                self.counts.unscored += 1
            elif precip > config.PRECIP_AREA_FRACTION:
                self._rain(dest.name, precip)
            return
        grids, precip, error = scan_volume(str(dest), site_id, self.boundary)
        if error:
            log.warning("Could not read %s: %s", dest.name, error)
            self.counts.unscored += 1
            return
        if precip > config.PRECIP_AREA_FRACTION:
            self._rain(dest.name, precip)
        oldest = now.timestamp() - config.ALERT_MAX_AGE_MIN * 60.0
        state = self.states[site_id]
        was_armed = state.armed
        for grid in grids:
            if self.rain.covers(grid.time):
                continue
            for cluster in state.clusters(grid):
                if cluster.time < oldest:
                    continue
                chance = confidence(cluster, site_id, self.flight_log, self.calibration)
                if chance < self.min_confidence or (
                    self.near_only and not near_known_site(cluster, self.flight_log)
                ):
                    self.counts.suppressed += 1
                    continue
                self.counts.alerts += 1
                record = alert_record(cluster, site_id, self.flight_log, self.calibration)
                emit(format_alert(cluster, site_id, self.flight_log, self.calibration))
                self._log_alert(record)
                self.recent.append((cluster.time, record))
        if state.armed and not was_armed:
            log.info("%s: enough history to raise alerts", site_id)
        log.info("%s: %d Doppler sweeps processed", dest.name, len(grids))

    def _rain(self, name: str, precip: float) -> None:
        """Apply the precipitation hold around one wet volume.

        Sweeps from now until the hold ends are skipped as they arrive. The
        hold also reaches back before the volume, which cannot be known in
        advance: sweeps already scored in that period are discarded and any
        alert raised in it is withdrawn.
        """
        started = nexrad_key_time(name).timestamp()
        hold_s = config.PRECIP_HOLD_MIN * 60.0
        if started > self.rain.until:
            log.warning(
                "Precipitation over the city (%s, %.1f%% of the area): detection suspended",
                name,
                100.0 * precip,
            )
        self.rain.add(started)
        for state in self.states.values():
            state.forget_between(started - hold_s, started + hold_s)
        caught = [record for moment, record in self.recent if abs(moment - started) <= hold_s]
        # The rest stay, however far off, for a later wet volume; _forget ages them out.
        self.recent = [item for item in self.recent if abs(item[0] - started) > hold_s]
        for record in caught:
            self.counts.withdrawn += 1
            emit(format_withdrawal(record, started))
            status = f"withdrawn: precipitation within {config.PRECIP_HOLD_MIN:.0f} min"
            self._log_alert({**record, "status": status})

    def _log_alert(self, record: dict[str, Any]) -> None:
        """Append one row to the alert log, writing the header on first use.

        A log whose columns differ from the row's is set aside under a dated
        name first, so rows never land under the wrong header. A row that
        cannot be written is logged as an error: the alert has already been
        printed, and scoring must go on.
        """
        try:
            self._append_alert(record)
        except OSError as exc:
            log.error(
                "Could not write to the alert log (%s: %s); the alert above was printed only",
                type(exc).__name__,
                exc,
            )

    def _append_alert(self, record: dict[str, Any]) -> None:
        """Append one row to the alert log; see :meth:`_log_alert`."""
        path = self.data_dir / "monitor" / config.ALERT_LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            with path.open(encoding="utf-8", newline="") as handle:
                header = next(csv.reader(handle), None)
            if header != list(record):
                kept = path.with_name(
                    f"{path.stem}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}{path.suffix}"
                )
                path.replace(kept)
                log.warning("Alert log columns have changed; earlier rows moved to %s", kept.name)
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
    hover: bool = False,
) -> None:
    """Watch the radar bucket and print an alert for each suspected flight.

    Args:
        data_dir: Cache directory.
        results_dir: Directory holding the model file.
        interval_s: Seconds between polls.
        once: Process what is available now and return.
        min_confidence: Print only alerts at or above this probability.
        near_only: Print only alerts near a known NOPD launch site.
        hover: Whether to raise alerts from the hover channel as well. Off by
            default; see the module docstring.
    """
    watcher = Monitor(data_dir, results_dir)
    watcher.min_confidence = min_confidence
    watcher.near_only = near_only
    for state in watcher.states.values():
        state.hover = hover
    watcher.watch(interval_s, once)
