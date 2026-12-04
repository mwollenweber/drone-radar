"""Tests for the program that passes the monitor's alerts on to an SNS topic."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

import json
import subprocess

import pandas as pd
import pytest
from botocore.exceptions import ClientError

from droneradar import flights, monitor, notify, tracking

LAT, LON = 29.95, -90.07
START = 1_796_417_357.0  # 2026-12-04T20:49:17Z, 2:49 PM in New Orleans
LOG_LINE = "2026-12-04 20:50:35,576 INFO droneradar.monitor: TMSY: enough history to raise alerts"


def flight_log():
    frame = pd.DataFrame(
        {
            "latitude": [LAT, LAT, LAT],
            "longitude": [LON, LON, LON],
            "total_flight_time": [1200.0, 1200.0, 1200.0],
            "takeoff_utc": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"], utc=True),
        }
    )
    return flights.FlightLog(frame)


def alert_text(lat=LAT + 0.001):
    """An alert exactly as the monitor prints it."""
    cluster = tracking.Cluster(START, lat, LON, 3, 13, -8.0, 4.5)
    return monitor.format_alert(cluster, "TMSY", flight_log(), {})


def withdrawal_text():
    record = {
        "time_utc": "2026-12-04T20:49:17Z",
        "radar": "KHDC",
        "latitude": LAT,
        "longitude": LON,
    }
    return monitor.format_withdrawal(record, START + 600.0)


def entries(*texts, when=START, start=0):
    """Journal lines for some text, one entry a line, all received at the same moment."""
    lines = [line for text in texts for line in text.split("\n")]
    return [notify.Entry(f"c{start + i}", when, line) for i, line in enumerate(lines)]


class Outbox:
    """A stand-in publisher that records what it is given and can be made to fail."""

    def __init__(self):
        """Start with nothing sent, and working."""
        self.sent = []
        self.failing = False
        self.refuse = None

    def __call__(self, heading, message):
        """Record one message, or refuse it the way SNS does."""
        if self.failing:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "Publish")
        if self.refuse and self.refuse in message:
            raise ClientError({"Error": {"Code": "InvalidParameter", "Message": "no"}}, "Publish")
        self.sent.append((heading, message))


class Journal:
    """A stand-in journal: lines can be added, and reads resume after a cursor."""

    def __init__(self, lines=()):
        """Start with some lines already in the journal."""
        self.lines = list(lines)

    def add(self, *texts, when=START):
        """Append some text, one line an entry."""
        self.lines += entries(*texts, when=when, start=len(self.lines))

    def read(self, cursor):
        """Return the lines after a cursor, only the newest when there is none, or all."""
        if cursor is None:
            return self.lines[-1:]
        if cursor == notify.FROM_START:
            return list(self.lines)
        index = [line.cursor for line in self.lines].index(cursor)
        return self.lines[index + 1 :]


def sender(tmp_path, journal, now=START + 60.0):
    box = Outbox()
    return notify.Sender(tmp_path, box, journal.read, lambda: now), box


def test_collect_finds_the_monitors_own_alert_among_log_lines():
    text = alert_text()
    found, dealt_with = notify.collect(entries(LOG_LINE, text, LOG_LINE), START + 60.0)
    assert [alert.text for alert in found] == [text]
    assert dealt_with == len(text.split("\n")) + 2


def test_collect_finds_the_monitors_own_withdrawal():
    text = withdrawal_text()
    found, _ = notify.collect(entries(text, LOG_LINE), START + 60.0)
    assert [alert.text for alert in found] == [text]


def hover_text():
    """A hover-channel alert, headed the way the monitor's hover channel heads it."""
    flight = alert_text().split("\n")
    return "\n".join([flight[0].replace("DRONE FLIGHT", "HOVERING DRONE"), *flight[1:]])


def test_collect_finds_a_hover_alert():
    text = hover_text()
    found, _ = notify.collect(entries(LOG_LINE, text, LOG_LINE), START + 60.0)
    assert [alert.text for alert in found] == [text]


def test_collect_separates_blocks_that_follow_each_other():
    first, second = alert_text(), withdrawal_text()
    found, _ = notify.collect(entries(first, second, LOG_LINE), START + 60.0)
    assert [alert.text for alert in found] == [first, second]


def test_collect_leaves_a_fresh_block_at_the_end_for_the_next_poll():
    text = alert_text()
    lines = entries(LOG_LINE, LOG_LINE, text)
    found, dealt_with = notify.collect(lines, START + 1.0)
    assert not found
    assert dealt_with == 2
    found, dealt_with = notify.collect(lines, START + notify.SETTLE_S)
    assert [alert.text for alert in found] == [text]
    assert dealt_with == len(lines)


def test_collect_cuts_a_block_that_runs_on():
    runaway = "\n".join(
        ["=== SUSPECTED DRONE FLIGHT 2026-12-04T20:49:17Z ===", *["Radar:  x"] * 50]
    )
    found, _ = notify.collect(entries(runaway, LOG_LINE), START + 60.0)
    assert len(found[0].text.split("\n")) == notify.BLOCK_MAX_LINES


