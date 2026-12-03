"""Tests for the monitor's poll loop: retries, radar selection, scoring and the rain hold."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring,protected-access

import csv
import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import requests

from droneradar import cli, config, flights, grids, model, monitor, radar, tracking

SITE_LAT, SITE_LON = 29.95, -90.05
SQUARE = np.array([[-90.10, 29.90], [-90.00, 29.90], [-90.00, 30.00], [-90.10, 30.00]])
NOW = datetime(2026, 12, 2, 20, 0, tzinfo=UTC)
ECHO_DBZ = 30.0


def _log_frame(rows=3):
    return pd.DataFrame(
        {
            "flight_id": [str(i) for i in range(rows)],
            "latitude": [SITE_LAT] * rows,
            "longitude": [SITE_LON] * rows,
            "total_flight_time": [1200.0] * rows,
            "takeoff_utc": pd.to_datetime(
                [f"2026-01-{day:02d}" for day in range(1, rows + 1)], utc=True
            ),
        }
    )


def _record(ratio=1.0, interval=(0.5, 2.0)):
    # Scores a gate on reflectivity alone: 30 dBZ gives 0.99, an empty gate is never usable.
    return {
        "model": {
            "mean": [0.0] * len(grids.FEATURE_NAMES),
            "scale": [1.0] * len(grids.FEATURE_NAMES),
            "weights": [0.2, 0.0, 0.0, 0.0, 0.0, 0.0],
            "bias": -1.0,
        },
        "threshold": 0.9,
        "likelihood_ratio": ratio,
        "likelihood_ratio_ci95": list(interval),
    }


class Bucket:
    """Stands in for listing, downloading and scanning radar volumes."""

    def __init__(self, monkeypatch):
        """Replace the monitor's bucket and scan calls with this object's."""
        self.volumes = {}
        self.failures = {}
        self.downloads = []
        self.unlisted = set()
        self.listed = set()
        monkeypatch.setattr(radar, "list_day_live", self.list_day)
        monkeypatch.setattr(radar, "download", self.download)
        monkeypatch.setattr(monitor, "scan_volume", self.scan)
        monkeypatch.setattr(monitor, "volume_precip", self.precip)

    def add(self, site, moment, sweeps=(), precip=0.0):
        """Publish a volume holding the given sweeps; returns its file name."""
        name = f"{site}{moment:%Y%m%d_%H%M%S}_V06"
        self.volumes[name] = (site, moment, list(sweeps), precip)
        return name

    def list_day(self, _client, site, day):
        """List one radar's volumes for a day, as ``radar.list_day_live`` does."""
        self.listed.add(site)
        if site in self.unlisted:
            raise ConnectionError("listing failed")
        return [
            {"key": f"{moment:%Y/%m/%d}/{site}/{name}", "size": 1}
            for name, (owner, moment, _, _) in self.volumes.items()
            if owner == site and moment.date() == day.date()
        ]

    def download(self, _client, key, _size, _dest):
        """Record a download, or fail if the volume has failures left."""
        name = key.rsplit("/", 1)[-1]
        if self.failures.get(name, 0) > 0:
            self.failures[name] -= 1
            raise ConnectionError("network down")
        self.downloads.append(name)
        return True

    def scan(self, path, _site_id, _boundary):
        """Return a volume's sweeps and precipitation, as ``grids.scan_volume`` does."""
        _, _, sweeps, precip = self.volumes[Path(path).name]
        return sweeps, precip, ""

    def precip(self, path, _site_id):
        """Return a volume's precipitation, as ``grids.volume_precip`` does."""
        return self.volumes[Path(path).name][3], ""


@pytest.fixture(name="dirs")
def _dirs(tmp_path, monkeypatch):
    data, results = tmp_path / "data", tmp_path / "results"
    (data / "monitor").mkdir(parents=True)
    results.mkdir()
    ring = SQUARE.tolist()  # left open so the sector matches one built from SQUARE itself
    boundary = {"features": [{"geometry": {"type": "Polygon", "coordinates": [ring]}}]}
    (data / "monitor" / "police_districts.geojson").write_text(json.dumps(boundary))
    _log_frame().to_csv(data / "monitor" / "flight_log.csv", index=False)
    content = {
        "bounds": {"known_launch_sites": 1},
        "radars": {"KHDC": _record(), "TMSY": _record()},
    }
    (results / model.MODEL_FILE).write_text(json.dumps(content))
    monkeypatch.setattr(radar, "s3_client", lambda: None)
    return data, results


