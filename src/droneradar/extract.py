"""Read radar volumes and pull out the gates under each flight path.

Each volume is read once. From it come a precipitation measure for the city
and, for every flight window that needs the volume, the block of gates around
the flight path on each sweep of the lowest two tilts.
"""

from __future__ import annotations

import logging
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from droneradar import config, geometry
from droneradar.flights import load_paths
from droneradar.radar import volume_root

os.environ.setdefault("PYART_QUIET", "1")

log = logging.getLogger(__name__)

FIELDS = (
    "reflectivity",
    "velocity",
    "spectrum_width",
    "differential_reflectivity",
    "cross_correlation_ratio",
    "differential_phase",
    "clutter_filter_power_removed",
)
_PAD = config.BUFFER_GATES + config.WINDOW_MARGIN
_MAX_WORKERS = 8


@dataclass(frozen=True)
class Footprint:
    """A flight path as seen from one radar, independent of any sweep.

    Attributes:
        flight_id: Flight the path belongs to.
        azimuth: Radar azimuth of each densified path point, degrees.
        ground: Surface distance of each point from the radar, metres.
        alignment: Radial alignment of the motion at each point, 0 to 1.
        centre_azimuth: Azimuth of the middle of the path, degrees.
    """

    flight_id: str
    azimuth: NDArray[np.float64]
    ground: NDArray[np.float64]
    alignment: NDArray[np.float64]
    centre_azimuth: float


@dataclass
class SweepSample:
    """Gates around one flight path on one sweep.

    Attributes:
        flight_id: Flight the sample belongs to.
        window_id: Window the volume was fetched for.
        volume: File name of the source volume.
        sweep: Sweep index within the volume.
        time: Mean time of the sampled radials, seconds since the Unix epoch.
        elevation: Mean elevation of the sweep, degrees.
        has_velocity: Whether the sweep carries Doppler velocity at all.
        nyquist: Nyquist velocity reported by the file, m/s (0 if absent).
        azimuth: Azimuth of each sampled radial, degrees.
        slant: Slant range of each sampled gate, metres.
        core: Cells the path itself crosses.
        buffered: ``core`` grown by one gate and one radial.
        alignment: Largest radial alignment of the path near each cell.
        fields: Moment name mapped to a ``(radial, gate)`` block, NaN if masked.
    """

    flight_id: str
    window_id: str
    volume: str
    sweep: int
    time: float
    elevation: float
    has_velocity: bool
    nyquist: float
    azimuth: NDArray[np.float64]
    slant: NDArray[np.float64]
    core: NDArray[np.bool_]
    buffered: NDArray[np.bool_]
    alignment: NDArray[np.float64]
    fields: dict[str, NDArray[np.float32]] = field(default_factory=dict)


def make_footprint(site: config.RadarSite, flight_id: str, parts: list[np.ndarray]) -> Footprint:
    """Project a flight path into one radar's azimuth and range.

    Args:
        site: Radar the path is viewed from.
        flight_id: Flight identifier.
        parts: Polyline parts, each an ``(n, 2)`` array of ``lon, lat``.

    Returns:
        The densified path in radar coordinates.
    """
    azimuths, grounds, alignments = [], [], []
    for part in parts:
        lon, lat = geometry.densify(part[:, 0], part[:, 1], config.PATH_DENSIFY_M)
        azimuth, ground = geometry.azimuth_range(site.latitude, site.longitude, lat, lon)
        azimuths.append(azimuth)
        grounds.append(ground)
        alignments.append(geometry.radial_alignment(lon, lat, azimuth))
    azimuth = np.concatenate(azimuths)
    unit = np.exp(1j * np.radians(azimuth)).mean()
    return Footprint(
        flight_id=flight_id,
        azimuth=azimuth,
        ground=np.concatenate(grounds),
        alignment=np.concatenate(alignments),
        centre_azimuth=float(np.degrees(np.angle(unit)) % 360.0),
    )


def _volume_epoch(radar: Any) -> float:
    """Seconds since the Unix epoch at the volume's time origin."""
    stamp = radar.time["units"].rsplit(" ", 1)[-1]
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def _valid_count(radar: Any, name: str, rays: slice) -> int:
    """Number of unmasked gates of a moment within a sweep."""
    if name not in radar.fields:
        return 0
    return int((~np.ma.getmaskarray(radar.fields[name]["data"][rays])).sum())


