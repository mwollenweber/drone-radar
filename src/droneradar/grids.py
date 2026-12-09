"""Sector grids: one radar's fixed view of the city, and per-gate features.

Every Doppler sweep is resampled onto the same (radial, gate) grid so that a
gate can be compared with its own recent past.
"""

from __future__ import annotations

import logging
import os
import zipfile
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from droneradar import config, geometry
from droneradar.detect import neighbour_count
from droneradar.extract import precip_measure
from droneradar.geometry import FloatArray
from droneradar.radar import volume_root
from droneradar.timeutil import nexrad_key_time
from droneradar.tracking import CityMask, SweepHits

os.environ.setdefault("PYART_QUIET", "1")

log = logging.getLogger(__name__)

FEATURE_NAMES = ("z", "dz", "speed", "width", "new_valid", "neighbours")
_MARGIN_DEG = 1.5
_MARGIN_GATES = 3
_MAX_WORKERS = 8


@dataclass(frozen=True)
class Sector:
    """The fixed (radial, gate) grid one radar uses to look at the city on one tilt.

    Attributes:
        azimuth: Centre azimuth of each radial bin, degrees.
        gate_lo: Index of the first gate kept.
        lat: Latitude of every cell.
        lon: Longitude of every cell.
        in_city: True where a cell is inside the city boundary.
    """

    azimuth: FloatArray
    gate_lo: int
    lat: FloatArray
    lon: FloatArray
    in_city: np.ndarray


def build_sector(site: config.RadarSite, mask: CityMask, tilt: float) -> Sector:
    """Lay out the canonical grid that covers the city from one radar.

    Args:
        site: Radar site.
        mask: City boundary.
        tilt: Nominal elevation angle of the sweep, degrees.

    Returns:
        The grid, identical for every sweep of this radar and tilt.
    """
    lats, lons = mask.vertices()
    azimuth, ground = geometry.azimuth_range(site.latitude, site.longitude, lats, lons)
    centre = float(np.degrees(np.angle(np.exp(1j * np.radians(azimuth)).mean())) % 360.0)
    half = float(np.abs(geometry.relative_azimuth(azimuth, centre)).max()) + _MARGIN_DEG
    spacing = config.RAY_SPACING_DEG[site.site_id]
    offset = config.RAY_OFFSET_DEG[site.site_id]
    first = np.floor((centre - half - offset) / spacing) * spacing + offset
    bins = (first + spacing * np.arange(int(np.ceil(2 * half / spacing)) + 2)) % 360.0
    slants = geometry.slant_range_m([ground.min(), ground.max()], tilt, site.antenna_msl_m)
    bounds = geometry.gate_index(slants, config.FIRST_GATE_M[site.site_id], site.gate_m)
    gate_lo = max(int(bounds[0]) - _MARGIN_GATES, 0)
    gates = np.arange(gate_lo, int(bounds[1]) + _MARGIN_GATES + 1)
    ranges = config.FIRST_GATE_M[site.site_id] + gates * site.gate_m
    lat, lon = geometry.gate_positions(
        site.latitude,
        site.longitude,
        bins,
        geometry.ground_range_m(ranges, tilt, site.antenna_msl_m),
    )
    return Sector(azimuth=bins, gate_lo=gate_lo, lat=lat, lon=lon, in_city=mask.contains(lat, lon))


@dataclass(frozen=True)
class SweepGrid:
    """One Doppler sweep resampled onto its sector grid.

    Attributes:
        time: Mean time of the sector's radials, Unix seconds.
        tilt: Nominal elevation angle, degrees, rounded to 0.1.
        refl: Reflectivity, dBZ, NaN where censored.
        velocity: Radial velocity, m/s, NaN where censored.
        width: Spectrum width, m/s, NaN where censored.
    """

    time: float
    tilt: float
    refl: np.ndarray
    velocity: np.ndarray
    width: np.ndarray