@pytest.fixture(name="bucket")
def _bucket(monkeypatch):
    return Bucket(monkeypatch)


def _shape(site_id="TMSY"):
    mask = tracking.CityMask([SQUARE])
    return grids.build_sector(config.RADARS[site_id], mask, 0.3).lat.shape


def _eligible_cell(watcher, site_id="TMSY"):
    _, eligible = watcher.states[site_id].cache.get(0.3, _shape(site_id))
    return tuple(np.argwhere(eligible)[0])


def _sweep(moment, cell=None, site_id="TMSY"):
    shape = _shape(site_id)
    refl = np.full(shape, np.nan, dtype=np.float32)
    velocity = np.full(shape, np.nan, dtype=np.float32)
    if cell is not None:
        refl[cell], velocity[cell] = ECHO_DBZ, 5.0
    return grids.SweepGrid(moment.timestamp(), 0.3, refl, velocity, np.zeros(shape, np.float32))


def _fill(bucket, cell, *, site="TMSY", minutes=115, echo_from=10, end=NOW):
    """Add a volume every 5 minutes, with an echo at one gate on the last few."""
    for back in range(minutes, -1, -5):
        moment = end - timedelta(minutes=back)
        bucket.add(site, moment, [_sweep(moment, cell if back <= echo_from else None, site)])


def _alert_rows(data):
    with (data / "monitor" / config.ALERT_LOG_FILE).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_fresh_start_alerts_on_a_new_persistent_echo(dirs, bucket, capsys):
    watcher = monitor.Monitor(*dirs)
    _fill(bucket, _eligible_cell(watcher))
    assert watcher.poll(NOW) == 24
    printed = capsys.readouterr().out
    assert printed.count("=== SUSPECTED DRONE FLIGHT 2026-12-02T20:00:00Z ===") == 1
    assert watcher.counts.alerts == 1
    assert watcher.states["TMSY"].armed
    assert not watcher.states["KHDC"].armed
    rows = _alert_rows(dirs[0])
    assert len(rows) == 1
    assert rows[0]["status"] == "alert"
    assert rows[0]["radar"] == "TMSY"
    assert rows[0]["peak_dbz"] == "30.0"
    line = watcher.status(24, 120.0)
    assert "building history, cannot alert yet: KHDC" in line
    assert "suspended" not in line
    assert watcher.poll(NOW + timedelta(minutes=2)) == 0


def test_poll_forgets_volume_keys_and_alerts_it_no_longer_needs(dirs, bucket):
    watcher = monitor.Monitor(*dirs)
    _fill(bucket, _eligible_cell(watcher))
    watcher.poll(NOW)
    assert len(watcher.seen) == 24
    assert len(watcher.recent) == 1
    later = NOW + timedelta(minutes=config.MONITOR_PRIME_MIN - 30)
    assert watcher.poll(later) == 0
    # Only volumes inside the priming period can be listed as fresh again.
    assert len(watcher.seen) == 7
    assert len(watcher.recent) == 1
    watcher.poll(NOW + timedelta(minutes=config.MONITOR_RETAIN_MIN + 1))
    assert not watcher.seen
    assert not watcher.recent


def test_sweep_with_no_gate_in_the_envelope_stays_out_of_the_tracker(dirs):
    watcher = monitor.Monitor(*dirs)
    state = watcher.states["TMSY"]
    cell = _eligible_cell(watcher)
    for minute in range(0, 60, 5):
        state.clusters(_sweep(NOW + timedelta(minutes=minute), cell))
    assert state.armed
    held = len(state.tracker._sweeps)
    sector, eligible = state.cache.get(0.3, _shape())
    state.cache._cache[0.3] = (sector, np.zeros_like(eligible))
    assert state.clusters(_sweep(NOW + timedelta(minutes=60), cell)) == []
    assert len(state.tracker._sweeps) == held


def test_alert_log_that_cannot_be_written_does_not_stop_scoring(dirs, bucket, capsys, caplog):
    data, _ = dirs
    (data / "monitor" / config.ALERT_LOG_FILE).mkdir()  # opening it as a file fails
    watcher = monitor.Monitor(*dirs)
    _fill(bucket, _eligible_cell(watcher))
    with caplog.at_level(logging.ERROR):
        assert watcher.poll(NOW) == 24
    assert "SUSPECTED DRONE FLIGHT" in capsys.readouterr().out
    assert watcher.counts.alerts == 1
    assert "Could not write to the alert log" in caplog.text