def _block(radar: Any, name: str, rays: NDArray[np.intp], gates: slice) -> NDArray[np.float32]:
    """Copy a (radial, gate) block of one moment with masked gates as NaN."""
    data = radar.fields[name]["data"][rays][:, gates]
    return np.ma.filled(data.astype(np.float32), np.nan)


def precip_measure(radar: Any, site: config.RadarSite) -> dict[str, Any]:
    """Measure how much of the sky over the city holds precipitation-like echo.

    The sweep whose beam centre passes nearest 2 km above the city is used so
    that ground clutter does not count. A gate counts when reflectivity
    reaches the threshold and, where the sweep has it, correlation coefficient
    looks meteorological.

    Args:
        radar: Py-ART radar object for one volume.
        site: Radar the volume came from.

    Returns:
        Area fraction, the elevation used and whether correlation coefficient
        was applied. The fraction is NaN if no sweep had reflectivity.
    """
    azimuth_c, ground_c = geometry.azimuth_range(
        site.latitude, site.longitude, config.CITY_LAT, config.CITY_LON
    )
    best: tuple[float, bool, int] | None = None
    for sweep in range(radar.nsweeps):
        rays = radar.get_slice(sweep)
        if _valid_count(radar, "reflectivity", rays) == 0:
            continue
        angle = float(radar.fixed_angle["data"][sweep])
        slant = geometry.slant_range_m(ground_c, angle, site.antenna_msl_m)
        height = float(geometry.beam_height_m(slant, angle, site.antenna_msl_m)[0])
        miss = round(abs(height - config.PRECIP_BEAM_HEIGHT_M) / 50.0)
        has_rho = _valid_count(radar, "cross_correlation_ratio", rays) > 0
        candidate = (miss, not has_rho, sweep)
        if best is None or candidate < best:
            best = candidate
    if best is None:
        return {"precip_fraction": np.nan, "precip_elevation": np.nan, "precip_used_rhohv": False}
    sweep = best[2]
    rays = radar.get_slice(sweep)
    azimuth = np.radians(radar.azimuth["data"][rays])[:, None]
    ground = radar.range["data"][None, :] * np.cos(np.radians(radar.fixed_angle["data"][sweep]))
    east = ground * np.sin(azimuth) - ground_c[0] * np.sin(np.radians(azimuth_c[0]))
    north = ground * np.cos(azimuth) - ground_c[0] * np.cos(np.radians(azimuth_c[0]))
    over_city = east**2 + north**2 <= config.CITY_RADIUS_M**2
    refl = np.ma.filled(radar.fields["reflectivity"]["data"][rays].astype(np.float32), np.nan)
    wet = refl >= config.PRECIP_DBZ
    used_rho = not best[1]
    if used_rho:
        rho = np.ma.filled(
            radar.fields["cross_correlation_ratio"]["data"][rays].astype(np.float32), np.nan
        )
        wet &= rho >= config.PRECIP_RHOHV
    return {
        "precip_fraction": float(wet[over_city].sum() / max(int(over_city.sum()), 1)),
        "precip_elevation": float(radar.fixed_angle["data"][sweep]),
        "precip_used_rhohv": used_rho,
    }