def sector_fields(
    volume: Any, sweep: int, sector: Sector, names: tuple[str, ...], coded: tuple[str, ...] = ()
) -> tuple[float, dict[str, np.ndarray]] | None:
    """Pick the nearest radial for each sector bin and cut out the sector's gates.

    Args:
        volume: Py-ART radar object.
        sweep: Sweep index.
        sector: The sector grid.
        names: Py-ART field names to cut out.
        coded: Those of ``names`` whose censored gates keep the value stored
            in the file, for fields that use the two lowest codes to mean
            something other than "no echo".

    Returns:
        The mean time of the sector's radials (Unix seconds) and each field
        on the sector grid, NaN where censored; None if the sweep misses the
        sector or does not fit it.
    """
    rays = volume.get_slice(sweep)
    azimuth = volume.azimuth["data"][rays]
    miss = np.abs(geometry.relative_azimuth(azimuth[None, :], sector.azimuth[:, None]))
    nearest = np.argmin(miss, axis=1)
    spacing = float(np.median(np.abs(np.diff(sector.azimuth))))
    found = miss[np.arange(sector.azimuth.size), nearest] <= 0.6 * spacing
    if not found.any():
        return None
    picked = rays.start + nearest
    gates = slice(sector.gate_lo, sector.gate_lo + sector.lat.shape[1])
    blocks = {}
    for name in names:
        data = volume.fields[name]["data"][picked][:, gates].astype(np.float32)
        block = np.array(np.ma.getdata(data)) if name in coded else np.ma.filled(data, np.nan)
        if block.shape != sector.lat.shape:
            return None
        block[~found] = np.nan
        blocks[name] = block
    start = datetime.strptime(volume.time["units"].rsplit(" ", 1)[-1], "%Y-%m-%dT%H:%M:%SZ")
    moment = start.replace(tzinfo=UTC).timestamp() + float(
        np.mean(volume.time["data"][picked[found]])
    )
    return moment, blocks


def _resample(volume: Any, sweep: int, sector: Sector) -> SweepGrid | None:
    """Resample one Doppler sweep onto its sector grid."""
    cut = sector_fields(volume, sweep, sector, ("reflectivity", "velocity", "spectrum_width"))
    if cut is None:
        return None
    return SweepGrid(
        time=cut[0],
        tilt=float(np.round(volume.fixed_angle["data"][sweep], 1)),
        refl=cut[1]["reflectivity"],
        velocity=cut[1]["velocity"],
        width=cut[1]["spectrum_width"],
    )


class LayoutError(ValueError):
    """A volume's gates are not where the radar's configuration says they are."""


def low_sweeps(path: str, site_id: str) -> tuple[Any, np.ndarray, list[int]]:
    """Open a volume and find its sweeps at the lowest tilts.

    Args:
        path: Local path of the Level II file.
        site_id: Radar identifier; must be selected (:data:`config.RADARS`).

    Returns:
        The Py-ART radar object, every sweep's elevation rounded to 0.1
        degrees, and the indices of the sweeps at the
        :data:`config.N_LOWEST_TILTS` lowest elevations.

    Raises:
        LayoutError: If the first gate or the gate spacing is not as configured.
    """
    import pyart  # noqa: PLC0415  pylint: disable=import-outside-toplevel

    site = config.RADARS[site_id]
    volume = pyart.io.read_nexrad_archive(path, linear_interp=False)
    ranges = volume.range["data"]
    if (
        abs(float(ranges[0]) - config.FIRST_GATE_M[site_id]) > 1.0
        or abs(float(ranges[1] - ranges[0]) - site.gate_m) > 1.0
    ):
        raise LayoutError("unexpected gate layout")
    fixed = np.round(volume.fixed_angle["data"], 1)
    lowest = np.unique(fixed)[: config.N_LOWEST_TILTS]
    return volume, fixed, [int(sweep) for sweep in np.flatnonzero(np.isin(fixed, lowest))]


def scan_volume(
    path: str, site_id: str, boundary: list[np.ndarray]
) -> tuple[list[SweepGrid], float, str]:
    """Read one volume into sector grids and measure precipitation over the city.

    Args:
        path: Local path of the Level II file.
        site_id: Radar identifier.
        boundary: City boundary rings.

    Returns:
        The low-tilt Doppler sweeps in time order, the precipitation area
        fraction, and an error message (empty if the volume was read). A
        radar that is not selected (:data:`config.RADARS`) is an error too.
    """
    try:
        volume, fixed, sweeps = low_sweeps(path, site_id)
        site = config.RADARS[site_id]
        mask = CityMask(boundary)
        precip = float(precip_measure(volume, site)["precip_fraction"])
        grids = []
        for sweep in sweeps:
            if "velocity" not in volume.fields or bool(
                np.ma.getmaskarray(volume.fields["velocity"]["data"][volume.get_slice(sweep)]).all()
            ):
                continue
            grid = _resample(volume, sweep, build_sector(site, mask, float(fixed[sweep])))
            if grid is not None:
                grids.append(grid)
    except LayoutError as exc:
        return [], float("nan"), str(exc)
    except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
        return [], float("nan"), f"{type(exc).__name__}: {exc}"
    return sorted(grids, key=lambda item: item.time), precip, ""