def test_volume_that_fails_to_score_does_not_stop_the_poll(dirs, bucket, monkeypatch, caplog):
    watcher = monitor.Monitor(*dirs)
    names = [bucket.add("TMSY", NOW - timedelta(minutes=back), []) for back in (15, 10, 5)]
    scored = []
    original = watcher._score  # pylint: disable=protected-access

    def score(site_id, dest, now):
        if dest.name == names[1]:
            raise ValueError("bad volume")
        scored.append(dest.name)
        original(site_id, dest, now)

    monkeypatch.setattr(watcher, "_score", score)
    with caplog.at_level(logging.ERROR):
        assert watcher.poll(NOW) == 3
    assert scored == [names[0], names[2]]
    assert f"Could not score {names[1]}" in caplog.text
    assert watcher.counts.unscored == 1
    assert watcher.poll(NOW + timedelta(minutes=2)) == 0


def test_watch_once_raises_a_volume_that_could_not_be_scored(dirs, bucket, monkeypatch):
    watcher = monitor.Monitor(*dirs)
    bucket.add("TMSY", NOW - timedelta(minutes=5), [])

    def score(*_args):
        raise ValueError("bad volume")

    poll = watcher.poll
    monkeypatch.setattr(watcher, "_score", score)
    monkeypatch.setattr(watcher, "poll", lambda _now: poll(NOW))
    with pytest.raises(RuntimeError, match="could not score 1 volume"):
        watcher.watch(0.0, once=True)


def test_filters_suppress_instead_of_printing(dirs, bucket, capsys):
    watcher = monitor.Monitor(*dirs)
    watcher.min_confidence = 0.5
    _fill(bucket, _eligible_cell(watcher))
    watcher.poll(NOW)
    assert capsys.readouterr().out == ""
    assert (watcher.counts.alerts, watcher.counts.suppressed) == (0, 1)


def test_download_failure_is_retried_in_order(dirs, bucket, caplog):
    watcher = monitor.Monitor(*dirs)
    names = []
    for back in (20, 15, 10, 5):
        moment = NOW - timedelta(minutes=back)
        names.append(bucket.add("TMSY", moment, [_sweep(moment)]))
        bucket.add("KHDC", moment, [])
    bucket.failures[names[1]] = 1
    with caplog.at_level(logging.WARNING):
        assert watcher.poll(NOW) == 5  # one TMSY volume and all four from KHDC
    assert "attempt 1 of" in caplog.text
    assert [name for name in bucket.downloads if name.startswith("TMSY")] == names[:1]
    assert not any(names[1] in key for key in watcher.seen)
    assert watcher.poll(NOW + timedelta(minutes=2)) == 3
    assert [name for name in bucket.downloads if name.startswith("TMSY")] == names
    assert not watcher.failures


def test_volume_that_never_downloads_is_skipped_after_the_last_attempt(dirs, bucket, caplog):
    watcher = monitor.Monitor(*dirs)
    first = bucket.add("TMSY", NOW - timedelta(minutes=10), [])
    second = bucket.add("TMSY", NOW - timedelta(minutes=5), [])
    bucket.failures[first] = 99
    with caplog.at_level(logging.WARNING):
        for attempt in range(1, config.MONITOR_MAX_ATTEMPTS):
            assert watcher.poll(NOW + timedelta(minutes=attempt)) == 0
            assert not bucket.downloads
        # The last failed attempt gives up on the volume, and the one behind it goes through.
        assert watcher.poll(NOW + timedelta(minutes=config.MONITOR_MAX_ATTEMPTS)) == 1
    assert f"Skipping {first}" in caplog.text
    assert "it was not checked for rain" in caplog.text
    assert bucket.downloads == [second]
    assert not watcher.failures
    assert watcher.counts.skipped == 1
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        watcher.watch(0.0, once=True)
    assert "1 volumes could not be downloaded" in caplog.text


