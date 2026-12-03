"""Beam geometry: 4/3 earth propagation, path-to-gate mapping, radar equation.

Heights are metres above mean sea level, ranges are metres, angles are
degrees. New Orleans is within a few metres of sea level, so the code treats
height above ground and height above sea level as the same thing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeAlias

import numpy as np
from numpy.typing import ArrayLike, NDArray
from pyproj import Geod
from scipy import ndimage

EARTH_RADIUS_M = 6_371_000.0
EFFECTIVE_RADIUS_M = EARTH_RADIUS_M * 4.0 / 3.0
_GEOD = Geod(ellps="WGS84")
_TWO_WAY_LOSS_COEFF = 2.0 * 10.0 * np.log10(np.e) * 4.0 * np.log(2.0)  # 24.08 dB
_MIN_SEGMENT_M = 0.5

FloatArray: TypeAlias = NDArray[np.float64]


def beam_height_m(slant_m: ArrayLike, elev_deg: float, antenna_msl_m: float) -> FloatArray:
    """Height of the beam axis under the 4/3 effective earth radius model.

    Args:
        slant_m: Slant range from the antenna, metres.
        elev_deg: Antenna elevation angle, degrees.
        antenna_msl_m: Antenna height above mean sea level, metres.

    Returns:
        Beam axis height above mean sea level, metres.
    """
    slant = np.asarray(slant_m, dtype=float)
    origin = EFFECTIVE_RADIUS_M + antenna_msl_m
    sin_el = np.sin(np.radians(elev_deg))
    return np.sqrt(slant**2 + origin**2 + 2.0 * slant * origin * sin_el) - EFFECTIVE_RADIUS_M


def ground_range_m(slant_m: ArrayLike, elev_deg: float, antenna_msl_m: float) -> FloatArray:
    """Great-circle distance along the surface to the point under the beam axis.

    Args:
        slant_m: Slant range from the antenna, metres.
        elev_deg: Antenna elevation angle, degrees.
        antenna_msl_m: Antenna height above mean sea level, metres.

    Returns:
        Surface distance from the radar, metres.
    """
    slant = np.asarray(slant_m, dtype=float)
    height = beam_height_m(slant, elev_deg, antenna_msl_m)
    ratio = slant * np.cos(np.radians(elev_deg)) / (EFFECTIVE_RADIUS_M + height)
    return EFFECTIVE_RADIUS_M * np.arcsin(ratio)


def slant_range_m(ground_m: ArrayLike, elev_deg: float, antenna_msl_m: float) -> FloatArray:
    """Slant range at which the beam axis passes over a surface distance.

    This is the exact inverse of :func:`ground_range_m`.

    Args:
        ground_m: Surface distance from the radar, metres.
        elev_deg: Antenna elevation angle, degrees.
        antenna_msl_m: Antenna height above mean sea level, metres.

    Returns:
        Slant range from the antenna, metres.
    """
    central = np.asarray(ground_m, dtype=float) / EFFECTIVE_RADIUS_M
    origin = EFFECTIVE_RADIUS_M + antenna_msl_m
    elev = np.radians(elev_deg)
    return origin * np.sin(central) / np.cos(elev + central)


def target_elevation_deg(
    ground_m: ArrayLike, target_msl_m: float, antenna_msl_m: float
) -> FloatArray:
    """Apparent elevation angle of a target as seen from the antenna.

    Args:
        ground_m: Surface distance from the radar to the target, metres.
        target_msl_m: Target height above mean sea level, metres.
        antenna_msl_m: Antenna height above mean sea level, metres.

    Returns:
        Elevation angle under the 4/3 earth model, degrees.
    """
    central = np.asarray(ground_m, dtype=float) / EFFECTIVE_RADIUS_M
    origin = EFFECTIVE_RADIUS_M + antenna_msl_m
    target = EFFECTIVE_RADIUS_M + target_msl_m
    horizontal = target * np.sin(central)
    vertical = target * np.cos(central) - origin
    return np.degrees(np.arctan2(vertical, horizontal))


def two_way_beam_loss_db(off_axis_deg: ArrayLike, beamwidth_deg: float) -> FloatArray:
    """Two-way loss of a Gaussian beam for a target off the beam axis.

    Args:
        off_axis_deg: Angle between the beam axis and the target, degrees.
        beamwidth_deg: Full one-way 3 dB beamwidth, degrees.

    Returns:
        Loss in dB (non-negative); 6.02 dB at half a beamwidth off axis.
    """
    ratio = np.asarray(off_axis_deg, dtype=float) / beamwidth_deg
    return _TWO_WAY_LOSS_COEFF * ratio**2


def point_target_dbz(
    rcs_m2: float,
    slant_m: ArrayLike,
    wavelength_m: float,
    beamwidth_deg: float,
    gate_m: float,
    *,
    off_axis_deg: ArrayLike = 0.0,
    dielectric_k2: float = 0.93,
) -> FloatArray:
    """Equivalent reflectivity factor a radar reports for one point target.

    The target's cross-section is spread over the pulse volume
    ``pi * r^2 * theta^2 * h / (8 ln 2)`` and converted with the Rayleigh
    relation ``Z = eta * lambda^4 / (pi^5 |K|^2)``.

    Args:
        rcs_m2: Radar cross-section of the target, square metres.
        slant_m: Slant range to the target, metres.
        wavelength_m: Radar wavelength, metres.
        beamwidth_deg: Full one-way 3 dB beamwidth, degrees.
        gate_m: Range resolution, metres (gate spacing is used as a stand-in).
        off_axis_deg: Angle between the beam axis and the target, degrees.
        dielectric_k2: Dielectric factor ``|K|^2`` assumed by the radar.

    Returns:
        Equivalent reflectivity in dBZ.
    """
    slant = np.asarray(slant_m, dtype=float)
    theta = np.radians(beamwidth_deg)
    volume = np.pi * slant**2 * theta**2 * gate_m / (8.0 * np.log(2.0))
    eta = rcs_m2 / volume
    z_linear = 1e18 * eta * wavelength_m**4 / (np.pi**5 * dielectric_k2)
    return 10.0 * np.log10(z_linear) - two_way_beam_loss_db(off_axis_deg, beamwidth_deg)


def azimuth_range(
    site_lat: float, site_lon: float, lats: ArrayLike, lons: ArrayLike
) -> tuple[FloatArray, FloatArray]:
    """Azimuth and surface distance from a radar to one or more points.

    Args:
        site_lat: Radar latitude, degrees north.
        site_lon: Radar longitude, degrees east.
        lats: Target latitudes, degrees north.
        lons: Target longitudes, degrees east.

    Returns:
        Tuple of azimuth in degrees clockwise from true north in ``[0, 360)``
        and geodesic surface distance in metres.
    """
    lat = np.atleast_1d(np.asarray(lats, dtype=float))
    lon = np.atleast_1d(np.asarray(lons, dtype=float))
    forward, _, distance = _GEOD.inv(
        np.full_like(lon, site_lon), np.full_like(lat, site_lat), lon, lat
    )
    return np.asarray(forward) % 360.0, np.asarray(distance)


def gate_positions(
    site_lat: float, site_lon: float, azimuths_deg: ArrayLike, grounds_m: ArrayLike
) -> tuple[FloatArray, FloatArray]:
    """Latitude and longitude of every (radial, gate) cell of a sweep sector.

    Args:
        site_lat: Radar latitude, degrees north.
        site_lon: Radar longitude, degrees east.
        azimuths_deg: Azimuth of each radial, degrees.
        grounds_m: Surface distance of each gate, metres.

    Returns:
        Tuple of latitude and longitude grids shaped ``(n_radials, n_gates)``.
    """
    azimuth = np.asarray(azimuths_deg, dtype=float)[:, None]
    ground = np.asarray(grounds_m, dtype=float)[None, :]
    azimuth, ground = np.broadcast_arrays(azimuth, ground)
    lon, lat, _ = _GEOD.fwd(
        np.full(azimuth.shape, site_lon), np.full(azimuth.shape, site_lat), azimuth, ground
    )
    return np.asarray(lat), np.asarray(lon)


def local_distance_m(lat: float, lon: float, lats: ArrayLike, lons: ArrayLike) -> FloatArray:
    """Fast flat-earth distance from one point to many nearby points.

    Accurate to well under 1% over the few kilometres this project needs.

    Args:
        lat: Reference latitude, degrees north.
        lon: Reference longitude, degrees east.
        lats: Other latitudes, degrees north.
        lons: Other longitudes, degrees east.

    Returns:
        Distances in metres.
    """
    north = (np.asarray(lats, dtype=float) - lat) * 110_850.0
    east = (np.asarray(lons, dtype=float) - lon) * 111_320.0 * np.cos(np.radians(lat))
    return np.hypot(north, east)


def path_length_m(lons: ArrayLike, lats: ArrayLike) -> float:
    """Geodesic length of a polyline.

    Args:
        lons: Vertex longitudes, degrees east.
        lats: Vertex latitudes, degrees north.

    Returns:
        Length in metres (0.0 for fewer than two vertices).
    """
    lon = np.asarray(lons, dtype=float)
    if lon.size < 2:
        return 0.0
    return float(_GEOD.line_length(lon, np.asarray(lats, dtype=float)))


def densify(lons: ArrayLike, lats: ArrayLike, max_step_m: float) -> tuple[FloatArray, FloatArray]:
    """Insert points so that no polyline segment is longer than a step.

    Args:
        lons: Vertex longitudes, degrees east.
        lats: Vertex latitudes, degrees north.
        max_step_m: Longest allowed spacing between output points, metres.

    Returns:
        Tuple of densified longitudes and latitudes. Original vertices are kept.
    """
    lon = np.asarray(lons, dtype=float)
    lat = np.asarray(lats, dtype=float)
    if lon.size < 2:
        return lon.copy(), lat.copy()
    _, _, seg = _GEOD.inv(lon[:-1], lat[:-1], lon[1:], lat[1:])
    out_lon: list[FloatArray] = []
    out_lat: list[FloatArray] = []
    for i, length in enumerate(np.asarray(seg)):
        pieces = max(1, int(np.ceil(length / max_step_m)))
        frac = np.arange(pieces) / pieces
        out_lon.append(lon[i] + frac * (lon[i + 1] - lon[i]))
        out_lat.append(lat[i] + frac * (lat[i + 1] - lat[i]))
    out_lon.append(lon[-1:])
    out_lat.append(lat[-1:])
    return np.concatenate(out_lon), np.concatenate(out_lat)


def radial_alignment(lons: ArrayLike, lats: ArrayLike, azimuths_deg: ArrayLike) -> FloatArray:
    """How much of the motion along a path points toward or away from the radar.

    For each point the direction of travel to the next point is compared with
    the radar azimuth. Travel straight along the beam gives 1, travel across
    the beam gives 0. Points with no measurable movement (hovering) get 1,
    because the log gives no direction for them and the test must not rule
    them out.

    Args:
        lons: Path longitudes, degrees east.
        lats: Path latitudes, degrees north.
        azimuths_deg: Radar azimuth of each point, degrees.

    Returns:
        ``|cos(bearing - azimuth)|`` for every point, in ``[0, 1]``.
    """
    lon = np.asarray(lons, dtype=float)
    lat = np.asarray(lats, dtype=float)
    azimuth = np.asarray(azimuths_deg, dtype=float)
    if lon.size < 2:
        return np.ones(lon.size)
    bearing, _, length = _GEOD.inv(lon[:-1], lat[:-1], lon[1:], lat[1:])
    align = np.abs(np.cos(np.radians(np.asarray(bearing) - azimuth[:-1])))
    align = np.where(np.asarray(length) < _MIN_SEGMENT_M, 1.0, align)
    return np.append(align, align[-1])


def relative_azimuth(azimuth_deg: ArrayLike, centre_deg: ArrayLike) -> FloatArray:
    """Wrap azimuths into ``[-180, 180)`` around a centre direction.

    Args:
        azimuth_deg: Azimuths, degrees.
        centre_deg: Direction that maps to zero, degrees; one value, or an
            array that broadcasts against ``azimuth_deg``.

    Returns:
        Signed angular offsets from the centre, degrees.
    """
    offset = np.asarray(azimuth_deg, dtype=float) - np.asarray(centre_deg, dtype=float)
    return (offset + 180.0) % 360.0 - 180.0


def nearest_index(
    sorted_values: ArrayLike, queries: ArrayLike
) -> tuple[NDArray[np.intp], FloatArray]:
    """Find the nearest element of a sorted array for each query.

    Args:
        sorted_values: Ascending values.
        queries: Values to look up.

    Returns:
        Tuple of the index of the nearest element and the absolute difference.
    """
    values = np.asarray(sorted_values, dtype=float)
    query = np.asarray(queries, dtype=float)
    right = np.clip(np.searchsorted(values, query), 1, values.size - 1)
    left = right - 1
    pick_left = np.abs(query - values[left]) <= np.abs(values[right] - query)
    index = np.where(pick_left, left, right)
    return index, np.abs(values[index] - query)


def gate_index(slant_m: ArrayLike, first_gate_m: float, spacing_m: float) -> NDArray[np.intp]:
    """Index of the range gate whose centre is nearest a slant range.

    Args:
        slant_m: Slant range, metres.
        first_gate_m: Slant range of the centre of gate 0, metres.
        spacing_m: Gate spacing, metres.

    Returns:
        Integer gate indices (may be out of bounds; callers must clip).
    """
    return np.rint((np.asarray(slant_m, dtype=float) - first_gate_m) / spacing_m).astype(np.intp)


@dataclass(frozen=True)
class GateMask:
    """A flight path rasterised onto one sweep's (radial, gate) grid.

    Attributes:
        core: True where the path itself falls.
        buffered: ``core`` grown by the buffer in both directions.
        alignment: Largest radial alignment of the path in each cell, spread
            over the same buffer; zero where the path never comes near.
    """

    core: NDArray[np.bool_]
    buffered: NDArray[np.bool_]
    alignment: FloatArray


def rasterize(
    ray_idx: ArrayLike,
    gate_idx: ArrayLike,
    alignment: ArrayLike,
    shape: tuple[int, int],
    buffer: int,
) -> GateMask:
    """Burn path points into a (radial, gate) grid and buffer the result.

    Args:
        ray_idx: Radial index of each path point.
        gate_idx: Gate index of each path point.
        alignment: Radial alignment of each path point.
        shape: Grid shape as ``(n_radials, n_gates)``.
        buffer: Cells to grow the mask by in azimuth and in range.

    Returns:
        The core mask, the buffered mask and the buffered alignment grid.
        Points outside the grid are ignored.
    """
    rays = np.asarray(ray_idx, dtype=np.intp)
    gates = np.asarray(gate_idx, dtype=np.intp)
    align = np.asarray(alignment, dtype=float)
    inside = (rays >= 0) & (rays < shape[0]) & (gates >= 0) & (gates < shape[1])
    core = np.zeros(shape, dtype=bool)
    grid = np.zeros(shape, dtype=float)
    core[rays[inside], gates[inside]] = True
    np.maximum.at(grid, (rays[inside], gates[inside]), align[inside])
    size = 2 * buffer + 1
    buffered = ndimage.binary_dilation(core, structure=np.ones((size, size), dtype=bool))
    spread = ndimage.maximum_filter(grid, size=size, mode="constant", cval=0.0)
    return GateMask(core=core, buffered=buffered, alignment=spread)