def volume_precip(path: str, site_id: str) -> tuple[float, str]:
    """Measure only the precipitation over the city in one volume.

    Used for radars that are watched for rain but not scored, so any radar in
    :data:`config.ALL_RADARS` is accepted, selected or not.

    Args:
        path: Local path of the Level II file.
        site_id: Radar identifier.

    Returns:
        The precipitation area fraction, measured as :func:`scan_volume` does,
        and an error message (empty if the volume was read).
    """
    import pyart  # noqa: PLC0415  pylint: disable=import-outside-toplevel

    try:
        volume = pyart.io.read_nexrad_archive(path, linear_interp=False)
        site = config.ALL_RADARS[site_id]
        return float(precip_measure(volume, site)["precip_fraction"]), ""
    except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
        return float("nan"), f"{type(exc).__name__}: {exc}"


def stored_precip(dest: Path, then: str = "scanning the volume again") -> float | None:
    """Read the precipitation fraction of a stored scan.

    Args:
        dest: ``.npz`` path.
        then: What the caller does about a scan that cannot be read, for the
            warning.

    Returns:
        The fraction, or None if the scan cannot be read.
    """
    try:
        with np.load(dest) as archive:
            return float(archive["precip"])
    except (OSError, ValueError, TypeError, KeyError, EOFError, zipfile.BadZipFile) as exc:
        log.warning(
            "Stored scan %s is unreadable (%s: %s); %s", dest.name, type(exc).__name__, exc, then
        )
        return None