def test_listing_failure_leaves_the_other_radar_running(dirs, bucket, caplog):
    watcher = monitor.Monitor(*dirs)
    bucket.add("KHDC", NOW - timedelta(minutes=5), [])
    bucket.add("TMSY", NOW - timedelta(minutes=5), [])
    bucket.unlisted.add("KHDC")
    with caplog.at_level(logging.WARNING):
        assert watcher.poll(NOW) == 1
    assert "Could not list KHDC volumes" in caplog.text
    bucket.unlisted.clear()
    assert watcher.poll(NOW + timedelta(minutes=2)) == 1


def test_watch_survives_a_failed_poll(dirs, monkeypatch, caplog):
    watcher = monitor.Monitor(*dirs)
    outcomes = iter([ConnectionError("network down"), 0, KeyboardInterrupt()])

    def poll(_now):
        outcome = next(outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(watcher, "poll", poll)
    with caplog.at_level(logging.INFO):
        watcher.watch(0.0, once=False)
    assert "Poll failed" in caplog.text
    assert "Waiting: 0 new volumes" in caplog.text
    assert "Stopped" in caplog.text


def test_watch_once_raises_a_failed_poll(dirs, monkeypatch):
    watcher = monitor.Monitor(*dirs)

    def poll(_now):
        raise ConnectionError("network down")

    monkeypatch.setattr(watcher, "poll", poll)
    with pytest.raises(ConnectionError):
        watcher.watch(0.0, once=True)


def test_monitor_follows_the_selected_radars(dirs, bucket, monkeypatch):
    monkeypatch.setattr(config, "RADARS", {"KHDC": config.KHDC})
    watcher = monitor.Monitor(*dirs)  # the model file holds KHDC and TMSY
    assert list(watcher.states) == ["KHDC"]
    assert watcher.rain_only == ["TMSY"]
    bucket.add("KHDC", NOW - timedelta(minutes=5), [])
    bucket.add("TMSY", NOW - timedelta(minutes=5), [])
    assert watcher.poll(NOW) == 2
    assert bucket.listed == {"KHDC", "TMSY"}
    assert "TMSY" not in watcher.status(2, 120.0).split("newest: ", 1)[1].split(";", 1)[0]


def test_rain_on_an_unselected_radar_still_holds_the_selected_one(dirs, bucket, monkeypatch):
    monkeypatch.setattr(config, "RADARS", {"KHDC": config.KHDC})
    dry = monitor.Monitor(*dirs)
    _fill(bucket, _eligible_cell(dry, "KHDC"), site="KHDC")
    dry.poll(NOW)
    assert dry.counts.alerts == 1
    bucket.add("TMSY", NOW - timedelta(minutes=20), [], precip=0.5)
    wet = monitor.Monitor(*dirs)
    wet.poll(NOW)
    assert wet.counts.alerts == 0
    assert wet.rain.covers(NOW.timestamp())


def test_unreadable_volume_counts_as_unscored(dirs, bucket, monkeypatch, caplog):
    watcher = monitor.Monitor(*dirs)
    bucket.add("TMSY", NOW - timedelta(minutes=5), [])
    monkeypatch.setattr(monitor, "scan_volume", lambda *_args: ([], float("nan"), "OSError: bad"))
    poll = watcher.poll
    monkeypatch.setattr(watcher, "poll", lambda _now: poll(NOW))
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="1 volume"):
        watcher.watch(0.0, once=True)
    assert watcher.counts.unscored == 1
    assert "Could not read" in caplog.text


def test_unreadable_rain_only_volume_counts_as_unscored(dirs, bucket, monkeypatch):
    monkeypatch.setattr(config, "RADARS", {"KHDC": config.KHDC})
    watcher = monitor.Monitor(*dirs)
    bucket.add("TMSY", NOW - timedelta(minutes=5), [])
    monkeypatch.setattr(monitor, "volume_precip", lambda *_args: (float("nan"), "OSError: bad"))
    assert watcher.poll(NOW) == 1
    assert watcher.counts.unscored == 1


def test_gap_in_the_sweeps_starts_the_tracker_over_as_the_replay_does(dirs):
    watcher = monitor.Monitor(*dirs)
    state = watcher.states["TMSY"]
    for minute in range(0, 60, 5):
        state.clusters(_sweep(NOW + timedelta(minutes=minute)))
    assert state.armed
    gap = config.TRACKER_RESET_GAP_S / 60.0 + 5.0
    state.clusters(_sweep(NOW + timedelta(minutes=55 + gap)))
    assert not state.armed
    assert len(state.tracker._sweeps) == 1