def test_collect_ignores_lines_that_are_not_alerts():
    found, dealt_with = notify.collect(entries(LOG_LINE, "Radar:  not in a block", ""), START)
    assert not found
    assert dealt_with == 3


def test_subject_gives_local_time_radar_and_the_launch_site_flag():
    assert notify.subject(alert_text()) == (
        "Suspected drone flight 2:49 PM, TMSY, near a known NOPD launch site"
    )
    assert notify.subject(alert_text(lat=LAT + 0.2)) == "Suspected drone flight 2:49 PM, TMSY"
    assert notify.subject(withdrawal_text()) == "Withdrawn: suspected drone flight 2:49 PM, KHDC"
    assert notify.subject(hover_text()) == (
        "Suspected hovering drone 2:49 PM, TMSY, near a known NOPD launch site"
    )


def test_subject_is_always_something_sns_accepts():
    odd = "=== SUSPECTED DRONE FLIGHT not-a-time ===\nRadar:       TMSY, " + "é" * 200
    line = notify.subject(odd)
    assert line == "Suspected drone flight not-a-time, TMSY"
    assert notify.subject("nothing like an alert") == "drone-radar alert"
    long = notify.subject("=== SUSPECTED DRONE FLIGHT " + "x" * 300 + " ===")
    assert len(long) == notify.SUBJECT_MAX
    assert long.isascii()


def test_body_keeps_the_alert_and_adds_local_time_and_a_map_link():
    text = alert_text()
    message = notify.body(text)
    assert message.startswith(text + "\n")
    assert "Local time:  Fri 4 Dec 2026, 2:49 PM" in message
    assert "https://www.openstreetmap.org/?mlat=29.95100&mlon=-90.07000#map=15/" in message
    assert notify.body("no time or place") == "no time or place\n"


def test_parse_journal_keeps_only_the_programs_own_text():
    def line(cursor, **more):
        return json.dumps({"__CURSOR": cursor, "__REALTIME_TIMESTAMP": "1796417357000000", **more})

    output = "\n".join(
        [
            line("a", _TRANSPORT="stdout", MESSAGE="Radar:       TMSY"),
            line("b", _TRANSPORT="journal", MESSAGE="Started radar-monitor.service."),
            line("c", _TRANSPORT="stdout", MESSAGE=[82, 97, 100]),
            "",
        ]
    )
    assert notify.parse_journal(output) == [
        notify.Entry("a", START, "Radar:       TMSY"),
        notify.Entry("b", START, ""),
        notify.Entry("c", START, ""),
    ]


def test_read_journal_resumes_after_a_cursor_or_reads_the_newest_line(monkeypatch):
    seen = []

    def run(command, **_):
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(notify.subprocess, "run", run)
    assert not notify.read_journal(None)
    assert not notify.read_journal("s=abc", "other.service")
    assert not notify.read_journal(notify.FROM_START)
    assert seen[0][-2:] == ["--lines", "1"]
    assert seen[1][-2:] == ["--after-cursor", "s=abc"]
    assert seen[1][2] == "other.service"
    assert seen[2][-1] == "--quiet"


def test_first_poll_starts_from_now_and_sends_nothing(tmp_path):
    journal = Journal(entries(alert_text(), LOG_LINE))
    mail, box = sender(tmp_path, journal)
    assert mail.poll() == 0
    assert not box.sent
    journal.add(withdrawal_text(), LOG_LINE)
    assert mail.poll() == 1
    assert [heading for heading, _ in box.sent] == [
        "Withdrawn: suspected drone flight 2:49 PM, KHDC"
    ]


def test_first_poll_of_an_empty_journal_sends_the_monitors_first_alert(tmp_path):
    journal = Journal()
    mail, box = sender(tmp_path, journal)
    assert mail.poll() == 0
    assert mail.place.read_text(encoding="utf-8") == notify.FROM_START
    journal.add(alert_text(), LOG_LINE)
    assert mail.poll() == 1
    assert box.sent[0][1] == notify.body(alert_text())


def test_poll_sends_each_alert_once(tmp_path):
    journal = Journal(entries(LOG_LINE))
    mail, box = sender(tmp_path, journal)
    mail.poll()
    journal.add(alert_text(), LOG_LINE)
    assert mail.poll() == 1
    assert mail.poll() == 0
    assert len(box.sent) == 1
    assert box.sent[0][1] == notify.body(alert_text())
    assert not list(mail.outbox.iterdir())
    assert mail.sent == 1


def test_an_alert_that_cannot_be_sent_waits_and_goes_first(tmp_path, caplog):
    journal = Journal(entries(LOG_LINE))
    mail, box = sender(tmp_path, journal)
    mail.poll()
    box.failing = True
    journal.add(alert_text(), LOG_LINE)
    with caplog.at_level("WARNING"):
        assert mail.poll() == 0
    assert "1 waiting, will try again" in caplog.text
    journal.add(withdrawal_text(), LOG_LINE, when=START + 5.0)
    assert mail.poll() == 0
    assert len(list(mail.outbox.glob("*.txt"))) == 2
    box.failing = False
    assert mail.poll() == 2
    assert [heading.split(":")[0] for heading, _ in box.sent] == [
        "Suspected drone flight 2",
        "Withdrawn",
    ]