def save_arrays(target: Path, arrays: dict[str, Any]) -> None:
    """Write arrays to a compressed ``.npz`` file without ever leaving a partial one.

    Args:
        target: Output path; its directory is created if missing.
        arrays: Arrays by name.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    with partial.open("wb") as handle:
        np.savez_compressed(handle, **arrays)
    partial.replace(target)


def scan_to_cache(path: str, site_id: str, boundary: list[np.ndarray], dest: str) -> dict[str, Any]:
    """Scan one volume and store its sector grids, unless already stored.

    The file is written under a temporary name and renamed, so a run that is
    interrupted never leaves a partial scan behind. A stored scan that cannot
    be read, such as one left by an earlier interrupted run, is scanned again.

    Args:
        path: Local path of the Level II file.
        site_id: Radar identifier.
        boundary: City boundary rings.
        dest: Output ``.npz`` path.

    Returns:
        Record with the volume name, radar, precipitation fraction and error.
    """
    name = Path(path).name
    target = Path(dest)
    stored = stored_precip(target) if target.exists() else None
    if stored is not None:
        return {"site": site_id, "volume": name, "precip": stored, "error": ""}
    grids, precip, error = scan_volume(path, site_id, boundary)
    if not error:
        arrays: dict[str, Any] = {
            "precip": precip,
            "time": np.array([grid.time for grid in grids]),
            "tilt": np.array([grid.tilt for grid in grids]),
        }
        for i, grid in enumerate(grids):
            arrays[f"refl_{i}"] = grid.refl.astype(np.float16)
            arrays[f"velocity_{i}"] = grid.velocity.astype(np.float16)
            arrays[f"width_{i}"] = grid.width.astype(np.float16)
        save_arrays(target, arrays)
    return {"site": site_id, "volume": name, "precip": precip, "error": error}


def map_volumes(
    worker: Callable[[str, str, list[np.ndarray], str], dict[str, Any]],
    data_dir: Path,
    plan: pd.DataFrame,
    boundary: list[np.ndarray],
    cache: str,
) -> list[dict[str, Any]]:
    """Run a worker over every downloaded volume in the plan, in parallel.

    Args:
        worker: Called with a volume's local path, its radar, the boundary
            and the output path; returns one record.
        data_dir: Cache directory; outputs go under ``<cache>/SITE/``.
        plan: One row per unique volume.
        boundary: City boundary rings.
        cache: Name of the output subdirectory.

    Returns:
        The workers' records. Only the selected radars
        (:data:`config.RADARS`) are read.
    """
    root = volume_root(data_dir)
    plan = plan[plan["site"].isin(list(config.RADARS))]
    on_disk = np.array([(root / local).exists() for local in plan["local_path"]], dtype=bool)
    present = plan[on_disk]
    log.info("Scanning %d of %d planned volumes", len(present), len(plan))
    with ProcessPoolExecutor(max_workers=min(_MAX_WORKERS, os.cpu_count() or 1)) as pool:
        return list(
            pool.map(
                worker,
                [str(root / local) for local in present["local_path"]],
                present["site"],
                [boundary] * len(present),
                [
                    str(data_dir / cache / site / f"{name}.npz")
                    for site, name in zip(present["site"], present["volume"], strict=True)
                ],
                chunksize=8,
            )
        )


def scan_all(data_dir: Path, plan: pd.DataFrame, boundary: list[np.ndarray]) -> pd.DataFrame:
    """Scan every downloaded volume in the plan into the sector-grid cache.

    Args:
        data_dir: Cache directory; scans go under ``scan/SITE/``.
        plan: One row per unique volume.
        boundary: City boundary rings.

    Returns:
        One record per scanned volume with its precipitation fraction. Only
        the selected radars (:data:`config.RADARS`) are scanned.
    """
    records = map_volumes(scan_to_cache, data_dir, plan, boundary, "scan")
    return pd.DataFrame(records, columns=["site", "volume", "precip", "error"])


def collect_wet_starts(scan_dir: Path, scanned: pd.DataFrame) -> np.ndarray:
    """Start times of the wet volumes from every radar, selected or not.

    The monitor and the replay hold detection on rain seen by any radar, so
    training does too, even when ``--radars`` limits the radars trained. Radars
    left out of this run contribute the scans already cached for them.

    Args:
        scan_dir: Directory of cached scans, one subdirectory per radar.
        scanned: Output of :func:`scan_all` for this run.

    Returns:
        Sorted start times, Unix seconds.
    """
    wet = set(scanned.loc[scanned["precip"] > config.PRECIP_AREA_FRACTION, "volume"])
    this_run = set(scanned["site"])
    others = [path for path in sorted(scan_dir.glob("*")) if path.is_dir()]
    for site_dir in others:
        if site_dir.name in this_run:
            continue
        for path in sorted(site_dir.glob("*.npz")):
            precip = stored_precip(path, "it cannot hold detection for rain")
            if precip is not None and precip > config.PRECIP_AREA_FRACTION:
                wet.add(path.name.removesuffix(".npz"))
    return np.sort(np.array([nexrad_key_time(name).timestamp() for name in wet], dtype=float))


def load_scan(path: Path) -> list[SweepGrid]:
    """Read sector grids written by :func:`scan_to_cache`.

    Args:
        path: ``.npz`` path.

    Returns:
        The sweeps in time order.
    """
    with np.load(path) as archive:
        stored = {name: archive[name] for name in archive.files}
    return [
        SweepGrid(
            time=float(moment),
            tilt=float(stored["tilt"][i]),
            refl=stored[f"refl_{i}"].astype(np.float32),
            velocity=stored[f"velocity_{i}"].astype(np.float32),
            width=stored[f"width_{i}"].astype(np.float32),
        )
        for i, moment in enumerate(stored["time"])
    ]


def gate_features(
    grid: SweepGrid, base_refl: np.ndarray, base_valid: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Describe every gate of a sweep relative to that gate's recent past.

    Args:
        grid: The sweep.
        base_refl: Median reflectivity of each gate over the baseline sweeps,
            NaN where the gate was always empty.
        base_valid: Share of baseline sweeps in which each gate had a velocity.

    Returns:
        Features shaped ``(radial, gate, len(FEATURE_NAMES))`` and a mask of
        the gates worth scoring: those with an echo moving no faster than a
        drone can fly.
    """
    with np.errstate(invalid="ignore"):
        speed = np.abs(grid.velocity)
        usable = (
            np.isfinite(grid.refl)
            & np.isfinite(speed)
            & (speed >= config.HIT_MIN_ABS_VELOCITY)
            & (speed <= config.MAX_DRONE_SPEED)
        )
    refl = np.where(np.isfinite(grid.refl), grid.refl, config.EMPTY_GATE_DBZ)
    base = np.where(np.isfinite(base_refl), base_refl, config.EMPTY_GATE_DBZ)
    features = np.stack(
        [
            refl,
            refl - base,
            np.nan_to_num(np.minimum(speed, 40.0)),
            np.nan_to_num(grid.width),
            1.0 - base_valid,
            neighbour_count(grid.refl, config.POINT_NEIGHBOUR_DB).astype(float),
        ],
        axis=-1,
    )
    return features, usable