def test_monitor_needs_a_model_for_a_selected_radar(dirs, monkeypatch):
    content = {"radars": {"TMSY": _record()}}
    (dirs[1] / model.MODEL_FILE).write_text(json.dumps(content))
    monkeypatch.setattr(config, "RADARS", {"KHDC": config.KHDC})
    with pytest.raises(RuntimeError, match="has a model for TMSY but not for KHDC"):
        monitor.Monitor(*dirs)


def test_cli_radars_option_selects_and_validates(monkeypatch, capsys):
    monkeypatch.setattr(config, "RADARS", dict(config.RADARS))
    seen = []
    monkeypatch.setattr(monitor, "run", lambda *args, **kwargs: seen.append(list(config.RADARS)))
    assert cli.main(["--radars", "khdc", "monitor", "--once"]) == 0
    assert seen == [["KHDC"]]
    with pytest.raises(SystemExit):
        cli.main(["--radars", "KXXX", "monitor", "--once"])
    assert "unknown radar id KXXX" in capsys.readouterr().err


def test_monitor_warns_when_launch_sites_differ_from_the_model(dirs, caplog):
    content = {"bounds": {"known_launch_sites": 28}, "radars": {"TMSY": _record()}}
    (dirs[1] / model.MODEL_FILE).write_text(json.dumps(content))
    with caplog.at_level(logging.WARNING):
        monitor.Monitor(*dirs)
    assert "1 known launch sites but the alert threshold was calibrated with 28" in caplog.text


def test_rain_withdraws_the_alerts_just_before_it(dirs, bucket, capsys):
    watcher = monitor.Monitor(*dirs)
    cell = _eligible_cell(watcher)
    _fill(bucket, cell)
    watcher.poll(NOW)
    capsys.readouterr()
    wet = NOW + timedelta(minutes=5)
    bucket.add("KHDC", wet, [], precip=0.5)
    after = NOW + timedelta(minutes=10)
    bucket.add("TMSY", after, [_sweep(after, cell)])
    assert watcher.poll(after) == 2
    printed = capsys.readouterr().out
    assert "=== WITHDRAWN: SUSPECTED DRONE FLIGHT 2026-12-02T20:00:00Z ===" in printed
    assert "volume starting 2026-12-02T20:05:00Z" in printed
    assert "SUSPECTED DRONE FLIGHT 2026-12-02T20:10" not in printed
    assert (watcher.counts.alerts, watcher.counts.withdrawn) == (1, 1)
    rows = _alert_rows(dirs[0])
    assert [row["status"] for row in rows] == ["alert", "withdrawn: precipitation within 30 min"]
    assert rows[0]["time_utc"] == rows[1]["time_utc"]
    hold_start = (wet - timedelta(minutes=config.PRECIP_HOLD_MIN)).timestamp()
    tracker = watcher.states["TMSY"].tracker
    assert tracker._sweeps
    assert max(sweep.time for sweep in tracker._sweeps) < hold_start
    assert "detection suspended for precipitation" in watcher.status(2, 120.0)
    assert watcher.rain.covers((wet + timedelta(minutes=29)).timestamp())
    assert not watcher.rain.covers((wet + timedelta(minutes=31)).timestamp())


def test_rain_on_one_radar_holds_the_other_within_a_poll(dirs, bucket, capsys):
    watcher = monitor.Monitor(*dirs)
    # TMSY first, so a radar-by-radar loop would score all of it before seeing KHDC's rain.
    watcher.states = {site_id: watcher.states[site_id] for site_id in ("TMSY", "KHDC")}
    _fill(bucket, _eligible_cell(watcher))
    bucket.add("KHDC", NOW - timedelta(minutes=20), [], precip=0.5)
    assert watcher.poll(NOW) == 25
    assert capsys.readouterr().out == ""
    assert watcher.counts.alerts == 0