def sample_sweep(
    radar: Any, sweep: int, site: config.RadarSite, footprint: Footprint
) -> dict[str, Any] | None:
    """Cut out the gates around one flight path on one sweep.

    Args:
        radar: Py-ART radar object for one volume.
        sweep: Sweep index.
        site: Radar the volume came from.
        footprint: The flight path in radar coordinates.

    Returns:
        Arrays for a :class:`SweepSample`, or None if the path is outside the
        sweep's coverage.
    """
    rays = radar.get_slice(sweep)
    azimuth = radar.azimuth["data"][rays]
    elevation = float(np.mean(radar.elevation["data"][rays]))
    rel = geometry.relative_azimuth(azimuth, footprint.centre_azimuth)
    order = np.argsort(rel)
    rel_sorted = rel[order]
    spacing = float(np.median(np.diff(rel_sorted)))
    ray_pos, miss = geometry.nearest_index(
        rel_sorted, geometry.relative_azimuth(footprint.azimuth, footprint.centre_azimuth)
    )
    ranges = radar.range["data"]
    slant = geometry.slant_range_m(footprint.ground, elevation, site.antenna_msl_m)
    gates = geometry.gate_index(slant, float(ranges[0]), float(ranges[1] - ranges[0]))
    keep = (miss <= spacing) & (gates >= 0) & (gates < ranges.size)
    if not keep.any():
        return None
    ray_lo = max(int(ray_pos[keep].min()) - _PAD, 0)
    ray_hi = min(int(ray_pos[keep].max()) + _PAD, rel_sorted.size - 1)
    gate_lo = max(int(gates[keep].min()) - _PAD, 0)
    gate_hi = min(int(gates[keep].max()) + _PAD, ranges.size - 1)
    mask = geometry.rasterize(
        ray_pos[keep] - ray_lo,
        gates[keep] - gate_lo,
        footprint.alignment[keep],
        (ray_hi - ray_lo + 1, gate_hi - gate_lo + 1),
        config.BUFFER_GATES,
    )
    picked = rays.start + order[ray_lo : ray_hi + 1]
    gate_slice = slice(gate_lo, gate_hi + 1)
    nyquist = (radar.instrument_parameters or {}).get("nyquist_velocity")
    return {
        "time": _volume_epoch(radar) + float(np.mean(radar.time["data"][picked])),
        "elevation": elevation,
        "has_velocity": _valid_count(radar, "velocity", rays) > 0,
        "nyquist": float(np.mean(nyquist["data"][picked])) if nyquist else 0.0,
        "azimuth": np.asarray(radar.azimuth["data"][picked], dtype=float),
        "slant": np.asarray(ranges[gate_slice], dtype=float),
        "core": mask.core,
        "buffered": mask.buffered,
        "alignment": mask.alignment,
        "fields": {
            name: _block(radar, name, picked, gate_slice) for name in FIELDS if name in radar.fields
        },
    }


def process_volume(
    path: str, site_id: str, jobs: list[tuple[str, Footprint]]
) -> tuple[dict[str, Any], list[SweepSample]]:
    """Read one volume and sample it for every window that needs it.

    Args:
        path: Local path of the Level II file.
        site_id: Radar identifier.
        jobs: ``(window_id, footprint)`` pairs to sample.

    Returns:
        A per-volume record (precipitation measure, scan pattern, any read
        error) and the sweep samples.
    """
    import pyart  # noqa: PLC0415  pylint: disable=import-outside-toplevel

    site = config.RADARS[site_id]
    name = Path(path).name
    record: dict[str, Any] = {"site": site_id, "volume": name, "error": ""}
    try:
        radar = pyart.io.read_nexrad_archive(path, linear_interp=False)
    except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
        record["error"] = f"{type(exc).__name__}: {exc}"
        return record, []
    record["vcp"] = radar.metadata.get("vcp_pattern")
    record["file_latitude"] = float(radar.latitude["data"][0])
    record["file_longitude"] = float(radar.longitude["data"][0])
    record["file_altitude_m"] = float(radar.altitude["data"][0])
    record.update(precip_measure(radar, site))
    fixed = np.round(radar.fixed_angle["data"], 1)
    lowest = np.unique(fixed)[: config.N_LOWEST_TILTS]
    record["lowest_tilts"] = "/".join(f"{angle:.1f}" for angle in lowest)
    samples: list[SweepSample] = []
    for sweep in np.flatnonzero(np.isin(fixed, lowest)):
        for window_id, footprint in jobs:
            cut = sample_sweep(radar, int(sweep), site, footprint)
            if cut is not None:
                samples.append(
                    SweepSample(
                        flight_id=footprint.flight_id,
                        window_id=window_id,
                        volume=name,
                        sweep=int(sweep),
                        **cut,
                    )
                )
    return record, samples


def pad_stack(blocks: list[np.ndarray], fill: Any, dtype: Any) -> np.ndarray:
    """Stack arrays of differing shape into one array, padding with a fill.

    Args:
        blocks: Arrays that share a number of dimensions.
        fill: Value for cells beyond an array's own extent.
        dtype: Output dtype.

    Returns:
        Array of shape ``(len(blocks), *largest_shape)``.
    """
    shape = tuple(max(block.shape[axis] for block in blocks) for axis in range(blocks[0].ndim))
    out = np.full((len(blocks), *shape), fill, dtype=dtype)
    for i, block in enumerate(blocks):
        out[(i, *tuple(slice(0, size) for size in block.shape))] = block
    return out