def hover_gates(grid: SweepGrid, base_refl: np.ndarray) -> np.ndarray:
    """Flag the reflectivity-only gates that could hold a hovering drone.

    A hovering drone has no radial velocity, and the radars censor the
    velocity of an echo in the clutter notch, so a hover would reach the
    files as a gate with reflectivity and no velocity. Ground clutter looks
    the same, but it is always there: a hover candidate must also be new,
    at least :data:`config.HOVER_RISE_DB` above the gate's own median over
    the baseline sweeps. These gates are the ones :func:`gate_features`
    leaves out of its usable mask, so the two never score the same gate.

    Args:
        grid: The sweep.
        base_refl: Median reflectivity of each gate over the baseline sweeps,
            NaN where the gate was always empty.

    Returns:
        True for each gate that is in the detection band, point-like, without
        a velocity, and risen above its baseline.
    """
    base = np.where(np.isfinite(base_refl), base_refl, config.EMPTY_GATE_DBZ)
    with np.errstate(invalid="ignore"):
        still = (
            np.isfinite(grid.refl)
            & ~np.isfinite(grid.velocity)
            & (grid.refl >= config.HIT_DBZ_MIN)
            & (grid.refl <= config.HIT_DBZ_MAX)
            & (grid.refl - base >= config.HOVER_RISE_DB)
        )
    isolated = neighbour_count(grid.refl, config.POINT_NEIGHBOUR_DB) <= config.POINT_MAX_NEIGHBOURS
    return still & isolated


class SweepHistory:
    """The recent sweeps of each tilt, kept so a gate can be compared with its past."""

    def __init__(self) -> None:
        """Start with no history."""
        self._history: dict[float, deque[Any]] = {}

    def recent(self, grid: Any) -> deque[Any]:
        """Return the earlier sweeps of a sweep's tilt that are still in its baseline period.

        Args:
            grid: The next sweep in time order, with ``time``, ``tilt`` and ``refl``.

        Returns:
            The tilt's history with sweeps older than
            :data:`config.BASELINE_MINUTES`, or of another shape, dropped. The
            caller appends the sweep once it has been compared.
        """
        history = self._history.setdefault(grid.tilt, deque(maxlen=config.BASELINE_MAX_SWEEPS))
        while history and (
            grid.time - history[0].time > config.BASELINE_MINUTES * 60.0
            or history[0].refl.shape != grid.refl.shape
        ):
            history.popleft()
        return history

    def forget_between(self, start: float, end: float) -> None:
        """Discard the sweeps in a period from every baseline.

        Args:
            start: First time to discard, Unix seconds.
            end: Last time to discard, Unix seconds.
        """
        for tilt, history in self._history.items():
            kept = [grid for grid in history if not start <= grid.time <= end]
            if len(kept) != len(history):
                self._history[tilt] = deque(kept, maxlen=config.BASELINE_MAX_SWEEPS)


class FeatureStream(SweepHistory):
    """Feeds sweeps in time order and returns features once a baseline exists.

    Attributes:
        baseline: Median reflectivity and velocity-valid share per gate used
            for the most recent features, or None before the first.
    """

    def __init__(self) -> None:
        """Start with no history."""
        super().__init__()
        self.baseline: tuple[np.ndarray, np.ndarray] | None = None

    def push(self, grid: SweepGrid) -> tuple[np.ndarray, np.ndarray] | None:
        """Add a sweep and compute its gate features from the sweeps before it.

        Args:
            grid: The next sweep in time order.

        Returns:
            Output of :func:`gate_features`, or None while the tilt has fewer
            than :data:`config.BASELINE_MIN_SWEEPS` earlier sweeps in the
            baseline period.
        """
        history = self.recent(grid)
        result = None
        if len(history) >= config.BASELINE_MIN_SWEEPS:
            refl = np.stack([past.refl for past in history])
            valid = np.isfinite(np.stack([past.velocity for past in history])).mean(axis=0)
            self.baseline = (median_echo(refl), valid)
            result = gate_features(grid, *self.baseline)
        history.append(grid)
        return result


