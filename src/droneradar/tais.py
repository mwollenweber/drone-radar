"""Read the FAA's terminal radar track feed (TAIS) and write its records over the city.

TAIS is the service of the FAA's STDDS product that carries what each
approach-control radar system is tracking: one ``TATrackAndFlightPlan`` message
per facility about every five seconds, each holding a record per target. It is
delivered through the SWIM Cloud Distribution Service (SCDS), a Solace message
broker that every subscriber gets a queue on.

This module parses those messages, keeps the records of one facility that lie
in a box over the city, writes them to hourly files, and holds the connection
to the broker. :mod:`droneradar.swim` is the command line over it.

Only :mod:`droneradar.config` and the standard library are imported here.
Solace's Python client (``solace-pubsubplus``) is imported when the connection
is made, so everything else works, and is tested, without it.

The layout of the messages was taken from a public third-party client, not
from the FAA's schema, so the first raw messages of every kind are saved for
checking against it.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import queue
import re
import secrets
import signal
import ssl
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from droneradar import config

log = logging.getLogger(__name__)

TRACK_MESSAGE = "TATrackAndFlightPlan"
ENV_KEYS = ("SCDS_HOST", "SCDS_VPN", "SCDS_USERNAME", "SCDS_PASSWORD", "SCDS_QUEUE")
STATUS_FILE = "status.json"
COVERAGE_FILE = "coverage.jsonl"
LABELS = (
    "tracked_transponder",
    "tracked_no_transponder",
    "untracked_transponder",
    "untracked_no_transponder",
)

_MAX_KINDS = 200
_RETRY_MS = 5000
_TRACED_FAILURES = 10
_REFUSED = ("AuthenticationError", "AuthorizationError")
_REFUSED_HINT = (
    "the broker refused the sign-in. SCDS_USERNAME and SCDS_PASSWORD must be the subscription's "
    "Connection Username and Connection Password, which differ from the portal's sign-in name "
    "and password, and SCDS_HOST must be its JMS Connection URL"
)


class UnreachableError(ConnectionError):
    """The broker never answered. Unlike a refused sign-in, this is worth trying again later."""


_ROOT = re.compile(rb"<(?:[\w.-]+:)?([A-Za-z][\w.-]*)[\s/>]")
_SOURCE = re.compile(rb"<(?:[\w.-]+:)?src>\s*([\w-]{1,12})\s*<")
_PEM = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL)

Row = dict[str, Any]
Deliver = Callable[[float, bytes, str], None]


# --- reading one message ---------------------------------------------------------


@dataclass(frozen=True)
class Message:
    """One parsed track message.

    Attributes:
        facility: Source facility, the ``src`` element.
        records: For each record, the leaf elements of its ``track`` and of its
            ``flightPlan`` (None when the record has no flight plan).
    """

    facility: str | None
    records: list[tuple[dict[str, str], dict[str, str] | None]]


def _local(tag: str) -> str:
    """Element name without its XML namespace."""
    return tag.rsplit("}", 1)[-1]


def _leaves(element: ET.Element) -> dict[str, str]:
    """Text of every child element that has no children of its own."""
    return {_local(child.tag): (child.text or "").strip() for child in element if len(child) == 0}


def _child(element: ET.Element, name: str) -> ET.Element | None:
    """First child with this name, whatever its namespace."""
    return next((child for child in element if _local(child.tag) == name), None)


def root_name(payload: bytes) -> str:
    """Name of a message's root element, read without parsing the message."""
    for match in _ROOT.finditer(payload[:600]):
        return match.group(1).decode("ascii", "replace")
    return "unknown"


def source_name(payload: bytes) -> str:
    """Source facility of a track message, read without parsing the message."""
    found = _SOURCE.search(payload[:800])
    return found.group(1).decode("ascii", "replace") if found else "unknown"


def _bump(counter: Counter[str], key: str) -> None:
    """Count a key, folding new keys into ``other`` once there are too many."""
    counter[key if key in counter or len(counter) < _MAX_KINDS else "other"] += 1