def test_an_alert_refused_for_what_it_says_is_set_aside(tmp_path, caplog):
    journal = Journal(entries(LOG_LINE))
    mail, box = sender(tmp_path, journal)
    mail.poll()
    box.refuse = "TMSY"
    journal.add(alert_text(), withdrawal_text(), LOG_LINE)
    with caplog.at_level("ERROR"):
        assert mail.poll() == 1
    assert "refused for what it says" in caplog.text
    assert [heading.split(":")[0] for heading, _ in box.sent] == ["Withdrawn"]
    assert not list(mail.outbox.glob("*.txt"))
    assert [path.read_text(encoding="utf-8") for path in mail.failed.iterdir()] == [alert_text()]


def test_only_a_refusal_of_the_alerts_text_sets_it_aside():
    refused = ClientError({"Error": {"Code": "InvalidParameter"}}, "Publish")
    no_key = ClientError({"Error": {"Code": "InvalidClientTokenId"}}, "Publish")
    assert notify.refused_for_its_text(refused)
    assert notify.refused_for_its_text(notify.ParamValidationError(report="bad"))
    assert not notify.refused_for_its_text(no_key)
    assert not notify.refused_for_its_text(OSError("down"))


def test_a_restart_carries_on_from_the_saved_place(tmp_path):
    journal = Journal(entries(LOG_LINE))
    mail, box = sender(tmp_path, journal)
    mail.poll()
    journal.add(alert_text(), LOG_LINE)
    again, later_box = sender(tmp_path, journal)
    assert again.poll() == 1
    assert not box.sent
    assert len(later_box.sent) == 1


def test_a_block_still_arriving_is_sent_whole_at_the_next_poll(tmp_path):
    journal = Journal(entries(LOG_LINE))
    text = alert_text()
    mail, box = sender(tmp_path, journal, now=START + 1.0)
    mail.poll()
    journal.add("\n".join(text.split("\n")[:4]))
    assert mail.poll() == 0
    journal.add("\n".join(text.split("\n")[4:]), LOG_LINE)
    assert mail.poll() == 1
    assert box.sent[0][1] == notify.body(text)


def test_sns_publisher_takes_the_region_from_the_topic(monkeypatch):
    calls = []

    class Client:
        """A stand-in for boto3's SNS client."""

        def publish(self, **parts):
            """Record what would have been published."""
            calls.append(parts)

    def client(service, region_name):
        calls.append((service, region_name))
        return Client()

    monkeypatch.setattr(notify.boto3, "client", client)
    topic = "arn:aws:sns:us-east-1:000000000000:example"
    notify.sns_publisher(topic)("heading", "message")
    assert calls == [
        ("sns", "us-east-1"),
        {"TopicArn": topic, "Subject": "heading", "Message": "message"},
    ]


def test_main_sends_a_test_message(capsys):
    box = Outbox()
    assert notify.main(["--topic", "arn:a:b:c:d:e", "--test"], make=lambda _: box) == 0
    assert box.sent[0][0] == "drone-radar: test message"
    box.failing = True
    assert notify.main(["--topic", "arn:a:b:c:d:e", "--test"], make=lambda _: box) == 1
    assert "could not send the test message: ClientError" in capsys.readouterr().out


def test_main_needs_a_state_folder_to_run(capsys):
    assert notify.main(["--topic", "arn:a:b:c:d:e"], make=lambda _: Outbox()) == 2
    assert "--state is needed" in capsys.readouterr().out


def test_main_needs_a_topic_unless_it_is_a_dry_run(tmp_path, monkeypatch, capsys, caplog):
    assert notify.main(["--state", str(tmp_path)]) == 2
    assert "--topic is needed" in capsys.readouterr().out
    journal = Journal(entries(LOG_LINE))
    monkeypatch.setattr(notify, "read_journal", lambda cursor, _unit: journal.read(cursor))
    arguments = ["--dry-run", "--state", str(tmp_path), "--interval", "0"]
    assert notify.main(arguments, polls=1) == 0
    journal.add(alert_text(), LOG_LINE, when=0.0)
    with caplog.at_level("INFO"):
        assert notify.main(arguments, polls=1) == 0
    assert "Would send: Suspected drone flight 2:49 PM, TMSY" in caplog.text
    assert not list((tmp_path / "outbox").iterdir())


@pytest.mark.parametrize(
    ("failure", "forgets"),
    [
        (subprocess.CalledProcessError(1, "journalctl"), True),
        (subprocess.TimeoutExpired("journalctl", 120), False),
    ],
)
def test_main_keeps_going_when_the_journal_cannot_be_read(tmp_path, monkeypatch, failure, forgets):
    def fail(*_):
        raise failure

    (tmp_path / "cursor").write_text("s=old")
    monkeypatch.setattr(notify, "read_journal", fail)
    arguments = ["--topic", "arn:a:b:c:d:e", "--state", str(tmp_path), "--interval", "0"]
    assert notify.main(arguments, make=lambda _: Outbox(), polls=2) == 0
    assert (tmp_path / "cursor").exists() is not forgets
