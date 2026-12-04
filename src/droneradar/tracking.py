"""Shared pieces of the monitor: the city boundary and the cluster tracker."""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import requests
from matplotlib.path import Path as Polygon
from numpy.typing import NDArray

from droneradar import config, geometry
from droneradar.geometry import FloatArray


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

    A response is cached only if it holds polygons, and a cached file that
    holds none is fetched again, so one bad response cannot stop later runs.

    Args:
        data_dir: Cache directory; the file is kept under ``monitor/``.
        session: HTTP session used if no usable file is cached yet.

    Returns:
        Outer rings of the eight districts.

    Raises:
        RuntimeError: If the source returns no polygons.
    """
    cache = data_dir / "monitor" / "police_districts.geojson"
    if cache.exists():
        rings = _rings(cache.read_text(encoding="utf-8"))
        if rings:
            return rings
    response = session.get(config.CITY_BOUNDARY_URL, params={"$limit": 100}, timeout=120)
    response.raise_for_status()
    rings = _rings(response.text)
    if not rings:
        raise RuntimeError("city boundary source returned no polygons")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(response.text, encoding="utf-8")
    return rings


def _rings(text: str) -> list[np.ndarray]:
    """Parse boundary GeoJSON text; no rings if it is not a feature collection."""
    try:
        body = json.loads(text)
    except ValueError:
        return []
    return parse_boundary(body) if isinstance(body, dict) else []


@dataclass(frozen=True)
class SweepHits:
    """The hit gates over the city on one Doppler sweep.

    Attributes:
        time: Mean time of the sector's radials, seconds since the Unix epoch.
        elevation: Mean elevation of the sweep, degrees.
        lat: Latitude of each hit gate.
        lon: Longitude of each hit gate.
        dbz: Reflectivity of each hit gate, dBZ.
        velocity: Radial velocity of each hit gate, m/s; NaN for a hit on
            the hover channel, whose gates carry no velocity.
    """

    time: float
    elevation: float
    lat: FloatArray
    lon: FloatArray
    dbz: FloatArray
    velocity: FloatArray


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
        radial_velocity: Mean signed radial velocity of the supporting hits,
            m/s; negative is toward the radar, positive is away.
        track_speed: Apparent ground speed from how the hits moved between
            sweeps, m/s; NaN if it cannot be estimated.
        track_heading: Direction of that movement, degrees clockwise from
            north; NaN if it cannot be estimated.
        tilts: Elevation angles, in degrees, of the sweeps that contributed.
        channel: ``"moving"`` for hits scored by the gate model, ``"hover"``
            for hits on reflectivity-only gates (:func:`grids.hover_gates`).
    """

    time: float
    lat: float
    lon: float
    sweeps_hit: int
    sweeps_seen: int
    peak_dbz: float
    mean_speed: float
    radial_velocity: float = 0.0
    track_speed: float = float("nan")
    track_heading: float = float("nan")
    tilts: tuple[float, ...] = ()
    channel: str = "moving"


class Tracker:
    """Turns per-sweep hits from one radar into clusters and alerts.

    Attributes:
        channel: Label carried by every cluster this tracker produces.
    """

    def __init__(self, channel: str = "moving") -> None:
        """Start with no history.

        Args:
            channel: Label for the clusters: ``"moving"`` or ``"hover"``.
        """
        self.channel = channel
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
            cluster radius, leaving out any whose hits moved faster than a
            drone can fly. Empty until the tracker is armed.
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
            cluster = _summarise(sweep, int(i), recent, int(support[i]), self.channel)
            if cluster.track_speed > config.MAX_DRONE_SPEED:
                # Too fast for a drone. Its neighbours are left free, since a
                # seed nearby gathers different support and may move slowly.
                continue
            taken |= (
                geometry.local_distance_m(sweep.lat[i], sweep.lon[i], sweep.lat, sweep.lon)
                <= config.CLUSTER_RADIUS_M
            )
            clusters.append(cluster)
        return clusters

    def forget_between(self, start: float, end: float) -> None:
        """Discard the sweeps and alerts in a period.

        Used when precipitation arrives, so that hits from the period around
        it cannot support a cluster or hold a spot in its refractory period.

        Args:
            start: First time to discard, Unix seconds.
            end: Last time to discard, Unix seconds.
        """
        self._sweeps = deque(s for s in self._sweeps if not start <= s.time <= end)
        self._alerted = [past for past in self._alerted if not start <= past.time <= end]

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


def estimate_track(
    times: NDArray[np.float64], lats: NDArray[np.float64], lons: NDArray[np.float64]
) -> tuple[float, float]:
    """Estimate apparent ground speed and heading from positions over time.

    A straight line is fitted to the north and east positions against time.
    Positions are gate centres, so the estimate is coarse: over a 13 minute
    window one gate of movement is a fraction of a metre per second.

    Args:
        times: Time of each position, seconds.
        lats: Latitudes, degrees north.
        lons: Longitudes, degrees east.

    Returns:
        Speed in m/s and heading in degrees clockwise from north. Both are
        NaN with fewer than two distinct times.
    """
    elapsed = np.asarray(times, dtype=float) - np.mean(times)
    spread = float(elapsed @ elapsed)
    if len(elapsed) < 2 or spread <= 0.0:
        return float("nan"), float("nan")
    north = (np.asarray(lats, dtype=float) - np.mean(lats)) * 110_850.0
    east = (
        (np.asarray(lons, dtype=float) - np.mean(lons))
        * 111_320.0
        * np.cos(np.radians(np.mean(lats)))
    )
    v_north = float(elapsed @ north) / spread
    v_east = float(elapsed @ east) / spread
    return float(np.hypot(v_north, v_east)), float(np.degrees(np.arctan2(v_east, v_north)) % 360.0)


def _summarise(
    sweep: SweepHits, seed: int, recent: list[SweepHits], support: int, channel: str = "moving"
) -> Cluster:
    """Describe the cluster around one seed hit from its supporting hits."""
    lats, lons, dbz, velocity, tilts = [], [], [], [], set()
    centres = []
    for past in recent:
        if past.lat.size == 0:
            continue
        near = (
            geometry.local_distance_m(sweep.lat[seed], sweep.lon[seed], past.lat, past.lon)
            <= config.CLUSTER_RADIUS_M
        )
        if not near.any():
            continue
        lats.append(past.lat[near])
        lons.append(past.lon[near])
        dbz.append(past.dbz[near])
        velocity.append(past.velocity[near])
        tilts.add(round(past.elevation, 1))
        centres.append((past.time, past.lat[near].mean(), past.lon[near].mean()))
    track = np.array(centres)
    speed, heading = estimate_track(track[:, 0], track[:, 1], track[:, 2])
    radial = np.concatenate(velocity)
    # Hover hits carry no velocity: the means are over the hits that have one.
    measured = radial[np.isfinite(radial)]
    mean_speed = float(np.abs(measured).mean()) if measured.size else float("nan")
    mean_radial = float(measured.mean()) if measured.size else float("nan")
    return Cluster(
        time=sweep.time,
        lat=float(np.concatenate(lats).mean()),
        lon=float(np.concatenate(lons).mean()),
        sweeps_hit=support,
        sweeps_seen=len(recent),
        peak_dbz=float(np.concatenate(dbz).max()),
        mean_speed=mean_speed,
        radial_velocity=mean_radial,
        track_speed=speed,
        track_heading=heading,
        tilts=tuple(sorted(tilts)),
        channel=channel,
    )