def parse_message(payload: bytes) -> Message | None:
    """Parse one ``TATrackAndFlightPlan`` message.

    Args:
        payload: The message body.

    Returns:
        The parsed message, or None if the body is not well-formed XML or
        declares a document type (which a track message never does and which
        is how an XML parser is attacked).
    """
    if b"<!DOCTYPE" in payload or b"<!ENTITY" in payload:
        return None
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return None
    source = _child(root, "src")
    records = []
    for entry in root:
        if _local(entry.tag) != "record":
            continue
        track = _child(entry, "track")
        if track is None:
            continue
        plan = _child(entry, "flightPlan")
        records.append((_leaves(track), _leaves(plan) if plan is not None else None))
    return Message((source.text or "").strip() if source is not None else None, records)


def blank(value: str | None) -> bool:
    """Whether an identifier is missing, empty or all zeros."""
    return value is None or not value.strip().strip("0")


def cooperative(track: dict[str, str], plan: dict[str, str] | None) -> bool:
    """Whether a record shows any sign of a transponder or of a filed flight.

    Args:
        track: Leaf elements of the record's ``track``.
        plan: Leaf elements of its ``flightPlan``, or None.

    Returns:
        True if the record has a flight plan, is marked as ADS-B, or reports a
        beacon code or a Mode S address that is not all zeros.
    """
    return (
        bool(plan)
        or track.get("adsb") == "1"
        or not blank(track.get("reportedBeaconCode"))
        or not blank(track.get("acAddress"))
    )


def epoch(text: str | None) -> float | None:
    """Parse an ISO 8601 time as Unix seconds; None if missing or malformed.

    A time with no zone is taken as UTC, which is what the feed uses.
    """
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def to_row(
    facility: str, track: dict[str, str], plan: dict[str, str] | None, received: float
) -> Row | None:
    """Turn one record into the row that is written to disk.

    Args:
        facility: Source facility.
        track: Leaf elements of the record's ``track``.
        plan: Leaf elements of its ``flightPlan``, or None.
        received: When the message arrived, Unix seconds.

    Returns:
        The row, or None if the record has no usable position. ``t`` is the
        radar's own time for the position where given, else the arrival time.
    """
    try:
        lat, lon = float(track["lat"]), float(track["lon"])
    except (KeyError, ValueError):
        return None
    row: Row = {
        "recv": round(received, 3),
        "t": round(epoch(track.get("mrtTime")) or received, 3),
        "src": facility,
        "lat": lat,
        "lon": lon,
        "tracked": not blank(track.get("trackNum")),
        "coop": cooperative(track, plan),
        "track": track,
    }
    if plan:
        row["plan"] = plan
    return row


def label(row: Row) -> str:
    """Which of :data:`LABELS` a row belongs to."""
    tracked = "tracked" if row["tracked"] else "untracked"
    return f"{tracked}_{'transponder' if row['coop'] else 'no_transponder'}"


def in_box(lat: float, lon: float, box: tuple[float, float, float, float]) -> bool:
    """Whether a point lies in a ``(south, west, north, east)`` box."""
    return box[0] <= lat <= box[2] and box[1] <= lon <= box[3]


# --- writing ---------------------------------------------------------------------