def median_echo(refl: np.ndarray) -> np.ndarray:
    """Median reflectivity of each gate over a stack of sweeps.

    Args:
        refl: Reflectivity shaped ``(sweep, radial, gate)``, NaN where censored.

    Returns:
        The median with censored sweeps counted as
        :data:`config.EMPTY_GATE_DBZ`; NaN where the gate was always censored.
    """
    filled = np.where(np.isfinite(refl), refl, config.EMPTY_GATE_DBZ)
    return np.where(np.isfinite(refl).any(axis=0), np.median(filled, axis=0), np.nan)


def sweep_hits(grid: SweepGrid, sector: Sector, hit: np.ndarray) -> SweepHits:
    """Turn a boolean grid of hit gates into located hits for the tracker.

    Args:
        grid: The sweep.
        sector: The sweep's sector grid.
        hit: True for each gate that counts as a hit.

    Returns:
        The hits with their positions, reflectivity and velocity.
    """
    return SweepHits(
        grid.time,
        grid.tilt,
        sector.lat[hit],
        sector.lon[hit],
        grid.refl[hit].astype(float),
        grid.velocity[hit].astype(float),
    )


def inject_target(
    grid: SweepGrid, cell: tuple[int, int], dbz: float, speed: float, width: float = 1.0
) -> SweepGrid:
    """Add a synthetic point target to one gate of a sweep.

    The target's power is added to whatever echo the gate already holds. Where
    the target is at least as strong as that echo it also sets the gate's
    velocity. Clutter filtering and censoring are not simulated, so this is an
    optimistic picture of what a real target of that strength would do.

    Args:
        grid: The sweep (left unchanged).
        cell: ``(radial, gate)`` index of the gate.
        dbz: Reflectivity the target alone would produce.
        speed: Radial velocity to give the target, m/s.
        width: Spectrum width to give the target, m/s.

    Returns:
        A copy of the sweep with the target added.
    """
    refl, velocity, widths = grid.refl.copy(), grid.velocity.copy(), grid.width.copy()
    existing = refl[cell]
    if not np.isfinite(existing) or dbz >= existing:
        velocity[cell] = speed
        widths[cell] = width
    power = 10.0 ** (dbz / 10.0) + (10.0 ** (existing / 10.0) if np.isfinite(existing) else 0.0)
    refl[cell] = 10.0 * np.log10(power)
    return SweepGrid(grid.time, grid.tilt, refl, velocity, widths)


class SectorCache:
    """Sector grids for one radar, with the gates a logged-style flight could occupy.

    A gate is eligible when it is over the city, within
    :data:`config.MAX_SITE_DISTANCE_M` of a known NOPD launch site, and low
    enough that the bottom of the beam is at or below the altitude ceiling.
    Beam heights are above mean sea level, so the ceiling is applied as
    :data:`config.MAX_ALTITUDE_MSL_M`, which takes the ground as sea level.
    """

    def __init__(
        self,
        site: config.RadarSite,
        boundary: list[np.ndarray],
        launch_sites: tuple[np.ndarray, np.ndarray],
    ) -> None:
        """Set up the cache.

        Args:
            site: Radar site.
            boundary: City boundary rings.
            launch_sites: Latitudes and longitudes of known launch sites.
        """
        self._site = site
        self._mask = CityMask(boundary)
        self._launch = launch_sites
        self._cache: dict[float, tuple[Sector, np.ndarray]] = {}

    def eligible(self, sector: Sector, tilt: float) -> np.ndarray:
        """Work out which gates of a sector fit the flight envelope.

        Args:
            sector: The sector grid.
            tilt: Nominal elevation angle, degrees.

        Returns:
            Boolean grid of eligible gates.
        """
        site = self._site
        ranges = config.FIRST_GATE_M[site.site_id] + site.gate_m * (
            sector.gate_lo + np.arange(sector.lat.shape[1])
        )
        bottom = geometry.beam_height_m(ranges, tilt - site.beamwidth_deg / 2.0, site.antenna_msl_m)
        near = np.zeros(sector.lat.shape, dtype=bool)
        for lat, lon in zip(*self._launch, strict=True):
            near |= (
                geometry.local_distance_m(lat, lon, sector.lat, sector.lon)
                <= config.MAX_SITE_DISTANCE_M
            )
        return sector.in_city & near & (bottom <= config.MAX_ALTITUDE_MSL_M)[None, :]

    def get(self, tilt: float, shape: tuple[int, ...]) -> tuple[Sector, np.ndarray] | None:
        """Return the sector and eligibility mask for a tilt.

        Args:
            tilt: Nominal elevation angle, degrees.
            shape: Shape of the sweep grid about to be used.

        Returns:
            The sector and its eligible-gate mask, or None if the sweep's
            shape does not match the sector.
        """
        if tilt not in self._cache:
            sector = build_sector(self._site, self._mask, tilt)
            self._cache[tilt] = (sector, self.eligible(sector, tilt))
        sector, eligible = self._cache[tilt]
        return (sector, eligible) if sector.lat.shape == tuple(shape) else None

    def coverage(self, tilt: float) -> dict[str, int]:
        """Count the gates over the city and how many fit the flight envelope.

        Args:
            tilt: Nominal elevation angle, degrees.

        Returns:
            ``{"city_gates", "eligible_gates"}`` for the tilt.
        """
        sector = build_sector(self._site, self._mask, tilt)
        return {
            "city_gates": int(sector.in_city.sum()),
            "eligible_gates": int(self.eligible(sector, tilt).sum()),
        }


