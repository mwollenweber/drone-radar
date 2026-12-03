"""Tests for reading a volume onto sector grids."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring,protected-access

import logging

import numpy as np
import pytest

from droneradar import config, grids, tracking

SQUARE = np.array([[-90.10, 29.90], [-90.00, 29.90], [-90.00, 30.00], [-90.10, 30.00]])
FIELDS = ("reflectivity", "velocity", "spectrum_width")


class FakeVolume:
    """The parts of a Py-ART radar object that the grid code reads.

    Every gate's reflectivity holds the azimuth of its ray, so a resampled
    grid shows which ray each sector bin was filled from.
    """

    def __init__(self, sweeps, n_gates, first_gate_m=0.0, gate_m=150.0):
        """Build from ``(tilt, ray azimuths, has_velocity)`` per sweep."""
        self.nsweeps = len(sweeps)
        self._slices = []
        azimuths, blocks, masks = [], [], []
        for _, azimuth, has_velocity in sweeps:
            start = sum(len(part) for part in azimuths)
            self._slices.append(slice(start, start + len(azimuth)))
            azimuths.append(np.asarray(azimuth, dtype=float))
            blocks.append(np.repeat(azimuths[-1][:, None], n_gates, axis=1))
            masks.append(np.full(blocks[-1].shape, not has_velocity))
        self.azimuth = {"data": np.concatenate(azimuths)}
        self.range = {"data": first_gate_m + gate_m * np.arange(n_gates)}
        self.fixed_angle = {"data": np.array([tilt for tilt, _, _ in sweeps])}
        self.time = {
            "units": "seconds since 2026-12-02T20:00:00Z",
            "data": np.arange(self.azimuth["data"].size, dtype=float),
        }
        values = np.concatenate(blocks)
        self.fields = {name: {"data": np.ma.masked_invalid(values.copy())} for name in FIELDS}
        self.fields["velocity"]["data"] = np.ma.masked_array(values, np.concatenate(masks))

    def get_slice(self, sweep):
        """Return the rays of one sweep."""
        return self._slices[sweep]


def _sector(azimuth, gates=6, gate_lo=10):
    azimuth = np.asarray(azimuth, dtype=float)
    blank = np.zeros((azimuth.size, gates))
    return grids.Sector(azimuth, gate_lo, blank, blank, blank.astype(bool))


def _rays(start, spacing=0.5):
    return (start + spacing * np.arange(int(360 / spacing))) % 360.0


@pytest.mark.parametrize(
    "bins",
    [
        [44.25, 44.75, 45.25],
        [179.25, 179.75, 180.25, 180.75],
        [299.75, 300.25, 300.75],
        [358.75, 359.25, 359.75, 0.25, 0.75],
    ],
)
def test_resample_takes_the_ray_nearest_each_bin_at_any_azimuth(bins):
    volume = FakeVolume([(0.3, _rays(123.25), True)], n_gates=40)
    grid = grids._resample(volume, 0, _sector(bins))
    assert grid is not None
    assert grid.refl.shape == (len(bins), 6)
    assert grid.refl[:, 0].tolist() == bins
    assert grid.tilt == 0.3


def test_resample_leaves_a_bin_empty_when_no_ray_is_close():
    azimuth = _rays(0.25)
    azimuth = azimuth[np.abs(azimuth - 300.25) > 0.4]
    volume = FakeVolume([(0.3, azimuth, True)], n_gates=40)
    grid = grids._resample(volume, 0, _sector([299.75, 300.25, 300.75]))
    assert grid.refl[0, 0] == 299.75
    assert np.isnan(grid.refl[1]).all()
    assert grid.refl[2, 0] == 300.75
    assert grids._resample(volume, 0, _sector([300.25, 300.25])) is None


def test_resample_times_come_from_the_rays_used():
    volume = FakeVolume([(0.3, _rays(0.25), True)], n_gates=40)
    grid = grids._resample(volume, 0, _sector([10.25, 10.75]))
    start = 1796241600.0  # 2026-12-02T20:00:00Z
    assert grid.time == pytest.approx(start + 20.5)  # rays 20 and 21, one second apart


def _volume(monkeypatch, sweeps, precip=0.02, **layout):
    pyart = pytest.importorskip("pyart")
    volume = FakeVolume(sweeps, n_gates=400, **layout)
    monkeypatch.setattr(pyart.io, "read_nexrad_archive", lambda path, **kwargs: volume)
    monkeypatch.setattr(grids, "precip_measure", lambda radar, site: {"precip_fraction": precip})
    return volume


def test_scan_volume_keeps_the_low_doppler_sweeps_in_time_order(monkeypatch):
    rays = _rays(0.0, 1.0)
    _volume(
        monkeypatch,
        [(0.3, rays, False), (0.3, rays, True), (1.0, rays, True), (2.0, rays, True)],
    )
    found, precip, error = grids.scan_volume("unused", "TMSY", [SQUARE])
    assert error == ""
    assert precip == 0.02
    assert [grid.tilt for grid in found] == [0.3, 1.0]  # no surveillance sweep, no third tilt
    assert found[0].time < found[1].time
    sector = grids.build_sector(config.TMSY, tracking.CityMask([SQUARE]), 0.3)
    assert found[0].refl.shape == sector.lat.shape
    assert found[0].refl[:, 0].tolist() == sector.azimuth.tolist()


def test_scan_volume_rejects_an_unexpected_gate_layout(monkeypatch):
    _volume(monkeypatch, [(0.3, _rays(0.0, 1.0), True)], gate_m=250.0)
    found, precip, error = grids.scan_volume("unused", "TMSY", [SQUARE])
    assert found == []
    assert np.isnan(precip)
    assert error == "unexpected gate layout"


def test_scan_volume_reports_a_read_error(monkeypatch):
    pyart = pytest.importorskip("pyart")

    def broken(path, **kwargs):
        raise OSError(f"cannot read {path}")

    monkeypatch.setattr(pyart.io, "read_nexrad_archive", broken)
    found, _, error = grids.scan_volume("bad-file", "TMSY", [SQUARE])
    assert found == []
    assert error == "OSError: cannot read bad-file"


def test_scan_volume_reports_a_radar_that_is_not_selected(monkeypatch):
    pytest.importorskip("pyart")
    monkeypatch.setattr(config, "RADARS", {"KHDC": config.KHDC})
    found, precip, error = grids.scan_volume("unused", "TMSY", [SQUARE])
    assert found == []
    assert np.isnan(precip)
    assert error == "KeyError: 'TMSY'"


def _fake_scan(calls):
    block = np.full((3, 4), 5.0, dtype=np.float32)

    def scan(path, _site_id, _boundary):
        calls.append(path)
        return [grids.SweepGrid(60.0, 0.3, block, block.copy(), block.copy())], 0.02, ""

    return scan


def test_scan_to_cache_stores_a_scan_once_and_leaves_no_partial_file(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(grids, "scan_volume", _fake_scan(calls))
    dest = tmp_path / "TMSY" / "TMSY20261202_200000_V08.npz"
    first = grids.scan_to_cache("vol/TMSY20261202_200000_V08", "TMSY", [SQUARE], str(dest))
    again = grids.scan_to_cache("vol/TMSY20261202_200000_V08", "TMSY", [SQUARE], str(dest))
    assert first == again
    assert first == {
        "site": "TMSY",
        "volume": "TMSY20261202_200000_V08",
        "precip": 0.02,
        "error": "",
    }
    assert len(calls) == 1
    assert [path.name for path in dest.parent.iterdir()] == [dest.name]
    assert [grid.time for grid in grids.load_scan(dest)] == [60.0]


def test_scan_to_cache_scans_again_when_the_stored_scan_is_unreadable(
    tmp_path, monkeypatch, caplog
):
    calls = []
    monkeypatch.setattr(grids, "scan_volume", _fake_scan(calls))
    dest = tmp_path / "TMSY" / "TMSY20261202_200000_V08.npz"
    dest.parent.mkdir()
    dest.write_bytes(b"PK\x03\x04 cut short by an interrupted run")
    with caplog.at_level(logging.WARNING):
        record = grids.scan_to_cache("vol/TMSY20261202_200000_V08", "TMSY", [SQUARE], str(dest))
    assert "Stored scan TMSY20261202_200000_V08.npz is unreadable" in caplog.text
    assert record["precip"] == 0.02
    assert record["error"] == ""
    assert len(calls) == 1
    assert [grid.tilt for grid in grids.load_scan(dest)] == [0.3]