class Sink:  # pylint: disable=too-many-instance-attributes
    """Filter the messages and write the kept records to hourly files.

    A record is kept if it comes from the chosen facility and lies in the
    chosen box. Counts cover everything seen, so the progress file shows
    whether the feed is alive, which facilities it carries and what share of
    it is of interest.

    Attributes:
        counts: Messages, bytes and records seen, and records kept, by kind.
        kinds: Messages by root element.
        facilities: Track messages by source facility.
        topics: Messages by the topic they were published to.
    """

    def __init__(
        self,
        out: Path,
        facility: str = config.SWIM_FACILITY,
        box: tuple[float, float, float, float] = config.SWIM_BBOX,
    ) -> None:
        """Create the output directories.

        Args:
            out: Directory for the hourly files, samples and progress file.
            facility: Facility whose records are kept.
            box: ``(south, west, north, east)`` the records must lie in.
        """
        self.out = out
        self.facility = facility
        self.box = box
        self.counts: Counter[str] = Counter()
        self.kinds: Counter[str] = Counter()
        self.facilities: Counter[str] = Counter()
        self.topics: Counter[str] = Counter()
        self.started = time.time()
        self.latest: float | None = None
        self._marker = facility.encode()
        self._samples: Counter[str] = Counter()
        self._file: IO[str] | None = None
        self._closed = False
        self._hour = ""
        # A later run never appends to this run's files: a run that was killed leaves its
        # last file cut short, and a gzip stream that resumes after a cut cannot be read.
        self._run = f"{int(self.started * 1000)}-{secrets.token_hex(2)}"
        self._flushed = 0.0
        self._lock = threading.Lock()
        (out / "samples").mkdir(parents=True, exist_ok=True)

    def handle(self, received: float, payload: bytes, topic: str = "") -> None:
        """Count one message and write any of its records that qualify.

        Args:
            received: When the message arrived, Unix seconds.
            payload: The message body.
            topic: Topic the message was published to, if known.
        """
        with self._lock:
            if self._closed:
                # The recorder gave up waiting for the backlog; a file opened now would never
                # be closed, so the message is counted and not written.
                self.counts["after_close"] += 1
                return
            self.counts["messages"] += 1
            self.counts["bytes"] += len(payload)
            kind = root_name(payload)
            _bump(self.kinds, kind)
            _bump(self.topics, topic)
            if kind != TRACK_MESSAGE:
                self._sample(kind, payload, 2)
                return
            source = source_name(payload)
            _bump(self.facilities, source)
            if source == self.facility:
                # Counted apart from the table by facility, which is folded and cut for display.
                self.counts["facility_messages"] += 1
            if self._marker not in payload:
                return
            message = parse_message(payload)
            if message is None:
                self.counts["unparsed"] += 1
                return
            if message.facility != self.facility:
                return
            seen = {self._record(track, plan, received) for track, plan in message.records}
            for name in ("facility", *sorted(seen - {"tracked_transponder"})):
                self._sample(name, payload, config.SWIM_SAMPLE_COUNT)
            if self._file is not None and received - self._flushed >= config.SWIM_FLUSH_S:
                self._file.flush()
                self._flushed = received

    def _record(self, track: dict[str, str], plan: dict[str, str] | None, received: float) -> str:
        """Count one record, write it if it lies in the box, and return its kind."""
        row = to_row(self.facility, track, plan, received)
        if row is None:
            kind = "transponder" if cooperative(track, plan) else "no_transponder"
            self.counts[f"no_position_{kind}"] += 1
            return "no_position"
        kind = label(row)
        self.counts[f"seen_{kind}"] += 1
        self.latest = max(self.latest or 0.0, row["t"])
        if in_box(row["lat"], row["lon"], self.box):
            self.counts[f"kept_{kind}"] += 1
            self._write(row)
        return kind

    def _write(self, row: Row) -> None:
        """Append a row to this run's file for the hour it arrived in."""
        hour = time.strftime("%Y%m%dT%H", time.gmtime(row["recv"]))
        if hour != self._hour or self._file is None:
            if self._file is not None:
                self._file.close()
            # Stays open across calls; close() and the next hour's rotation close it.
            self._file = gzip.open(  # noqa: SIM115  pylint: disable=consider-using-with
                self.out / f"tais-{hour}-{self._run}.jsonl.gz", "at", encoding="utf-8"
            )
            self._hour = hour
        self._file.write(json.dumps(row, separators=(",", ":")) + "\n")

    def _sample(self, name: str, payload: bytes, limit: int) -> None:
        """Keep the first few raw messages of a kind for inspection."""
        if self._samples[name] >= limit or len(self._samples) > _MAX_KINDS:
            return
        self._samples[name] += 1
        safe = re.sub(r"[^\w-]", "_", name)[:60]
        (self.out / "samples" / f"{safe}-{self._samples[name]:02d}.xml").write_bytes(payload)

    def fail(self) -> int:
        """Count a message whose handling raised an error, and return how many have."""
        with self._lock:
            self.counts["failed"] += 1
            return self.counts["failed"]

    def drop(self) -> None:
        """Count a message that arrived faster than it could be parsed."""
        with self._lock:
            self.counts["dropped"] += 1

    def status(self) -> dict[str, Any]:
        """Describe progress so far.

        Returns:
            Start and update times, the counts, the messages by kind, facility
            and topic, and how far the facility's newest position lags the
            clock, in seconds.
        """
        with self._lock:
            now = time.time()
            return {
                "started_utc": iso(self.started),
                "updated_utc": iso(now),
                "facility": self.facility,
                "box_south_west_north_east": list(self.box),
                "counts": dict(sorted(self.counts.items())),
                "messages_by_kind": dict(self.kinds.most_common(30)),
                "track_messages_by_facility": dict(self.facilities.most_common(60)),
                "messages_by_topic": dict(self.topics.most_common(30)),
                "latest_position_utc": iso(self.latest) if self.latest else None,
                "lag_seconds": round(now - self.latest, 1) if self.latest else None,
            }

    def write_status(self) -> None:
        """Write the progress file, and note in the coverage file that the feed is being read.

        The progress file is replaced in one step. The coverage file gains one
        line, the time and the facility's messages so far, from which the
        periods the recorder was really receiving can be worked out later.
        """
        status = self.status()
        scratch = self.out / (STATUS_FILE + ".tmp")
        scratch.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
        scratch.replace(self.out / STATUS_FILE)
        beat = {
            "t": round(time.time(), 1),
            "facility_messages": status["counts"].get("facility_messages", 0),
        }
        with (self.out / COVERAGE_FILE).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(beat) + "\n")

    def close(self) -> None:
        """Close the open hourly file; messages handled after this are only counted."""
        with self._lock:
            self._closed = True
            if self._file is not None:
                self._file.close()
                self._file = None
                self._hour = ""


