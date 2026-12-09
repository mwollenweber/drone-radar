"""Send each alert the live monitor prints to an Amazon SNS topic, which delivers it by email.

The monitor writes an alert to standard output and a row to ``alerts.csv``, and
tells nobody. On a server that means an alert waits until someone looks. This
module is a second, separate program that passes each alert on as it appears.

It does not touch the monitor. Under systemd the monitor's output goes to the
journal, so this program reads the journal, finds the alert blocks in it, and
publishes each one. An alert block is what :func:`droneradar.monitor.format_alert`
and :func:`droneradar.monitor.format_withdrawal` return: a line beginning
``=== SUSPECTED DRONE FLIGHT``, ``=== SUSPECTED HOVERING DRONE`` or
``=== WITHDRAWN: SUSPECTED DRONE FLIGHT``, then lines of the form
``Label:   text``. Withdrawals are sent too, so that an alert the monitor has
taken back is not left standing in the reader's inbox.

Three things keep an alert from being lost or sent twice:

- The place reached in the journal is saved, so a restart carries on from it.
- An alert is written to an outbox folder before that place moves on, and is
  deleted only once SNS has accepted it. One that cannot be sent is tried again
  at every later poll, in order.
- An alert block at the very end of the journal is left for the next poll
  unless it is a few seconds old, in case the rest of it has not arrived.

An alert SNS refuses for what it says, rather than for a fault that would refuse
any alert, is moved to a ``failed`` folder beside the outbox and logged, so that
it does not hold up the alerts behind it.

The first time it runs it starts from the present: alerts already in the
journal are not sent. If the monitor has written nothing yet, it starts from the
journal's beginning instead, so the monitor's first alert is sent.

Run it as ``python -m droneradar.notify --topic ARN --state DIR``. With
``--test`` it sends one test message and stops. With ``--dry-run`` it needs no
topic and sends nothing: it logs what it would have sent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError

from droneradar.timeutil import LOCAL_TZ

log = logging.getLogger(__name__)

MONITOR_UNIT = "radar-monitor.service"
POLL_S = 30.0
# The monitor writes a whole alert in one go, so its lines reach the journal within
# milliseconds of each other. A block at the end of the journal this old is complete.
SETTLE_S = 5.0
# SNS refuses a subject longer than this, or one that is not plain ASCII.
SUBJECT_MAX = 100
# No alert has this many lines. A block that runs on is cut here rather than swallowing
# whatever followed it.
BLOCK_MAX_LINES = 20

# The hover channel's alerts say HOVERING DRONE; a withdrawal names either kind as a flight.
HEADER = re.compile(
    r"^=== (?P<withdrawn>WITHDRAWN: )?SUSPECTED (?P<what>DRONE FLIGHT|HOVERING DRONE) "
    r"(?P<stamp>\S+) ===$"
)
_FIELD = re.compile(r"^[A-Z][A-Za-z ]{1,12}:\s+\S")
_RADAR = re.compile(r"^Radar:\s+(?P<site>[A-Z0-9]{4})\b", re.MULTILINE)
_LOCATION = re.compile(r"^Location:\s+(?P<lat>-?\d+\.\d+), (?P<lon>-?\d+\.\d+)", re.MULTILINE)
_NEAR_SITE = "NEAR a known NOPD launch site"
# SNS's answers to a message it will never accept, whatever else is right. Other refusals,
# such as a bad key or a missing topic, refuse every alert alike, so alerts wait for a fix.
_REFUSED_FOR_ITS_TEXT = frozenset({"InvalidParameter", "InvalidParameterValue"})
# The saved place that means "from the journal's beginning": the monitor had written
# nothing when this program first looked.
FROM_START = ""

Publish = Callable[[str, str], None]
Read = Callable[[str | None], "list[Entry]"]


@dataclass(frozen=True)
class Entry:
    """One line of the journal.

    Attributes:
        cursor: The journal's own marker for this line; reading can resume after it.
        when: When the journal received the line, Unix seconds.
        text: The line, or ``""`` for a line that did not come from the monitor's output.
    """

    cursor: str
    when: float
    text: str


@dataclass(frozen=True)
class Alert:
    """One alert block found in the journal.

    Attributes:
        when: When the journal received its first line, Unix seconds.
        text: The block, exactly as the monitor printed it.
    """

    when: float
    text: str


def parse_journal(output: str) -> list[Entry]:
    """Read ``journalctl --output json``: one JSON object a line.

    Args:
        output: What ``journalctl`` printed.

    Returns:
        The lines in order. A line systemd wrote itself, or one that is not text,
        keeps its place with empty text, so that it still ends an alert block and
        still moves the saved place on.
    """
    entries = []
    for line in output.splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        message = item.get("MESSAGE")
        from_program = item.get("_TRANSPORT") == "stdout" and isinstance(message, str)
        entries.append(
            Entry(
                cursor=str(item["__CURSOR"]),
                when=int(item.get("__REALTIME_TIMESTAMP", 0)) / 1e6,
                text=message if from_program else "",
            )
        )
    return entries


def read_journal(cursor: str | None, unit: str = MONITOR_UNIT) -> list[Entry]:
    """Read a unit's journal after a saved place, or only its newest line.

    Args:
        cursor: Where to resume, from :attr:`Entry.cursor`. ``None`` reads just the
            newest line, which is how a first run finds the present.
            :data:`FROM_START` reads every line.
        unit: The systemd unit whose output is read.

    Returns:
        The lines after the cursor, oldest first.

    Raises:
        subprocess.CalledProcessError: ``journalctl`` failed, for instance because
            the saved place is no longer in the journal.
    """
    command = ["journalctl", "--unit", unit, "--output", "json", "--no-pager", "--quiet"]
    if cursor:
        command += ["--after-cursor", cursor]
    elif cursor is None:
        command += ["--lines", "1"]
    done = subprocess.run(command, capture_output=True, text=True, check=True, timeout=120)
    return parse_journal(done.stdout)


def collect(entries: Iterable[Entry], now: float) -> tuple[list[Alert], int]:
    """Find the alert blocks in a run of journal lines.

    Args:
        entries: Journal lines, oldest first.
        now: The time now, Unix seconds.

    Returns:
        The complete blocks, and how many of the lines are dealt with. The count
        stops short of a block that is still at the end of the journal and less
        than :data:`SETTLE_S` old, so the next poll reads that block again whole.
    """
    entries = list(entries)
    alerts: list[Alert] = []
    block: list[Entry] = []
    start = 0
    for index, entry in enumerate(entries):
        if block and (
            HEADER.match(entry.text)
            or not _FIELD.match(entry.text)
            or len(block) >= BLOCK_MAX_LINES
        ):
            alerts.append(Alert(block[0].when, "\n".join(line.text for line in block)))
            block = []
        if HEADER.match(entry.text):
            start = index
            block = [entry]
        elif block:
            block.append(entry)
    if block and now - block[-1].when < SETTLE_S:
        return alerts, start
    if block:
        alerts.append(Alert(block[0].when, "\n".join(line.text for line in block)))
    return alerts, len(entries)


def local_time(stamp: str) -> datetime | None:
    """Turn the UTC time in an alert's first line into New Orleans time.

    Args:
        stamp: The time as the monitor wrote it, for example ``2026-12-04T20:49:17Z``.

    Returns:
        The same moment in local time, or ``None`` if the text is not a time.
    """
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(LOCAL_TZ)
    except ValueError:
        return None


def clock(moment: datetime) -> str:
    """Format a time of day the way people say it, for example ``2:49 PM``."""
    return f"{moment:%I:%M %p}".lstrip("0")


def subject(text: str) -> str:
    """Write the subject line for an alert block.

    Args:
        text: The block.

    Returns:
        A plain ASCII line of at most :data:`SUBJECT_MAX` characters: what it is,
        the local time, the radar, and whether it is near a known launch site.
    """
    first = text.split("\n", 1)[0]
    found = HEADER.match(first)
    if not found:
        return "drone-radar alert"
    moment = local_time(found["stamp"])
    kind = f"suspected {found['what'].lower()}"
    kind = f"Withdrawn: {kind}" if found["withdrawn"] else kind.capitalize()
    parts = [f"{kind} {clock(moment) if moment else found['stamp']}"]
    radar = _RADAR.search(text)
    if radar:
        parts.append(radar["site"])
    if _NEAR_SITE in text:
        parts.append("near a known NOPD launch site")
    line = ", ".join(parts).encode("ascii", "replace").decode("ascii")
    return line[:SUBJECT_MAX]


def body(text: str) -> str:
    """Write the message for an alert block.

    Args:
        text: The block.

    Returns:
        The block as the monitor printed it, then the local time and a map link
        for its location where the block gives them.
    """
    extra = []
    found = HEADER.match(text.split("\n", 1)[0])
    moment = local_time(found["stamp"]) if found else None
    if moment:
        extra.append(f"Local time:  {moment:%a} {moment.day} {moment:%b %Y}, {clock(moment)}")
    place = _LOCATION.search(text)
    if place:
        lat, lon = place["lat"], place["lon"]
        extra.append(
            f"Map:         https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=15/{lat}/{lon}"
        )
    return "\n".join([text, "", *extra]).rstrip() + "\n"


def write_whole(path: Path, text: str) -> None:
    """Write a file so that a reader sees the old contents or the new, never part of both."""
    partial = path.with_name(path.name + ".part")
    partial.write_text(text, encoding="utf-8")
    partial.replace(path)


@dataclass
class Sender:
    """Passes alerts from the journal to a publisher, keeping its place on disk.

    Attributes:
        state: Folder for the saved place in the journal and the outbox.
        publish: Called with a subject and a message for each alert; raises if the
            alert could not be sent.
        read: Returns the journal lines after a cursor; see :func:`read_journal`.
        now: Returns the time now, Unix seconds.
        sent: How many alerts have been sent since this object was made.
    """

    state: Path
    publish: Publish
    read: Read = read_journal
    now: Callable[[], float] = time.time
    sent: int = field(default=0, init=False)

    @property
    def outbox(self) -> Path:
        """Folder holding the alerts not yet accepted by the publisher."""
        return self.state / "outbox"

    @property
    def failed(self) -> Path:
        """Folder holding the alerts the publisher refused for what they say."""
        return self.state / "failed"

    @property
    def place(self) -> Path:
        """File holding the journal cursor reached so far."""
        return self.state / "cursor"

    def poll(self) -> int:
        """Read what is new in the journal and send every alert that is waiting.

        Returns:
            How many alerts were sent by this call.
        """
        self.outbox.mkdir(parents=True, exist_ok=True)
        cursor = self.place.read_text(encoding="utf-8").strip() if self.place.exists() else None
        entries = self.read(cursor)
        if cursor is None:
            # A first run. Start from the present rather than send the journal's history;
            # with no history yet, from the beginning, so the first alert is not taken
            # for the present and skipped.
            if entries:
                write_whole(self.place, entries[-1].cursor)
                log.info("Starting from now; alerts already in the journal are not sent")
            else:
                write_whole(self.place, FROM_START)
                log.info("The monitor has written nothing yet; starting from its first line")
            return 0
        alerts, dealt_with = collect(entries, self.now())
        for alert in alerts:
            digest = hashlib.sha256(alert.text.encode()).hexdigest()[:12]
            # Named by when the journal got it, so the outbox sorts oldest first, and by
            # its contents, so reading the same block twice does not queue it twice.
            write_whole(self.outbox / f"{int(alert.when * 1e6):020d}-{digest}.txt", alert.text)
        if dealt_with:
            write_whole(self.place, entries[dealt_with - 1].cursor)
        return self.flush()

    def flush(self) -> int:
        """Send the outbox, oldest first, stopping at the first that cannot be sent.

        Returns:
            How many alerts were sent by this call.
        """
        count = 0
        for path in sorted(self.outbox.glob("*.txt")):
            text = path.read_text(encoding="utf-8")
            try:
                self.publish(subject(text), body(text))
            except (ParamValidationError, ClientError) as exc:
                if refused_for_its_text(exc):
                    self.failed.mkdir(parents=True, exist_ok=True)
                    path.replace(self.failed / path.name)
                    log.error(
                        "An alert was refused for what it says (%s); moved to %s",
                        exc,
                        self.failed / path.name,
                    )
                    continue
                self._wait(exc)
                break
            except (BotoCoreError, OSError) as exc:
                self._wait(exc)
                break
            path.unlink()
            count += 1
        self.sent += count
        return count

    def _wait(self, exc: Exception) -> None:
        """Log that the outbox waits for the next poll."""
        log.warning(
            "Could not send an alert (%s: %s); %d waiting, will try again",
            type(exc).__name__,
            exc,
            len(list(self.outbox.glob("*.txt"))),
        )


def refused_for_its_text(exc: Exception) -> bool:
    """Say whether the publisher refused an alert for what it says.

    Args:
        exc: What the publisher raised.

    Returns:
        True when sending the same alert again can never work, though another could.
    """
    if isinstance(exc, ParamValidationError):
        return True
    return isinstance(exc, ClientError) and (
        exc.response.get("Error", {}).get("Code") in _REFUSED_FOR_ITS_TEXT
    )


def sns_publisher(topic: str) -> Publish:
    """Make the function that publishes to an SNS topic.

    Args:
        topic: The topic's ARN. Its fourth field is the region.

    Returns:
        A function taking a subject and a message.
    """
    client: Any = boto3.client("sns", region_name=topic.split(":")[3])

    def publish(heading: str, message: str) -> None:
        client.publish(TopicArn=topic, Subject=heading, Message=message)
        log.info("Sent: %s", heading)

    return publish


def log_only(heading: str, message: str) -> None:
    """Stand in for a publisher: log an alert instead of sending it.

    Args:
        heading: The subject line.
        message: The message.
    """
    log.info("Would send: %s (%d lines)", heading, len(message.splitlines()))


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    summary = "Send each alert the live monitor prints to an SNS topic, which emails it."
    parser = argparse.ArgumentParser(prog="python -m droneradar.notify", description=summary)
    parser.add_argument("--topic", help="ARN of the SNS topic to publish to")
    parser.add_argument(
        "--state", type=Path, help="folder for the place reached in the journal and the outbox"
    )
    parser.add_argument("--unit", default=MONITOR_UNIT, help="systemd unit the monitor runs as")
    parser.add_argument(
        "--interval", type=float, default=POLL_S, help="seconds between looks at the journal"
    )
    parser.add_argument("--test", action="store_true", help="send one test message and stop")
    parser.add_argument(
        "--dry-run", action="store_true", help="log what would be sent instead of sending it"
    )
    return parser


def main(
    argv: list[str] | None = None,
    make: Callable[[str], Publish] = sns_publisher,
    polls: int | None = None,
) -> int:
    """Run the sender.

    Args:
        argv: Command-line arguments; defaults to the process's own.
        make: Makes the publisher for a topic. Tests pass a stand-in.
        polls: Stop after this many looks at the journal. ``None`` runs until stopped.

    Returns:
        0, or 1 if the test message could not be sent, or 2 for a missing argument.
    """
    arguments = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("botocore", "boto3", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if not arguments.topic and not arguments.dry_run:
        print("notify: --topic is needed unless --dry-run is given")
        return 2
    publish = log_only if arguments.dry_run else make(arguments.topic)
    if arguments.test:
        message = (
            "This is a test from the drone-radar server.\n\n"
            "Alerts from the weather-radar monitor will arrive at this address, "
            "each one as it is raised.\n"
        )
        try:
            publish("drone-radar: test message", message)
        except (BotoCoreError, ClientError, OSError) as exc:
            print(f"notify: could not send the test message: {type(exc).__name__}: {exc}")
            return 1
        print("notify: test message sent")
        return 0
    if arguments.state is None:
        print("notify: --state is needed unless --test is given")
        return 2

    def read(cursor: str | None) -> list[Entry]:
        return read_journal(cursor, arguments.unit)

    sender = Sender(arguments.state, publish, read)
    done = 0
    while polls is None or done < polls:
        try:
            sender.poll()
        except subprocess.CalledProcessError as exc:
            # Most likely the saved place has been rotated out of the journal. Forget it;
            # the next look starts from the present.
            log.warning("Could not read the journal (%s); starting again from now", exc)
            sender.place.unlink(missing_ok=True)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            log.warning("Could not read the journal (%s: %s)", type(exc).__name__, exc)
        done += 1
        if polls is None or done < polls:
            time.sleep(arguments.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