def test_alert_long_after_a_late_wet_volume_can_still_be_withdrawn(dirs, capsys):
    watcher = monitor.Monitor(*dirs)
    wet = NOW - timedelta(minutes=100)
    alert = NOW - timedelta(minutes=5)
    record = {
        "status": "alert",
        "time_utc": f"{alert:%Y-%m-%dT%H:%M:%SZ}",
        "radar": "KHDC",
        "latitude": SITE_LAT,
        "longitude": SITE_LON,
    }
    watcher.recent = [(alert.timestamp(), record)]
    watcher._rain(f"TMSY{wet:%Y%m%d_%H%M%S}_V06", 0.5)  # listed late, long before the alert
    assert watcher.counts.withdrawn == 0
    watcher._rain(f"TMSY{NOW:%Y%m%d_%H%M%S}_V06", 0.5)
    assert watcher.counts.withdrawn == 1
    assert "=== WITHDRAWN: SUSPECTED DRONE FLIGHT" in capsys.readouterr().out


def test_rain_hold_matches_the_training_rule():
    hold = monitor.RainHold()
    assert hold.until == float("-inf")
    assert not hold.covers(0.0)
    hold.add(10_000.0)
    hold.add(4_000.0)
    hold.add(10_000.0)
    assert hold.starts == [4_000.0, 10_000.0]
    span = config.PRECIP_HOLD_MIN * 60.0
    moments = np.array([10_000.0 - span - 1, 10_000.0 - span, 10_000.0 + span, 10_000.0 + span + 1])
    expected = model.is_wet(moments, np.array(hold.starts))
    assert [hold.covers(moment) for moment in moments] == expected.tolist()
    assert expected.tolist() == [False, True, True, False]
    assert hold.until == 10_000.0 + span
    hold.add(10_000.0 + config.MONITOR_RETAIN_MIN * 60.0 + 4_001.0)
    assert 4_000.0 not in hold.starts


def test_alert_log_with_other_columns_is_set_aside(dirs):
    watcher = monitor.Monitor(*dirs)
    path = dirs[0] / "monitor" / config.ALERT_LOG_FILE
    path.write_text("time_utc,radar\n2026-12-01T00:00:00Z,KHDC\n", encoding="utf-8")
    watcher._log_alert({"status": "alert", "radar": "TMSY"})
    watcher._log_alert({"status": "alert", "radar": "KHDC"})
    assert [row["radar"] for row in _alert_rows(dirs[0])] == ["TMSY", "KHDC"]
    kept = [p for p in path.parent.glob("alerts.*.csv") if p != path]
    assert len(kept) == 1
    assert "2026-12-01T00:00:00Z,KHDC" in kept[0].read_text(encoding="utf-8")


def test_monitor_rereads_the_flight_log_and_moves_its_eligible_gates(dirs, monkeypatch, caplog):
    watcher = monitor.Monitor(*dirs)
    before = watcher.states["TMSY"].cache
    watcher._refresh_flight_log(watcher.log_checked + timedelta(minutes=30))
    assert watcher.states["TMSY"].cache is before
    frame = pd.concat([_log_frame(), _log_frame().assign(latitude=SITE_LAT + 0.02)])
    monkeypatch.setattr(monitor, "load_flight_log", lambda *args: flights.FlightLog(frame))
    with caplog.at_level(logging.WARNING):
        watcher._refresh_flight_log(watcher.log_checked + timedelta(hours=2))
    assert len(watcher.flight_log.sites) == 2
    assert watcher.states["TMSY"].cache is not before
    assert "2 known launch sites" in caplog.text


@pytest.mark.parametrize("spacing_min", [5.0, 6.0, 7.0, 10.0])
def test_priming_arms_the_tracker_for_the_whole_alert_window(spacing_min):
    # One low sweep per volume is the slowest way to build a baseline and a quiet window.
    stream, tracker = grids.FeatureStream(), tracking.Tracker()
    empty = np.full((3, 4), np.nan, dtype=np.float32)
    nothing = np.empty(0)
    armed_at = []
    minute = -config.MONITOR_PRIME_MIN + spacing_min
    while minute <= 0.0:
        moment = minute * 60.0
        if stream.push(grids.SweepGrid(moment, 0.3, empty, empty, empty)) is not None:
            tracker.add(tracking.SweepHits(moment, 0.3, nothing, nothing, nothing, nothing))
            if tracker.armed(moment):
                armed_at.append(minute)
        minute += spacing_min
    assert armed_at
    assert armed_at[0] <= -config.ALERT_MAX_AGE_MIN


def _stale(path, hours):
    old = time.time() - hours * 3600.0
    os.utime(path, (old, old))