def iso(moment: float) -> str:
    """Unix seconds as an ISO 8601 UTC time to the second."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


def read_rows(out: Path) -> Iterator[Row]:
    """Read every recorded row, oldest file first.

    A file that was being written when the recorder was killed ends mid-stream;
    its complete rows are returned and the damaged tail is skipped.

    Args:
        out: Directory the recorder wrote to.

    Yields:
        One row per recorded record.
    """
    for path in sorted(out.glob("tais-*.jsonl.gz")):
        try:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue
        except (EOFError, OSError) as exc:
            log.warning("%s ends early: %s", path.name, exc)


# --- connecting ------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """What is needed to reach one SCDS subscription.

    Attributes:
        host: Broker address, as the portal's connection details give it.
        vpn: Message VPN, ``STDDS`` for this product.
        username: SCDS user name.
        password: SCDS password. Never logged or printed.
        queue: Queue the subscription delivers to.
        trust: Directory of trusted root certificates.
        compression: ZLIB level for the connection, 0 for none.
    """

    host: str
    vpn: str
    username: str
    queue: str
    trust: Path
    password: str = field(repr=False)
    compression: int = config.SWIM_COMPRESSION_LEVEL


def _unquote(value: str) -> str:
    """Remove one pair of matching quotes from around a value."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def load_env(path: Path) -> dict[str, str]:
    """Read ``KEY=VALUE`` lines from a file.

    Args:
        path: File to read. Blank lines and lines starting with ``#`` are skipped.

    Returns:
        The values by key. Everything after the first ``=`` is the value, so a
        password may contain ``=`` or ``#``.
    """
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = _unquote(value.strip())
    return values


