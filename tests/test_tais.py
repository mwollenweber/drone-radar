"""Tests for reading the FAA terminal track feed and writing its records."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import argparse
import gzip
import json
import shutil
import subprocess
import threading

import pytest

from droneradar import config, tais

NAMESPACE = "urn:us:gov:dot:faa:atm:terminal:entities:v4-0:tais:terminalautomationinformation"
AIRLINER = (
    "<record><track><trackNum>101</trackNum><mrtTime>2026-12-04T03:00:05.250Z</mrtTime>"
    "<acAddress>A1B2C3</acAddress><lat>29.95</lat><lon>-90.07</lon><vx>120</vx><vy>-50</vy>"
    "<adsb>1</adsb><reportedBeaconCode>1234</reportedBeaconCode>"
    "<reportedAltitude>3000</reportedAltitude></track>"
    "<flightPlan><acid>TEST123</acid><acType>B738</acType></flightPlan>"
    "<enhancedData><departureAirport>KMSY</departureAirport></enhancedData></record>"
)
QUIET_TRACK = (
    "<record><track><trackNum>202</trackNum><mrtTime>2026-12-04T03:00:05Z</mrtTime>"
    "<acAddress>000000</acAddress><lat>29.96</lat><lon>-90.05</lon><vx>10</vx><vy>5</vy>"
    "<adsb>0</adsb><reportedBeaconCode>0000</reportedBeaconCode></track></record>"
)
QUIET_PLOT = (
    "<record><track><mrtTime>2026-12-04T03:00:05Z</mrtTime>"
    "<lat>29.97</lat><lon>-90.04</lon></track></record>"
)
OUT_OF_BOX = (
    "<record><track><trackNum>303</trackNum><lat>29.99</lat><lon>-90.26</lon>"
    "<reportedBeaconCode>1200</reportedBeaconCode></track></record>"
)
NO_POSITION = "<record><track><trackNum>404</trackNum></track></record>"
RECORDS = AIRLINER + QUIET_TRACK + QUIET_PLOT + OUT_OF_BOX + NO_POSITION
RECEIVED = 1_796_353_210.0  # 2026-12-04T03:00:10Z


def message(records=RECORDS, facility="MSY"):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<ns2:TATrackAndFlightPlan xmlns:ns2="{NAMESPACE}"><src>{facility}</src>'
        f"{records}</ns2:TATrackAndFlightPlan>"
    ).encode()


def test_the_test_clock_is_the_time_it_claims_to_be():
    assert tais.iso(RECEIVED) == "2026-12-04T03:00:10Z"


def test_root_name_ignores_the_declaration_and_the_namespace_prefix():
    assert tais.root_name(message()) == "TATrackAndFlightPlan"
    assert tais.root_name(b"<TAStatus><src>MSY</src></TAStatus>") == "TAStatus"
    assert tais.root_name(b"not xml at all") == "unknown"


def test_source_name_reads_the_facility_without_parsing():
    assert tais.source_name(message()) == "MSY"
    assert tais.source_name(message(facility="I90")) == "I90"
    assert tais.source_name(b"<a><b/></a>") == "unknown"


def test_parse_message_returns_every_record_with_its_flight_plan_if_any():
    parsed = tais.parse_message(message())
    assert parsed.facility == "MSY"
    assert len(parsed.records) == 5
    track, plan = parsed.records[0]
    assert track["trackNum"] == "101"
    assert track["lat"] == "29.95"
    assert plan == {"acid": "TEST123", "acType": "B738"}
    assert [plan for _, plan in parsed.records[1:]] == [None] * 4
    assert "trackNum" not in parsed.records[2][0]


def test_parse_message_refuses_a_document_type_and_malformed_xml():
    hostile = b'<!DOCTYPE x [<!ENTITY a "b">]><TATrackAndFlightPlan><src>&a;</src>'
    assert tais.parse_message(hostile + b"</TATrackAndFlightPlan>") is None
    assert tais.parse_message(b"<TATrackAndFlightPlan><src>MSY</src>") is None


@pytest.mark.parametrize(
    ("track", "plan", "expected"),
    [
        ({}, None, False),
        ({"reportedBeaconCode": "0000", "acAddress": "000000", "adsb": "0"}, None, False),
        ({"reportedBeaconCode": " "}, {}, False),
        ({"reportedBeaconCode": "1200"}, None, True),
        ({"acAddress": "A1B2C3"}, None, True),
        ({"adsb": "1"}, None, True),
        ({}, {"acid": "N123"}, True),
    ],
)
def test_cooperative_needs_a_code_an_address_adsb_or_a_flight_plan(track, plan, expected):
    assert tais.cooperative(track, plan) is expected


def test_epoch_reads_utc_times_with_or_without_a_zone():
    assert tais.epoch("2026-12-04T03:00:05.250Z") == pytest.approx(RECEIVED - 4.75)
    assert tais.epoch("2026-12-04T03:00:05") == pytest.approx(RECEIVED - 5.0)
    assert tais.epoch("2026-12-03T21:00:05-06:00") == pytest.approx(RECEIVED - 5.0)
    assert tais.epoch("yesterday") is None
    assert tais.epoch(None) is None


def test_to_row_marks_tracked_and_cooperative_and_falls_back_to_the_arrival_time():
    parsed = tais.parse_message(message())
    rows = [tais.to_row("MSY", track, plan, RECEIVED) for track, plan in parsed.records]
    assert [row and tais.label(row) for row in rows] == [
        "tracked_transponder",
        "tracked_no_transponder",
        "untracked_no_transponder",
        "tracked_transponder",
        None,
    ]
    assert rows[0]["t"] == pytest.approx(RECEIVED - 4.75)
    assert rows[0]["plan"]["acid"] == "TEST123"
    assert "plan" not in rows[1]
    assert rows[3]["t"] == RECEIVED


def test_in_box_takes_south_west_north_east():
    assert tais.in_box(29.95, -90.07, config.SWIM_BBOX)
    assert not tais.in_box(29.99, -90.26, config.SWIM_BBOX)


def test_sink_keeps_the_facilitys_records_over_the_city_and_counts_the_rest(tmp_path):
    sink = tais.Sink(tmp_path)
    sink.handle(RECEIVED, message(), "STDDS/TAIS/MSY")
    sink.handle(RECEIVED, message(facility="I90"), "STDDS/TAIS/I90")
    sink.handle(RECEIVED, b"<TAStatus><src>MSY</src></TAStatus>", "STDDS/TAIS/MSY")
    sink.handle(RECEIVED, b"<TATrackAndFlightPlan><src>MSY</src>", "")
    sink.close()
    rows = list(tais.read_rows(tmp_path))
    assert [tais.label(row) for row in rows] == [
        "tracked_transponder",
        "tracked_no_transponder",
        "untracked_no_transponder",
    ]
    assert rows[1]["track"]["trackNum"] == "202"
    assert rows[1]["src"] == "MSY"
    counts = sink.status()["counts"]
    assert counts["messages"] == 4
    assert counts["seen_tracked_transponder"] == 2
    assert counts["kept_tracked_transponder"] == 1
    assert counts["kept_tracked_no_transponder"] == 1
    assert counts["kept_untracked_no_transponder"] == 1
    assert "no_position_transponder" not in counts
    assert counts["no_position_no_transponder"] == 1
    assert counts["unparsed"] == 1
    status = sink.status()
    assert status["messages_by_kind"] == {"TATrackAndFlightPlan": 3, "TAStatus": 1}
    assert status["track_messages_by_facility"] == {"MSY": 2, "I90": 1}
    assert status["messages_by_topic"]["STDDS/TAIS/MSY"] == 2
    assert status["latest_position_utc"] == "2026-12-04T03:00:10Z"


def test_sink_saves_one_raw_sample_per_message_and_kind_up_to_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SWIM_SAMPLE_COUNT", 2)
    sink = tais.Sink(tmp_path)
    for _ in range(4):
        sink.handle(RECEIVED, message(), "")
        sink.handle(RECEIVED, b"<TAStatus><src>MSY</src></TAStatus>", "")
    sink.close()
    names = sorted(path.name for path in (tmp_path / "samples").iterdir())
    assert names == [
        "TAStatus-01.xml",
        "TAStatus-02.xml",
        "facility-01.xml",
        "facility-02.xml",
        "no_position-01.xml",
        "no_position-02.xml",
        "tracked_no_transponder-01.xml",
        "tracked_no_transponder-02.xml",
        "untracked_no_transponder-01.xml",
        "untracked_no_transponder-02.xml",
    ]
    assert (tmp_path / "samples" / "facility-01.xml").read_bytes() == message()


def test_sink_names_sample_files_safely_whatever_the_feed_calls_a_message(tmp_path):
    sink = tais.Sink(tmp_path)
    sink.handle(RECEIVED, b"<a.b-c><x/></a.b-c>", "")
    sink.close()
    assert [path.name for path in (tmp_path / "samples").iterdir()] == ["a_b-c-01.xml"]


def test_sink_starts_a_new_file_each_hour(tmp_path):
    sink = tais.Sink(tmp_path)
    sink.handle(RECEIVED, message(AIRLINER), "")
    sink.handle(RECEIVED + 3600, message(QUIET_TRACK), "")
    sink.close()
    names = sorted(path.name for path in tmp_path.glob("tais-*.jsonl.gz"))
    assert [name[: len("tais-20261204T03")] for name in names] == [
        "tais-20261204T03",
        "tais-20261204T04",
    ]
    assert len(list(tais.read_rows(tmp_path))) == 2


def test_sink_keeps_the_rows_of_a_restart_after_a_run_that_was_killed(tmp_path):
    killed = tais.Sink(tmp_path)
    for _ in range(200):
        killed.handle(RECEIVED, message(AIRLINER), "")
    killed.close()
    (cut,) = tmp_path.glob("tais-*.jsonl.gz")
    cut.write_bytes(cut.read_bytes()[:-20])
    restarted = tais.Sink(tmp_path)
    restarted.handle(RECEIVED, message(QUIET_TRACK), "")
    restarted.close()
    assert len(list(tmp_path.glob("tais-*.jsonl.gz"))) == 2
    rows = list(tais.read_rows(tmp_path))
    assert any(not row["coop"] for row in rows)


def test_sink_only_counts_what_arrives_after_it_is_closed(tmp_path):
    sink = tais.Sink(tmp_path)
    sink.close()
    sink.handle(RECEIVED, message(), "")
    assert not list(tmp_path.glob("tais-*.jsonl.gz"))
    counts = sink.status()["counts"]
    assert counts["after_close"] == 1
    assert "messages" not in counts


def test_coverage_counts_the_facility_even_when_it_is_not_among_the_busiest(tmp_path):
    sink = tais.Sink(tmp_path)
    for number in range(70):
        for _ in range(2):
            sink.handle(RECEIVED, message(facility=f"F{number:02d}"), "")
    sink.handle(RECEIVED, message(), "")
    assert "MSY" not in sink.status()["track_messages_by_facility"]
    sink.write_status()
    _, line = tais._progress(sink)  # pylint: disable=protected-access
    sink.close()
    beat = json.loads((tmp_path / tais.COVERAGE_FILE).read_text().splitlines()[-1])
    assert beat["facility_messages"] == 1
    assert "Nothing from" not in line


def test_write_status_replaces_the_progress_file_and_adds_a_coverage_line(tmp_path):
    sink = tais.Sink(tmp_path)
    sink.write_status()
    sink.handle(RECEIVED, message(), "")
    sink.write_status()
    sink.close()
    status = json.loads((tmp_path / tais.STATUS_FILE).read_text())
    assert status["counts"]["messages"] == 1
    assert status["facility"] == "MSY"
    beats = [json.loads(line) for line in (tmp_path / tais.COVERAGE_FILE).read_text().splitlines()]
    assert [beat["facility_messages"] for beat in beats] == [0, 1]


def test_bump_folds_new_keys_into_other_once_there_are_too_many(monkeypatch):
    monkeypatch.setattr(tais, "_MAX_KINDS", 2)
    sink_counts = tais.Counter()
    for key in ("a", "b", "c", "a", "d"):
        tais._bump(sink_counts, key)  # pylint: disable=protected-access
    assert sink_counts == {"a": 2, "b": 1, "other": 2}


def test_read_rows_keeps_the_whole_rows_of_a_file_that_was_cut_short(tmp_path):
    path = tmp_path / "tais-20261204T03.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        for number in range(2000):
            handle.write(json.dumps({"n": number, "pad": "x" * 50}) + "\n")
    path.write_bytes(path.read_bytes()[:-200])
    rows = list(tais.read_rows(tmp_path))
    assert 0 < len(rows) < 2000
    assert [row["n"] for row in rows] == list(range(len(rows)))


def test_load_env_keeps_everything_after_the_first_equals_sign(tmp_path):
    path = tmp_path / "scds.env"
    path.write_text(
        "# connection details\n\nSCDS_HOST=tcps://example.test:55443\n"
        "SCDS_PASSWORD='a=b#c d'\n  SCDS_VPN = STDDS  \nnot a setting\n"
    )
    assert tais.load_env(path) == {
        "SCDS_HOST": "tcps://example.test:55443",
        "SCDS_PASSWORD": "a=b#c d",
        "SCDS_VPN": "STDDS",
    }


def _values(**changes):
    values = {
        "SCDS_HOST": "tcps://example.test:55443",
        "SCDS_VPN": "STDDS",
        "SCDS_USERNAME": "someone",
        "SCDS_PASSWORD": "not-a-real-password",
        "SCDS_QUEUE": "someone.STDDS.1234.OUT",
    }
    return {**values, **changes}


def test_settings_from_names_what_is_missing_or_still_a_placeholder(tmp_path):
    (tmp_path / "root.0").write_text("certificate")
    with pytest.raises(ValueError, match="SCDS_PASSWORD, SCDS_QUEUE"):
        tais.settings_from(_values(SCDS_PASSWORD="", SCDS_QUEUE="your-queue-name"), tmp_path)


def test_settings_from_needs_a_filled_certificate_directory(tmp_path):
    with pytest.raises(ValueError, match="run the trust step"):
        tais.settings_from(_values(), tmp_path)
    with pytest.raises(ValueError, match="run the trust step"):
        tais.settings_from(_values(), tmp_path / "missing")


def test_settings_never_show_the_password(tmp_path):
    (tmp_path / "root.0").write_text("certificate")
    settings = tais.settings_from(_values(SCDS_COMPRESSION="3"), tmp_path)
    assert settings.compression == 3
    assert settings.queue == "someone.STDDS.1234.OUT"
    assert "not-a-real-password" not in repr(settings)
    assert "not-a-real-password" not in str(settings)


def _pem(body):
    return f"-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----"


def test_build_trust_writes_one_file_per_certificate_under_its_lookup_name(tmp_path):
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(f"Some Root\n{_pem('AAAA')}\n\nOther\n{_pem('BBBB')}\n{_pem('CCCC')}\n")
    names = {"AAAA": "0a1b2c3d", "BBBB": "0a1b2c3d", "CCCC": "ffffffff"}
    target = tmp_path / "trust"
    count = tais.build_trust(bundle, target, hasher=lambda pem: names[pem.splitlines()[1]])
    assert count == 3
    assert sorted(path.name for path in target.iterdir()) == [
        "0a1b2c3d.0",
        "0a1b2c3d.1",
        "ffffffff.0",
    ]
    assert (target / "0a1b2c3d.1").read_text() == _pem("BBBB") + "\n"


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl program")
def test_subject_hash_is_the_name_openssl_looks_a_certificate_up_by(tmp_path):
    made = subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
        + ["-subj", "/CN=droneradar test", "-keyout", str(tmp_path / "key.pem")]
        + ["-out", str(tmp_path / "cert.pem")],
        capture_output=True,
        check=False,
    )
    if made.returncode != 0:
        pytest.skip("this openssl cannot make a test certificate")
    name = tais.subject_hash((tmp_path / "cert.pem").read_text())
    assert len(name) == 8
    assert int(name, 16) >= 0


class FakeEnd:
    """Stands in for both the messaging service and the receiver."""

    def __init__(self):
        """Start with nothing closed."""
        self.closed = []

    def terminate(self):
        """Note that the receiver was stopped."""
        self.closed.append("receiver")

    def disconnect(self):
        """Note that the service was disconnected."""
        self.closed.append("service")

    def is_terminated(self):
        """Report a receiver that is still running."""
        return False


def _arguments(tmp_path, hours=1e-5, max_gb=1.0):
    env = tmp_path / "scds.env"
    env.write_text("\n".join(f"{key}={value}" for key, value in _values().items()))
    trust = tmp_path / "trust"
    trust.mkdir()
    (trust / "root.0").write_text("certificate")
    return argparse.Namespace(
        env=env, trust=trust, out=tmp_path / "tais", hours=hours, max_gb=max_gb
    )


def test_record_writes_what_the_connection_delivers_and_then_disconnects(tmp_path, monkeypatch):
    end = FakeEnd()
    seen = {}

    def connect(settings, deliver):
        seen["queue"] = settings.queue
        deliver(RECEIVED, message(), "STDDS/TAIS/MSY")
        deliver(RECEIVED, message(facility="I90"), "STDDS/TAIS/I90")
        return end, end

    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_STATUS_S", 0.05)
    arguments = _arguments(tmp_path)
    assert tais.record(arguments) == 0
    assert seen["queue"] == "someone.STDDS.1234.OUT"
    assert end.closed == ["receiver", "service"]
    assert len(list(tais.read_rows(arguments.out))) == 3
    status = json.loads((arguments.out / tais.STATUS_FILE).read_text())
    assert status["counts"]["messages"] == 2
    assert status["track_messages_by_facility"] == {"MSY": 1, "I90": 1}


def test_record_stops_with_an_error_when_the_recording_cannot_be_written(tmp_path, monkeypatch):
    end = FakeEnd()

    def connect(_settings, deliver):
        deliver(RECEIVED, message(), "")
        return end, end

    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.Sink, "_write", full)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_STATUS_S", 0.05)
    assert tais.record(_arguments(tmp_path, hours=1.0)) == 1
    assert end.closed == ["receiver", "service"]


def test_record_still_returns_one_when_closing_the_full_disk_fails_too(tmp_path, monkeypatch):
    end = FakeEnd()

    def connect(_settings, deliver):
        deliver(RECEIVED, message(), "")
        return end, end

    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.Sink, "_write", full)
    monkeypatch.setattr(tais.Sink, "close", full)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_STATUS_S", 0.05)
    arguments = _arguments(tmp_path, hours=1.0)
    assert tais.record(arguments) == 1
    status = json.loads((arguments.out / tais.STATUS_FILE).read_text())
    assert status["counts"]["messages"] == 1


def test_record_returns_one_when_the_status_write_finds_the_disk_full(tmp_path, monkeypatch):
    end = FakeEnd()
    real = tais.Sink.write_status
    calls = []

    def write_status(self):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        real(self)

    monkeypatch.setattr(tais, "connect", lambda _settings, _deliver: (end, end))
    monkeypatch.setattr(tais.Sink, "write_status", write_status)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_STATUS_S", 0.05)
    assert tais.record(_arguments(tmp_path, hours=1.0)) == 1
    assert end.closed == ["receiver", "service"]


def test_drain_traces_only_the_first_few_failures(tmp_path, monkeypatch, caplog):
    def broken(*_):
        raise TypeError("unexpected layout")

    monkeypatch.setattr(tais.Sink, "handle", broken)
    sink = tais.Sink(tmp_path)
    inbox = tais.queue.Queue()
    for _ in range(tais._TRACED_FAILURES + 5):  # pylint: disable=protected-access
        inbox.put((RECEIVED, message(), ""))
    stop, failed = threading.Event(), threading.Event()
    stop.set()
    tais._drain(inbox, sink, stop, failed)  # pylint: disable=protected-access
    traced = [entry for entry in caplog.records if entry.exc_info]
    assert len(traced) == tais._TRACED_FAILURES  # pylint: disable=protected-access
    assert sink.status()["counts"]["failed"] == tais._TRACED_FAILURES + 5  # pylint: disable=protected-access
    _, line = tais._progress(sink)  # pylint: disable=protected-access
    assert f"failed {tais._TRACED_FAILURES + 5}" in line  # pylint: disable=protected-access


def test_drain_skips_a_message_it_cannot_handle_and_goes_on(tmp_path, monkeypatch):
    sink = tais.Sink(tmp_path)
    real = tais.Sink.handle
    calls = []

    def handle(self, received, payload, topic=""):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("unexpected")
        real(self, received, payload, topic)

    monkeypatch.setattr(tais.Sink, "handle", handle)
    inbox = tais.queue.Queue()
    for _ in range(2):
        inbox.put((RECEIVED, message(), ""))
    stop, failed = threading.Event(), threading.Event()
    stop.set()
    tais._drain(inbox, sink, stop, failed)  # pylint: disable=protected-access
    sink.close()
    assert not failed.is_set()
    assert sink.status()["counts"]["failed"] == 1
    assert sink.status()["counts"]["messages"] == 1


def test_record_stops_at_the_data_limit(tmp_path, monkeypatch):
    end = FakeEnd()

    def connect(_settings, deliver):
        deliver(RECEIVED, message(), "")
        return end, end

    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_STATUS_S", 0.05)
    assert tais.record(_arguments(tmp_path, hours=1.0, max_gb=1e-9)) == 0
    assert end.closed == ["receiver", "service"]


class AuthenticationError(Exception):
    """Named like the error Solace's client raises for a refused sign-in."""