def test_flight_log_is_fetched_into_the_monitors_own_copy(tmp_path, monkeypatch):
    seed = tmp_path / "flights" / "socrata.csv"
    seed.parent.mkdir()
    _log_frame(3).to_csv(seed, index=False)
    monkeypatch.setattr(flights, "fetch_socrata", lambda session: _log_frame(5))
    log_model = flights.load_flight_log(tmp_path, requests.Session(), 3600.0)
    assert log_model.sites[0].launches == 5
    assert len(pd.read_csv(tmp_path / "monitor" / "flight_log.csv")) == 5
    assert len(pd.read_csv(seed)) == 3  # the experiment's input is left alone


def test_flight_log_copy_is_reused_while_fresh_and_refreshed_when_stale(tmp_path, monkeypatch):
    cache = tmp_path / "monitor" / "flight_log.csv"
    cache.parent.mkdir()
    _log_frame(3).to_csv(cache, index=False)
    calls = []

    def fetch(_session):
        calls.append(1)
        return _log_frame(4)

    monkeypatch.setattr(flights, "fetch_socrata", fetch)
    assert flights.load_flight_log(tmp_path, requests.Session(), 3600.0).sites[0].launches == 3
    assert flights.load_flight_log(tmp_path, requests.Session()).sites[0].launches == 3
    assert not calls
    _stale(cache, 2)
    assert flights.load_flight_log(tmp_path, requests.Session(), 3600.0).sites[0].launches == 4
    assert calls == [1]


def test_flight_log_falls_back_to_the_copy_on_disk_when_the_fetch_fails(
    tmp_path, monkeypatch, caplog
):
    def fetch(_session):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(flights, "fetch_socrata", fetch)
    with pytest.raises(requests.ConnectionError):
        flights.load_flight_log(tmp_path, requests.Session(), 3600.0)
    seed = tmp_path / "flights" / "socrata.csv"
    seed.parent.mkdir()
    _log_frame(3).to_csv(seed, index=False)
    with caplog.at_level(logging.WARNING):
        assert flights.load_flight_log(tmp_path, requests.Session(), 3600.0).sites[0].launches == 3
    assert "Could not refresh the flight log" in caplog.text
    cache = tmp_path / "monitor" / "flight_log.csv"
    cache.parent.mkdir()
    _log_frame(4).to_csv(cache, index=False)
    _stale(cache, 2)
    assert flights.load_flight_log(tmp_path, requests.Session(), 3600.0).sites[0].launches == 4
    monkeypatch.setattr(flights, "fetch_socrata", lambda session: _log_frame(0))
    assert flights.load_flight_log(tmp_path, requests.Session(), 3600.0).sites[0].launches == 4


def test_flight_log_falls_back_when_the_fetched_table_lacks_its_columns(
    tmp_path, monkeypatch, caplog
):
    cache = tmp_path / "monitor" / "flight_log.csv"
    cache.parent.mkdir()
    _log_frame(4).to_csv(cache, index=False)
    _stale(cache, 2)

    def fetch(_session):
        raise KeyError("takeoff_datetime")

    monkeypatch.setattr(flights, "fetch_socrata", fetch)
    with caplog.at_level(logging.WARNING):
        assert flights.load_flight_log(tmp_path, requests.Session(), 3600.0).sites[0].launches == 4
    assert "Could not refresh the flight log (KeyError" in caplog.text


def test_flights_run_keeps_the_paths_fetched_before_a_failure(tmp_path, monkeypatch):
    sample = pd.DataFrame({"flight_id": ["a", "b", "c"], "ObjectId": [1, 2, 3]})
    monkeypatch.setattr(flights, "fetch_socrata", lambda session: _log_frame())
    monkeypatch.setattr(flights, "fetch_arcgis_index", lambda session: sample)
    monkeypatch.setattr(flights, "sample_flights", lambda socrata, arcgis, everything: sample)
    monkeypatch.setattr(flights, "_PAUSE_S", 0.0)

    def fetch_path(_session, object_id):
        if object_id == 3:
            raise requests.ConnectionError("no route")
        return [[[-90.0, 29.9], [-90.1, 30.0]]]

    monkeypatch.setattr(flights, "fetch_path", fetch_path)
    with pytest.raises(requests.ConnectionError):
        flights.run(tmp_path)
    cache = tmp_path / "flights" / "paths.json"
    assert sorted(json.loads(cache.read_text(encoding="utf-8"))) == ["a", "b"]
    assert not list(cache.parent.glob("*.part"))