def settings_from(values: dict[str, str], trust: Path) -> Settings:
    """Build the connection settings from the values of an env file.

    Args:
        values: Output of :func:`load_env`.
        trust: Directory of trusted root certificates.

    Returns:
        The settings.

    Raises:
        ValueError: If a value is missing or still the example placeholder, or
            the trust directory is missing or empty.
    """
    missing = [key for key in ENV_KEYS if not values.get(key) or "your-" in values[key]]
    if missing:
        raise ValueError(f"not filled in: {', '.join(missing)}")
    if not trust.is_dir() or not any(trust.iterdir()):
        raise ValueError(f"no certificates in {trust}; run the trust step first")
    return Settings(
        host=values["SCDS_HOST"],
        vpn=values["SCDS_VPN"],
        username=values["SCDS_USERNAME"],
        queue=values["SCDS_QUEUE"],
        trust=trust,
        password=values["SCDS_PASSWORD"],
        compression=int(values.get("SCDS_COMPRESSION", config.SWIM_COMPRESSION_LEVEL)),
    )


def connect(settings: Settings, deliver: Deliver) -> tuple[Any, Any]:
    """Open the broker connection and start receiving the queue's messages.

    The server's certificate is always verified, against ``settings.trust`` and
    against the host name. Once made, the connection is retried for ever.

    Args:
        settings: Where and how to connect.
        deliver: Called with the arrival time, body and topic of every
            message, on the client's own thread, so it must return quickly.

    Returns:
        The messaging service and the receiver; terminate the receiver and
        disconnect the service to stop.
    """
    # pylint: disable=import-outside-toplevel,import-error
    from solace.messaging.config.transport_security_strategy import TLS  # noqa: PLC0415
    from solace.messaging.messaging_service import (  # noqa: PLC0415
        MessagingService,
        RetryStrategy,
    )
    from solace.messaging.receiver.message_receiver import MessageHandler  # noqa: PLC0415
    from solace.messaging.resources.queue import Queue  # noqa: PLC0415

    class Handler(MessageHandler):  # pylint: disable=too-few-public-methods
        """Hand every message's body to ``deliver``."""

        def on_message(self, message: Any) -> None:
            """Receive one message."""
            payload = message.get_payload_as_bytes()
            if payload:
                deliver(time.time(), bytes(payload), message.get_destination_name() or "")

    # Solace's client would otherwise name itself after this computer and describe itself
    # with the login name of whoever runs it. The broker needs neither.
    properties: dict[str, Any] = {
        "solace.messaging.transport.host": settings.host,
        "solace.messaging.service.vpn-name": settings.vpn,
        "solace.messaging.authentication.basic.username": settings.username,
        "solace.messaging.authentication.basic.password": settings.password,
        "solace.messaging.client.name": f"tais-recorder-{secrets.token_hex(6)}",
        "solace.messaging.client.application-description": "TAIS recorder",
    }
    if settings.compression:
        properties["solace.messaging.transport.compression-level"] = settings.compression
    verified = TLS.create().with_certificate_validation(
        ignore_expiration=False,
        validate_server_name=True,
        trust_store_file_path=str(settings.trust),
    )
    service = (
        MessagingService.builder()
        .from_properties(properties)
        .with_transport_security_strategy(verified)
        .with_reconnection_retry_strategy(RetryStrategy.forever_retry(_RETRY_MS))
        .build()
    )
    service.connect()
    try:
        receiver = (
            service.create_persistent_message_receiver_builder()
            .with_message_auto_acknowledgement()
            .build(Queue.durable_non_exclusive_queue(settings.queue))
        )
        receiver.start()
        receiver.receive_async(Handler())
    except Exception:
        service.disconnect()
        raise
    return service, receiver