def _failing(error, good=0):
    """Make a ``connect`` that raises ``error``, then succeeds after ``good`` failures."""
    calls = []
    end = FakeEnd()

    def connect(_settings, _deliver):
        calls.append(1)
        if good and len(calls) > good:
            return end, end
        raise error

    return connect, calls, end


def test_record_does_not_retry_a_refused_sign_in_and_keeps_the_password_out(tmp_path, monkeypatch):
    connect, calls, _ = _failing(AuthenticationError("401 Unauthorized"))
    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_CONNECT_WAIT_S", 0.0)
    with pytest.raises(ConnectionError, match="AuthenticationError: 401 Unauthorized") as caught:
        tais.record(_arguments(tmp_path))
    assert len(calls) == 1
    assert "Connection Username and Connection Password" in str(caught.value)
    assert "not-a-real-password" not in str(caught.value)


def test_record_tries_again_when_the_first_connection_gets_no_answer(tmp_path, monkeypatch, caplog):
    connect, calls, end = _failing(RuntimeError("Session connect timeout"), good=2)
    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_CONNECT_WAIT_S", 0.0)
    monkeypatch.setattr(config, "SWIM_STATUS_S", 0.05)
    assert tais.record(_arguments(tmp_path)) == 0
    assert len(calls) == 3
    assert end.closed == ["receiver", "service"]
    assert "attempt 2 of" in caplog.text
    assert "not-a-real-password" not in caplog.text


