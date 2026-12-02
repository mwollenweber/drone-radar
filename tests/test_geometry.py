"""Tests for beam geometry and path-to-gate mapping."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import numpy as np
import pytest

from droneradar import config, geometry


def test_beam_height_matches_textbook_approximation():
    # h ~= r sin(el) + r^2 cos^2(el) / (2 * 4/3 * Re) for a radar at sea level.
    slant, elev = 100_000.0, 0.5
    approx = slant * np.sin(np.radians(elev)) + (slant * np.cos(np.radians(elev))) ** 2 / (
        2 * geometry.EFFECTIVE_RADIUS_M
    )
    assert geometry.beam_height_m(slant, elev, 0.0) == pytest.approx(approx, abs=1.0)
    assert approx == pytest.approx(1461.2, abs=0.5)


def test_beam_height_at_zero_range_is_antenna_height():
    assert geometry.beam_height_m(0.0, 0.3, 47.9) == pytest.approx(47.9, abs=1e-6)


def test_beam_height_grows_with_range_and_elevation():
    ranges = np.array([10e3, 30e3, 70e3])
    low = geometry.beam_height_m(ranges, 0.3, 30.0)
    high = geometry.beam_height_m(ranges, 1.0, 30.0)
    assert np.all(np.diff(low) > 0)
    assert np.all(high > low)


@pytest.mark.parametrize("elev", [0.3, 0.5, 1.0, 6.0])
@pytest.mark.parametrize("antenna", [0.0, 30.2, 47.9])
def test_slant_and_ground_range_are_inverses(elev, antenna):
    slant = np.array([1_000.0, 30_000.0, 71_000.0, 150_000.0])
    ground = geometry.ground_range_m(slant, elev, antenna)
    assert geometry.slant_range_m(ground, elev, antenna) == pytest.approx(slant, rel=1e-9)
    assert np.all(ground < slant)


def test_target_on_beam_axis_is_seen_at_the_tilt_angle():
    site = config.KHDC
    slant = 71_000.0
    ground = geometry.ground_range_m(slant, 0.3, site.antenna_msl_m)
    height = float(geometry.beam_height_m(slant, 0.3, site.antenna_msl_m))
    seen = geometry.target_elevation_deg(ground, height, site.antenna_msl_m)
    assert float(seen) == pytest.approx(0.3, abs=1e-6)


def test_target_at_ground_is_below_the_horizon_at_long_range():
    seen = geometry.target_elevation_deg(71_000.0, 0.0, config.KHDC.antenna_msl_m)
    assert float(seen) < 0.0


def test_two_way_beam_loss():
    assert float(geometry.two_way_beam_loss_db(0.0, 0.95)) == 0.0
    assert float(geometry.two_way_beam_loss_db(0.475, 0.95)) == pytest.approx(6.02, abs=0.01)
    assert float(geometry.two_way_beam_loss_db(0.95, 0.95)) == pytest.approx(24.08, abs=0.01)


def test_point_target_dbz_hand_calculation():
    # 0.01 m^2 at 71 km, 10 cm wavelength, 0.95 deg beam, 250 m gate.
    theta = np.radians(0.95)
    volume = np.pi * 71_000.0**2 * theta**2 * 250.0 / (8 * np.log(2))
    z = 1e18 * (0.01 / volume) * 0.10**4 / (np.pi**5 * 0.93)
    got = geometry.point_target_dbz(0.01, 71_000.0, 0.10, 0.95, 250.0)
    assert float(got) == pytest.approx(10 * np.log10(z), abs=1e-9)
    assert 10.0 < float(got) < 14.0


def test_point_target_dbz_scaling():
    base = float(geometry.point_target_dbz(0.01, 30_000.0, 0.0533, 0.55, 150.0))
    tenfold = float(geometry.point_target_dbz(0.1, 30_000.0, 0.0533, 0.55, 150.0))
    far = float(geometry.point_target_dbz(0.01, 60_000.0, 0.0533, 0.55, 150.0))
    edge = float(geometry.point_target_dbz(0.01, 30_000.0, 0.0533, 0.55, 150.0, off_axis_deg=0.275))
    assert tenfold - base == pytest.approx(10.0, abs=1e-9)
    assert base - far == pytest.approx(20 * np.log10(2), abs=1e-9)
    assert base - edge == pytest.approx(6.02, abs=0.01)


def test_azimuth_range_cardinal_directions():
    lat, lon = 30.0, -90.0
    az, dist = geometry.azimuth_range(
        lat, lon, [30.1, 30.0, 29.9, 30.0], [-90.0, -89.9, -90.0, -90.1]
    )
    assert az == pytest.approx([0.0, 90.0, 180.0, 270.0], abs=0.05)
    assert dist[0] == pytest.approx(11_086, rel=0.002)  # 0.1 deg of latitude
    assert dist[1] == pytest.approx(9_648, rel=0.002)  # 0.1 deg of longitude at 30 N


def test_azimuth_range_radars_to_downtown():
    for site, expected_km, expected_az in ((config.KHDC, 71.0, 153.0), (config.TMSY, 30.0, 87.6)):
        az, dist = geometry.azimuth_range(site.latitude, site.longitude, 29.95, -90.07)
        assert dist[0] / 1000 == pytest.approx(expected_km, abs=1.0)
        assert az[0] == pytest.approx(expected_az, abs=1.0)


def test_path_length_and_densify():
    lons = np.array([-90.07, -90.06, -90.06])
    lats = np.array([29.95, 29.95, 29.96])
    length = geometry.path_length_m(lons, lats)
    assert length == pytest.approx(965 + 1109, rel=0.01)
    dense_lon, dense_lat = geometry.densify(lons, lats, 50.0)
    assert geometry.path_length_m(dense_lon, dense_lat) == pytest.approx(length, rel=1e-4)
    steps = [
        geometry.path_length_m(dense_lon[i : i + 2], dense_lat[i : i + 2])
        for i in range(dense_lon.size - 1)
    ]
    assert max(steps) <= 50.0 + 1e-6
    for lon, lat in zip(lons, lats, strict=True):
        assert np.any(np.isclose(dense_lon, lon) & np.isclose(dense_lat, lat))


def test_densify_and_length_of_single_point():
    lon, lat = geometry.densify([-90.0], [30.0], 50.0)
    assert lon.tolist() == [-90.0]
    assert lat.tolist() == [30.0]
    assert geometry.path_length_m([-90.0], [30.0]) == 0.0


def test_radial_alignment_along_and_across_the_beam():
    site = config.TMSY
    # Due east of the radar: flying east is radial, flying north is tangential.
    east_lon, east_lat = [-90.10, -90.09], [site.latitude, site.latitude]
    north_lon, north_lat = [-90.10, -90.10], [site.latitude, site.latitude + 0.01]
    az_e, _ = geometry.azimuth_range(site.latitude, site.longitude, east_lat, east_lon)
    az_n, _ = geometry.azimuth_range(site.latitude, site.longitude, north_lat, north_lon)
    assert geometry.radial_alignment(east_lon, east_lat, az_e)[0] == pytest.approx(1.0, abs=1e-3)
    assert geometry.radial_alignment(north_lon, north_lat, az_n)[0] == pytest.approx(0.0, abs=1e-2)


def test_radial_alignment_of_hover_is_permissive():
    align = geometry.radial_alignment([-90.1, -90.1], [29.94, 29.94], [90.0, 90.0])
    assert align.tolist() == [1.0, 1.0]


def test_relative_azimuth_wraps():
    rel = geometry.relative_azimuth([359.0, 1.0, 180.0, 90.0], 0.0)
    assert rel.tolist() == [-1.0, 1.0, -180.0, 90.0]
    assert geometry.relative_azimuth([10.0], 350.0).tolist() == [20.0]


def test_nearest_index():
    values = np.array([-1.5, -0.5, 0.5, 1.5])
    index, miss = geometry.nearest_index(values, [-1.4, 0.1, 9.0, -9.0])
    assert index.tolist() == [0, 2, 3, 0]
    assert miss == pytest.approx([0.1, 0.4, 7.5, 7.5])


def test_gate_index_rounds_to_nearest_centre():
    # KHDC: first gate centre 2125 m, 250 m spacing.
    idx = geometry.gate_index([2125.0, 2249.0, 2251.0, 71_000.0], 2125.0, 250.0)
    assert idx.tolist() == [0, 0, 1, 276]


def test_rasterize_buffers_one_gate_and_one_radial():
    mask = geometry.rasterize([3, 3], [4, 5], [0.2, 0.9], (7, 10), buffer=1)
    assert mask.core.sum() == 2
    assert mask.core[3, 4]
    assert mask.core[3, 5]
    expected = np.zeros((7, 10), dtype=bool)
    expected[2:5, 3:7] = True
    assert np.array_equal(mask.buffered, expected)
    assert mask.alignment[3, 4] == pytest.approx(0.9)  # spread from the neighbouring cell
    assert mask.alignment[2, 3] == pytest.approx(0.2)
    assert mask.alignment[0, 0] == 0.0


def test_rasterize_ignores_points_outside_the_grid():
    mask = geometry.rasterize([-1, 2, 99], [0, 2, 0], [1.0, 0.5, 1.0], (5, 5), buffer=1)
    assert mask.core.sum() == 1
    assert mask.buffered.sum() == 9


def test_path_maps_to_expected_gate_on_a_synthetic_sweep():
    # A point 30 km due east of TMSY lands in the 90 deg radial, gate 200.
    site = config.TMSY
    lon = site.longitude + 0.3111
    az, ground = geometry.azimuth_range(site.latitude, site.longitude, [site.latitude], [lon])
    slant = geometry.slant_range_m(ground, 0.3, site.antenna_msl_m)
    rays = np.arange(0.5, 360.0, 1.0)
    rel = np.sort(geometry.relative_azimuth(rays, 90.0))
    ray, miss = geometry.nearest_index(rel, geometry.relative_azimuth(az, 90.0))
    assert rel[ray[0]] == pytest.approx(-0.5, abs=1.01)
    assert miss[0] <= 0.5
    assert geometry.gate_index(slant, 0.0, site.gate_m)[0] == pytest.approx(200, abs=1)