def _drain(
    inbox: queue.Queue[tuple[float, bytes, str]],
    sink: Sink,
    stop: threading.Event,
    failed: threading.Event,
) -> None:
    """Parse and write queued messages until told to stop and the queue is empty.

    A message that cannot be handled is logged, counted as ``failed`` and
    skipped. A file that cannot be written (a full disk, a missing folder)
    ends the run: ``failed`` and ``stop`` are set, so the recorder stops with
    an error instead of dropping everything for the rest of its hours.
    """
    while not (stop.is_set() and inbox.empty()):
        try:
            item = inbox.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            sink.handle(*item)
        except OSError:
            log.exception("cannot write the recording; stopping")
            failed.set()
            stop.set()
            return
        except Exception:  # noqa: BLE001  pylint: disable=broad-exception-caught
            # The log sits beside the recording, so an error that every message hits is
            # traced only the first few times; the failed count keeps the rest.
            if sink.fail() <= _TRACED_FAILURES:
                log.exception("could not handle a message; skipped")


def _progress(sink: Sink) -> tuple[dict[str, int], str]:
    """Snapshot the sink's counts and describe them in one line."""
    status = sink.status()
    counts: Counter[str] = Counter(status["counts"])
    ours = counts["facility_messages"]
    line = (
        f"{counts['messages']} messages ({counts['bytes'] / 1e9:.2f} GB), {ours} from "
        f"{sink.facility}; kept {sum(n for key, n in counts.items() if key.startswith('kept_'))} "
        f"records over the city, "
        f"{counts['kept_tracked_no_transponder'] + counts['kept_untracked_no_transponder']} "
        f"with no transponder; lag {status['lag_seconds']} s; dropped {counts['dropped']}; "
        f"failed {counts['failed']}"
    )
    if counts["messages"] and not ours:
        seen = ", ".join(list(status["track_messages_by_facility"])[:12]) or "none"
        line += f". Nothing from {sink.facility} yet; facilities seen: {seen}"
    return counts, line