def test_record_gives_up_after_the_set_number_of_attempts(tmp_path, monkeypatch):
    connect, calls, _ = _failing(RuntimeError("Session connect timeout"))
    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    monkeypatch.setattr(config, "SWIM_CONNECT_ATTEMPTS", 3)
    monkeypatch.setattr(config, "SWIM_CONNECT_WAIT_S", 0.0)
    with pytest.raises(tais.UnreachableError, match="in 3 attempts: RuntimeError: Session connect"):
        tais.record(_arguments(tmp_path))
    assert len(calls) == 3


def test_a_stop_while_waiting_to_connect_ends_the_attempts(monkeypatch):
    connect, calls, _ = _failing(RuntimeError("Session connect timeout"))
    monkeypatch.setattr(tais, "connect", connect)
    stop = threading.Event()
    stop.set()
    with pytest.raises(ConnectionError, match="stopped before a connection was made"):
        tais._connect_patiently(None, None, stop)  # pylint: disable=protected-access
    assert len(calls) == 1


def test_record_says_so_when_the_solace_client_is_missing(tmp_path, monkeypatch):
    def connect(_settings, _deliver):
        raise ModuleNotFoundError("No module named 'solace'")

    monkeypatch.setattr(tais, "connect", connect)
    monkeypatch.setattr(tais.signal, "signal", lambda *_: None)
    with pytest.raises(ConnectionError, match="pip install solace-pubsubplus"):
        tais.record(_arguments(tmp_path))


def test_progress_line_says_which_facilities_were_seen_when_ours_is_absent(tmp_path):
    sink = tais.Sink(tmp_path)
    sink.handle(RECEIVED, message(facility="I90"), "")
    _, line = tais._progress(sink)  # pylint: disable=protected-access
    assert "Nothing from MSY yet; facilities seen: I90" in line
    sink.handle(RECEIVED, message(), "")
    counts, line = tais._progress(sink)  # pylint: disable=protected-access
    assert "Nothing from" not in line
    assert "kept 3 records over the city, 2 with no transponder" in line
    assert counts["messages"] == 2