def path_mask(sector: Sector, site: config.RadarSite, tilt: float, path: tuple) -> np.ndarray:
    """Rasterise a flight path onto a sector grid, buffered by one cell.

    Args:
        sector: The grid.
        site: Radar site.
        tilt: Nominal elevation angle, degrees.
        path: Densified path latitudes and longitudes.

    Returns:
        Boolean grid, all False if the path misses the sector.
    """
    azimuth, ground = geometry.azimuth_range(site.latitude, site.longitude, path[0], path[1])
    spacing = config.RAY_SPACING_DEG[site.site_id]
    rays = np.rint(geometry.relative_azimuth(azimuth, sector.azimuth[0]) / spacing).astype(int)
    gates = (
        geometry.gate_index(
            geometry.slant_range_m(ground, tilt, site.antenna_msl_m),
            config.FIRST_GATE_M[site.site_id],
            site.gate_m,
        )
        - sector.gate_lo
    )
    return geometry.rasterize(
        rays, gates, np.ones(rays.size), sector.lat.shape, config.BUFFER_GATES
    ).buffered


def flight_gates(
    site_id: str,
    data: Any,
    sweeps: Iterable[tuple[Any, ...]],
    cache: SectorCache | None = None,
    masks: dict[tuple[str, float], np.ndarray] | None = None,
) -> Iterator[tuple[Any, str, np.ndarray, tuple[Any, ...]]]:
    """Pair each sweep with every flight it can be compared against.

    Args:
        site_id: Radar identifier.
        data: Flights, paths and exclusions (:class:`droneradar.model.Dataset`).
        sweeps: Tuples that start with a sweep (anything with ``time``,
            ``tilt`` and ``refl``), in time order.
        cache: Sector grids to reuse; built from ``data`` if omitted.
        masks: Path masks already rasterised for ``data``'s paths, keyed by
            flight and tilt, so a caller feeding sweeps a few at a time keeps
            them; filled in as new ones are made.

    Yields:
        The flight, its period at the sweep's time (``"during"`` or
        ``"control"``), the gates under its path that fit the flight
        envelope, and the sweep's tuple; for every flight with such a gate.
    """
    site = config.RADARS[site_id]
    cache = cache or SectorCache(site, data.boundary, data.sites)
    masks = {} if masks is None else masks
    takeoff = data.flights["takeoff"].to_numpy()
    landing = data.flights["landing"].to_numpy()
    margin = config.CONTROL_MINUTES * 60.0
    for item in sweeps:
        grid = item[0]
        found = cache.get(grid.tilt, grid.refl.shape)
        near = (takeoff - margin <= grid.time) & (grid.time <= landing + margin)
        for index in np.flatnonzero(near) if found is not None else ():
            flight = data.flights.iloc[index]
            period = data.period(flight, grid.time)
            key = (flight.flight_id, grid.tilt)
            if period and key not in masks:
                path = data.paths[flight.flight_id]
                masks[key] = path_mask(found[0], site, grid.tilt, path) & found[1]
            if period and masks[key].any():
                yield flight, period, masks[key], item