def _connect_patiently(
    settings: Settings, deliver: Deliver, stop: threading.Event
) -> tuple[Any, Any]:
    """Connect, trying again for a while if the broker does not answer.

    A refused sign-in is not tried again, because repeating it could lock the
    account.

    Args:
        settings: Where and how to connect.
        deliver: Passed to :func:`connect`.
        stop: Set to give up between attempts.

    Returns:
        The messaging service and the receiver.

    Raises:
        UnreachableError: If the broker never answers.
        ConnectionError: If the sign-in is refused, Solace's client is not
            installed, or ``stop`` is set first.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return connect(settings, deliver)
        except ImportError as exc:
            raise ConnectionError(
                "Solace's client is missing: pip install solace-pubsubplus"
            ) from exc
        except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
            # Solace's own error classes exist only once its client is installed.
            name = type(exc).__name__
            if name in _REFUSED:
                raise ConnectionError(f"{_REFUSED_HINT} ({name}: {exc})") from exc
            if attempt >= config.SWIM_CONNECT_ATTEMPTS:
                raise UnreachableError(
                    f"could not connect in {attempt} attempts: {name}: {exc}"
                ) from exc
            log.warning(
                "no connection yet (%s); attempt %d of %d, trying again in %.0f s",
                name,
                attempt,
                config.SWIM_CONNECT_ATTEMPTS,
                config.SWIM_CONNECT_WAIT_S,
            )
            if stop.wait(config.SWIM_CONNECT_WAIT_S):
                raise ConnectionError("stopped before a connection was made") from exc


def _shut_down(
    closers: tuple[Callable[[], Any], ...],
    worker: threading.Thread,
    inbox: queue.Queue[tuple[float, bytes, str]],
    sink: Sink,
) -> None:
    """Close the connection, give the writer 30 seconds to finish, and close the sink."""
    for close in closers:
        try:
            close()
        except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
            log.warning("while disconnecting: %s", exc)
    worker.join(timeout=30)
    if worker.is_alive():
        log.warning("gave up on %d messages still waiting to be written", inbox.qsize())
    # After a full disk, closing the file fails again as it writes out what it still holds.
    for finish in (sink.close, sink.write_status):
        try:
            finish()
        except OSError as exc:
            log.error("while closing the recording: %s", exc)


def record(arguments: argparse.Namespace) -> int:
    """Record the facility's records over the city until stopped.

    Stops on Ctrl-C or a termination signal, after ``--hours``, after
    ``--max-gb`` has been received, if the broker ends the subscription, or
    if the recording cannot be written (then with exit code 1).
    A first connection that gets no answer is tried again for a while.

    Args:
        arguments: Parsed command line.

    Returns:
        Process exit code.

    Raises:
        ConnectionError: If the broker cannot be reached or refuses the
            sign-in, or Solace's client is not installed.
    """
    settings = settings_from(load_env(arguments.env), arguments.trust)
    sink = Sink(arguments.out)
    inbox: queue.Queue[tuple[float, bytes, str]] = queue.Queue(maxsize=config.SWIM_QUEUE_DEPTH)
    stop = threading.Event()
    failed = threading.Event()

    def deliver(received: float, payload: bytes, topic: str) -> None:
        try:
            inbox.put_nowait((received, payload, topic))
        except queue.Full:
            sink.drop()

    def halt(*_: object) -> None:
        log.info("stopping")
        stop.set()

    # Before connecting, so that Ctrl-C during a slow connection still stops cleanly.
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, halt)
    log.info("connecting to %s as %s, queue %s", settings.host, settings.username, settings.queue)
    service, receiver = _connect_patiently(settings, deliver, stop)
    worker = threading.Thread(target=_drain, args=(inbox, sink, stop, failed), daemon=True)
    worker.start()
    log.info("connected; writing to %s", arguments.out)
    sink.write_status()
    deadline = time.time() + arguments.hours * 3600.0
    code = 0
    try:
        while not stop.wait(config.SWIM_STATUS_S):
            try:
                sink.write_status()
            except OSError:
                log.exception("cannot write the recording; stopping")
                failed.set()
                break
            counts, line = _progress(sink)
            log.info("%s", line)
            ended = "the recorder stopped writing" if not worker.is_alive() else None
            if ended is None and receiver.is_terminated():
                ended = "the broker ended the subscription"
            if ended is not None:
                log.error("%s", ended)
                code = 1
                break
            if time.time() >= deadline or counts["bytes"] >= arguments.max_gb * 1e9:
                log.info("stopping: time or data limit reached")
                break
    finally:
        stop.set()
        _shut_down((receiver.terminate, service.disconnect), worker, inbox, sink)
    code = 1 if failed.is_set() else code
    print(f"swim: wrote {arguments.out}")
    return code


# --- trusted certificates --------------------------------------------------------


def default_bundle() -> Path:
    """Find this machine's file of trusted root certificates.

    Returns:
        The file OpenSSL uses by default.

    Raises:
        FileNotFoundError: If there is none; pass one with ``--bundle``.
    """
    found = ssl.get_default_verify_paths().cafile
    if not found or not Path(found).is_file():
        raise FileNotFoundError("no default certificate bundle; pass one with --bundle")
    return Path(found)


def subject_hash(pem: str) -> str:
    """Name OpenSSL looks a certificate up by, from the ``openssl`` program."""
    done = subprocess.run(
        ["openssl", "x509", "-noout", "-subject_hash"],
        input=pem,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def build_trust(bundle: Path, target: Path, hasher: Callable[[str], str] | None = None) -> int:
    """Split a certificate bundle into one file per certificate.

    Solace's client takes a directory, not a bundle file. Each certificate is
    written under the name OpenSSL looks it up by (``<hash>.<n>``), which works
    whether the client opens every file or looks certificates up by name.

    Args:
        bundle: File of concatenated PEM certificates.
        target: Directory to write to; created if missing.
        hasher: Returns the lookup name of one PEM certificate;
            :func:`subject_hash` if None.

    Returns:
        Number of certificates written.
    """
    target.mkdir(parents=True, exist_ok=True)
    used: Counter[str] = Counter()
    for pem in _PEM.findall(bundle.read_text(encoding="utf-8", errors="replace")):
        name = (hasher or subject_hash)(pem)
        (target / f"{name}.{used[name]}").write_text(pem + "\n", encoding="utf-8")
        used[name] += 1
    return sum(used.values())