def save_samples(samples: list[SweepSample], dest: Path) -> None:
    """Write every sweep sample for one flight and radar to a single file.

    Args:
        samples: Samples for one (flight, radar) pair.
        dest: Output ``.npz`` path.
    """
    samples = sorted(samples, key=lambda item: (item.time, item.sweep))
    shapes = [item.core.shape for item in samples]
    arrays: dict[str, np.ndarray] = {
        "window_id": np.array([item.window_id for item in samples]),
        "volume": np.array([item.volume for item in samples]),
        "sweep": np.array([item.sweep for item in samples]),
        "time": np.array([item.time for item in samples]),
        "elevation": np.array([item.elevation for item in samples]),
        "has_velocity": np.array([item.has_velocity for item in samples]),
        "nyquist": np.array([item.nyquist for item in samples]),
        "n_radials": np.array([shape[0] for shape in shapes]),
        "n_gates": np.array([shape[1] for shape in shapes]),
        "azimuth": pad_stack([item.azimuth for item in samples], np.nan, np.float64),
        "slant": pad_stack([item.slant for item in samples], np.nan, np.float64),
        "core": pad_stack([item.core for item in samples], False, bool),
        "buffered": pad_stack([item.buffered for item in samples], False, bool),
        "alignment": pad_stack([item.alignment for item in samples], 0.0, np.float32),
    }
    for name in FIELDS:
        blocks = [
            item.fields.get(name, np.full(item.core.shape, np.nan, dtype=np.float32))
            for item in samples
        ]
        arrays[name] = pad_stack(blocks, np.nan, np.float32)
    dest.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(dest, **arrays)


def load_samples(path: Path) -> dict[str, np.ndarray]:
    """Read a file written by :func:`save_samples` fully into memory.

    Args:
        path: ``.npz`` path.

    Returns:
        Array name mapped to array.
    """
    with np.load(path) as archive:
        return {name: archive[name] for name in archive.files}


def run(data_dir: Path) -> None:
    """Sample every planned volume and write per-flight gate files.

    Args:
        data_dir: Cache directory holding ``flights/`` and ``radar/``. Output
            goes to ``extract/SITE/<flight_id>.npz`` and
            ``extract/volumes.csv``.
    """
    plan = pd.read_csv(data_dir / "radar" / "plan.csv")
    paths = load_paths(data_dir)
    tasks: list[tuple[str, str, list[tuple[str, Footprint]]]] = []
    for site_id, site in config.RADARS.items():
        footprints = {
            flight_id: make_footprint(site, flight_id, parts)
            for flight_id, parts in paths.items()
            if parts
        }
        site_plan = plan[plan["site"] == site_id]
        for local_path, group in site_plan.groupby("local_path"):
            jobs = [
                (row.window_id, footprints[row.flight_id])
                for row in group.itertuples()
                if row.flight_id in footprints
            ]
            tasks.append((str(volume_root(data_dir) / local_path), site_id, jobs))
    log.info("Sampling %d volumes", len(tasks))
    records: list[dict[str, Any]] = []
    grouped: dict[tuple[str, str], list[SweepSample]] = {}
    workers = min(_MAX_WORKERS, os.cpu_count() or 1)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        results = pool.map(process_volume, *zip(*tasks, strict=True), chunksize=4)
        for done, (record, samples) in enumerate(results, start=1):
            records.append(record)
            if record["error"]:
                log.warning("Could not read %s: %s", record["volume"], record["error"])
            for sample in samples:
                grouped.setdefault((record["site"], sample.flight_id), []).append(sample)
            if done % 200 == 0:
                log.info("Sampled %d of %d volumes", done, len(tasks))
    out = data_dir / "extract"
    out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(records).to_csv(out / "volumes.csv", index=False)
    for (site_id, flight_id), samples in grouped.items():
        save_samples(samples, out / site_id / f"{flight_id}.npz")
    log.info("Wrote %d flight-radar files to %s", len(grouped), out)
