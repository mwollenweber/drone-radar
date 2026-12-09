"""Record the FAA's terminal radar tracks over New Orleans and test them against logged flights.

The FAA publishes what each approach-control radar system is tracking through
its SWIM Cloud Distribution Service (SCDS): the TAIS service of the STDDS
product, free, live, with a new position for each target about every five
seconds. New Orleans approach control (``MSY``) is one of the facilities. An
NOPD drone carries no transponder, so it could be in that feed only as a
record with no beacon code. Whether the feed carries such records, and whether
the airport's radar forms them on a 2 kg drone 6 to 32 km away, is not known.
This module is the trial that finds out.

Each step is a subcommand of ``python -m droneradar.swim``:

``trust``
    Build the certificate directory the connection is verified against.
``record``
    Connect, keep every record from the facility that lies over the city, and
    write them to hourly files, with counts and samples of the raw messages.
``summary``
    Count what was recorded, by kind.
``match``
    Compare the records with no transponder against the logged flights: how
    often one lies at a flight's path while it is airborne, against the same
    path in the hour around the flight.

The feed itself is read by :mod:`droneradar.tais`. Neither module imports
anything beyond the standard library and :mod:`droneradar.config`, so the
trial needs nothing installed but Solace's Python client
(``solace-pubsubplus``), and that only to record.

Two limits. The logged flights are the only labels, and NOPD posts them late,
so ``match`` can only be run once the flights of the recorded days appear. And
a record with no logged flight is not noise: it may be an aircraft the log
does not list.
"""

from __future__ import annotations

import argparse
import bisect
import json
import logging
import math
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from droneradar import config, tais
from droneradar.tais import LABELS, Row, blank, iso, label, read_rows

SUMMARY_FILE = "summary.json"
MATCH_FILE = "match.json"
LOG_FILE = "record.log"

_LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"

_EARTH_M = 6_371_000.0
_TIMEOUT_S = 60
_PAGE = 2000
_SEGMENT_GAP_S = 120.0

Path2D = list[tuple[float, float]]
Span = tuple[float, float]
GetJson = Callable[[str, dict[str, Any]], dict[str, Any]]


# --- what was recorded -----------------------------------------------------------


def detected(row: Row) -> bool:
    """Whether the radar saw the target on this update of its track.

    The feed marks every update ``active``, ``coasting`` or ``drop``. Only an
    active one is a detection. A coasting update repeats the last position
    while the tracker waits for the target to come back, and a drop ends the
    track. A row with no status is taken as a detection.
    """
    return row["track"].get("status", "active") == "active"


def speed_kt(row: Row) -> float | None:
    """Ground speed of a row in knots, from its velocity components."""
    try:
        return math.hypot(float(row["track"]["vx"]), float(row["track"]["vy"]))
    except (KeyError, ValueError):
        return None


def segments(rows: Iterable[Row]) -> list[dict[str, Any]]:
    """Group tracked rows into runs of one track number.

    Args:
        rows: Rows in time order.

    Returns:
        One entry per run (a new run starts after a gap of two minutes), with
        its track number, start, length, number of positions, median speed and
        first position; longest first.
    """
    runs: dict[str, list[Row]] = {}
    done: list[list[Row]] = []
    for row in rows:
        key = row["track"].get("trackNum", "")
        run = runs.get(key)
        if run is not None and row["t"] - run[-1]["t"] > _SEGMENT_GAP_S:
            done.append(run)
            run = None
        if run is None:
            run = runs[key] = []
        run.append(row)
    done.extend(runs.values())
    out = []
    for run in done:
        speeds = [speed for speed in map(speed_kt, run) if speed is not None]
        out.append(
            {
                "track": run[0]["track"].get("trackNum", ""),
                "start_utc": iso(run[0]["t"]),
                "seconds": round(run[-1]["t"] - run[0]["t"]),
                "positions": len(run),
                "median_speed_kt": round(statistics.median(speeds), 1) if speeds else None,
                "lat": run[0]["lat"],
                "lon": run[0]["lon"],
            }
        )
    return sorted(out, key=lambda item: -item["positions"])


def summarise(rows: Iterable[Row]) -> dict[str, Any]:
    """Count the recorded rows by kind.

    Args:
        rows: Recorded rows.

    Returns:
        The time span and the rows by label. For rows with no transponder:
        how many there are and by track status, how many of them are
        detections (see :func:`detected`), and for the detections the count by
        hour, the speeds, the share that still report an altitude, and the
        longest runs of tracked ones.
    """
    ordered = sorted(rows, key=lambda row: row["t"])
    updates = [row for row in ordered if not row["coop"]]
    quiet = [row for row in updates if detected(row)]
    speeds = [speed for speed in map(speed_kt, quiet) if speed is not None]
    hours = Counter(time.strftime("%Y-%m-%dT%H", time.gmtime(row["t"])) for row in quiet)
    return {
        "rows": len(ordered),
        "first_utc": iso(ordered[0]["t"]) if ordered else None,
        "last_utc": iso(ordered[-1]["t"]) if ordered else None,
        "by_label": dict(Counter(label(row) for row in ordered)),
        "no_transponder": {
            "rows": len(updates),
            "by_status": dict(Counter(row["track"].get("status", "") for row in updates)),
            "detections": len(quiet),
            "by_hour_utc": dict(sorted(hours.items())),
            "median_speed_kt": round(statistics.median(speeds), 1) if speeds else None,
            "share_under_40_kt": round(sum(speed < 40 for speed in speeds) / len(speeds), 3)
            if speeds
            else None,
            "share_with_altitude": round(
                sum(not blank(row["track"].get("reportedAltitude")) for row in quiet) / len(quiet),
                3,
            )
            if quiet
            else None,
            "longest_tracked_runs": segments(row for row in quiet if row["tracked"])[:50],
        },
    }


def _recorded(out: Path) -> list[Row]:
    """Read the recording, and say what to do next if it holds no records yet."""
    rows = list(read_rows(out))
    if rows:
        return rows
    if (out / tais.STATUS_FILE).is_file():
        print(
            f"swim: no records over the city yet in {out}; "
            f"{out / tais.STATUS_FILE} shows what is arriving"
        )
    else:
        print(f"swim: nothing recorded yet in {out}; run the record step first")
    return rows


def run_summary(arguments: argparse.Namespace) -> int:
    """Print and save the counts of what was recorded."""
    rows = _recorded(arguments.out)
    if not rows:
        return 1
    result = summarise(rows)
    (arguments.out / SUMMARY_FILE).write_text(json.dumps(result, indent=2) + "\n", "utf-8")
    quiet = result["no_transponder"]
    print(f"{result['rows']} records, {result['first_utc']} to {result['last_utc']}")
    for name in LABELS:
        print(f"  {name}: {result['by_label'].get(name, 0)}")
    print(
        f"no transponder: {quiet['detections']} detections in {quiet['rows']} track updates, "
        f"median speed {quiet['median_speed_kt']} kt, "
        f"{quiet['share_under_40_kt']} under 40 kt, "
        f"{quiet['share_with_altitude']} with an altitude"
    )
    print(f"swim: wrote {arguments.out / SUMMARY_FILE}")
    return 0


# --- comparing with logged flights -----------------------------------------------


@dataclass(frozen=True)
class Flight:
    """One logged flight.

    Attributes:
        flight_id: Identifier in the flight layer.
        takeoff: Takeoff, Unix seconds.
        landing: Landing, Unix seconds.
        paths: The logged path as lists of ``(lat, lon)``.
    """

    flight_id: str
    takeoff: float
    landing: float
    paths: list[Path2D] = field(default_factory=list)


class LayerError(Exception):
    """The flight layer answered a query with an error."""


def get_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    """Fetch one JSON document from the flight layer."""
    query = urllib.parse.urlencode({**params, "f": "json"})
    with urllib.request.urlopen(f"{url}?{query}", timeout=_TIMEOUT_S) as response:  # noqa: S310
        body = json.load(response)
    if "error" in body:
        raise LayerError(f"flight layer error: {body['error']}")
    return body


def _features(get: GetJson, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield every feature a flight-layer query matches, a page at a time."""
    sent = 0
    more = True
    while more:
        body = get(
            f"{config.ARCGIS_LAYER_URL}/query",
            {**params, "resultOffset": sent, "resultRecordCount": _PAGE},
        )
        page = body.get("features", [])
        yield from page
        sent += len(page)
        more = bool(page) and bool(body.get("exceededTransferLimit"))


def fetch_index(get: GetJson = get_json) -> list[dict[str, Any]]:
    """Download the identifier and times of every finished flight on the layer.

    Args:
        get: Fetches one query; replaced in tests.

    Returns:
        One dictionary per flight with ``ObjectId``, ``flight_id``, and
        ``takeoff`` and ``landing`` in Unix milliseconds, in takeoff order.
    """
    query = {
        "where": "1=1",
        "outFields": "ObjectId,flight_id,takeoff,landing",
        "returnGeometry": "false",
        "orderByFields": "takeoff ASC,ObjectId ASC",
    }
    found = (feature["attributes"] for feature in _features(get, query))
    return [flight for flight in found if flight.get("takeoff") and flight.get("landing")]


def fetch_paths(object_id: int, get: GetJson = get_json) -> list[Path2D]:
    """Download one flight's path.

    Args:
        object_id: The flight's ``ObjectId``.
        get: Fetches one query; replaced in tests.

    Returns:
        The path's parts as lists of ``(lat, lon)``.
    """
    body = get(
        f"{config.ARCGIS_LAYER_URL}/query",
        {
            "objectIds": object_id,
            "outFields": "ObjectId",
            "returnGeometry": "true",
            "outSR": 4326,
        },
    )
    parts = (body.get("features") or [{}])[0].get("geometry", {}).get("paths", [])
    return [[(lat, lon) for lon, lat, *_ in part] for part in parts]


def _offset_m(lat0: float, lon0: float, lat: float, lon: float) -> tuple[float, float]:
    """East and north offset of a point from an origin, in metres."""
    east = math.radians(lon - lon0) * math.cos(math.radians(lat0)) * _EARTH_M
    return east, math.radians(lat - lat0) * _EARTH_M


def thin(path: Path2D, step_m: float = config.SWIM_PATH_STEP_M) -> Path2D:
    """Drop path vertices that are closer than ``step_m`` to the last one kept."""
    kept = path[:1]
    for point in path[1:-1]:
        if math.hypot(*_offset_m(*kept[-1], *point)) >= step_m:
            kept.append(point)
    return kept + path[-1:] if len(path) > 1 else kept


def distance_m(lat: float, lon: float, path: Path2D) -> float:
    """Shortest distance from a point to a path, in metres.

    Args:
        lat: Latitude of the point.
        lon: Longitude of the point.
        path: Path vertices as ``(lat, lon)``.

    Returns:
        The distance to the nearest point on any segment; infinity for an
        empty path.
    """
    local = [_offset_m(lat, lon, *vertex) for vertex in path]
    if len(local) == 1:
        return math.hypot(*local[0])
    best = math.inf
    for (x0, y0), (x1, y1) in zip(local, local[1:], strict=False):
        dx, dy = x1 - x0, y1 - y0
        length = dx * dx + dy * dy
        along = 0.0 if length == 0.0 else min(1.0, max(0.0, -(x0 * dx + y0 * dy) / length))
        best = min(best, math.hypot(x0 + along * dx, y0 + along * dy))
    return best


def subtract(spans: list[Span], cuts: Iterable[Span]) -> list[Span]:
    """Remove every cut from a list of time spans."""
    for low, high in cuts:
        spans = [
            piece
            for start, end in spans
            for piece in ((start, min(end, low)), (max(start, high), end))
            if piece[1] > piece[0]
        ]
    return spans


def overlap(spans: list[Span], cover: list[Span]) -> list[Span]:
    """Parts of the spans that lie inside a list of disjoint covering spans."""
    return [
        (max(start, low), min(end, high))
        for start, end in spans
        for low, high in cover
        if min(end, high) > max(start, low)
    ]


def coverage(out: Path, fallback: Span) -> list[Span]:
    """Work out when the recorder was receiving the facility's messages.

    The recorder appends a line to its coverage file about once a minute.
    The time between two lines counts as covered if they are close together
    and messages from the facility arrived between them, so a sleeping
    computer or a dropped connection is not mistaken for an empty sky.

    Args:
        out: Directory the recorder wrote to.
        fallback: Span to use if there is no coverage file.

    Returns:
        The covered spans, in order and disjoint.
    """
    path = out / tais.COVERAGE_FILE
    if not path.is_file():
        return [fallback]
    beats = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            beat = json.loads(line)
            beats.append((float(beat["t"]), int(beat["facility_messages"])))
        except (ValueError, KeyError, TypeError):
            continue
    spans: list[Span] = []
    for (start, before), (end, after) in zip(beats, beats[1:], strict=False):
        if end - start > 3 * config.SWIM_STATUS_S or after <= before:
            continue
        if spans and spans[-1][1] == start:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return spans


def periods(
    flight: Flight, others: Iterable[Span], covered: list[Span]
) -> tuple[list[Span], list[Span]]:
    """Work out when a flight was airborne and when its control hour runs.

    Args:
        flight: The flight.
        others: Takeoff and landing of every other logged flight.
        covered: When the recorder was receiving; nothing outside counts.

    Returns:
        The airborne spans and the control spans. Control is the hour before
        takeoff and the hour after landing, less the minutes straight after
        landing and less any time another logged flight was airborne or had
        just landed.
    """
    reach = config.CONTROL_MINUTES * 60.0
    settle = config.CLUSTER_WINDOW_MIN * 60.0
    control = [(flight.takeoff - reach, flight.takeoff), (flight.landing, flight.landing + reach)]
    busy = [(flight.takeoff, flight.landing + settle)]
    busy += [(start, end + settle) for start, end in others]
    return (
        overlap([(flight.takeoff, flight.landing)], covered),
        overlap(subtract(control, busy), covered),
    )


def _near(rows: list[Row], times: list[float], spans: list[Span], paths: list[Path2D]) -> set[int]:
    """Positions in ``rows`` of the rows in the spans and within the match radius of the paths."""
    lats = [lat for part in paths for lat, _ in part]
    lons = [lon for part in paths for _, lon in part]
    if not lats:
        return set()
    pad_lat = math.degrees(config.BACKTEST_MATCH_M / _EARTH_M)
    pad_lon = pad_lat / math.cos(math.radians(max(map(abs, lats))))
    box = (min(lats) - pad_lat, min(lons) - pad_lon, max(lats) + pad_lat, max(lons) + pad_lon)
    found = set()
    for low, high in spans:
        for index in range(bisect.bisect_left(times, low), bisect.bisect_right(times, high)):
            row = rows[index]
            if not tais.in_box(row["lat"], row["lon"], box):
                continue
            if min(distance_m(row["lat"], row["lon"], part) for part in paths) <= (
                config.BACKTEST_MATCH_M
            ):
                found.add(index)
    return found


def _minutes(spans: Iterable[Span]) -> float:
    """Length of the union of some spans, in minutes, counting overlaps once."""
    total, reach = 0.0, -math.inf
    for start, end in sorted(spans):
        if end > reach:
            total += end - max(start, reach)
            reach = end
    return total / 60.0


def _rate(item: dict[str, Any], when: str) -> float:
    """Records per minute in the ``during`` or ``control`` period of a table row."""
    minutes = item[f"minutes_{when}"]
    return item[f"records_{when}"] / minutes if minutes else 0.0


def match(
    rows: Iterable[Row], flights: list[Flight], others: list[Span], covered: list[Span]
) -> dict[str, Any]:
    """Compare records with no transponder against logged flights.

    Args:
        rows: Recorded rows of any kind. Only detections with no transponder
            count (see :func:`detected`).
        flights: Logged flights that overlap the recording, with paths.
        others: Takeoff and landing of every logged flight, used to keep the
            control hour clear of them.
        covered: When the recorder was receiving.

    Returns:
        Per flight and pooled: minutes airborne and in the control hour, the
        records at the path in each, and the rate per minute. The pooled
        figures count a minute or a record that two overlapping flights share
        once. A flight "has
        more" when its airborne rate exceeds its control rate, "fewer" when
        it is below; the two would be about equal in number if the records
        had nothing to do with the flights.
    """
    quiet = sorted(
        (row for row in rows if not row["coop"] and detected(row)), key=lambda row: row["t"]
    )
    times = [row["t"] for row in quiet]
    table = []
    # What each flight matched, so that the pooled figures count a record or a minute shared
    # by two flights that overlap only once.
    shared: list[tuple[list[Span], list[Span], set[int], set[int]]] = []
    for flight in flights:
        rest = [span for span in others if span != (flight.takeoff, flight.landing)]
        during, control = periods(flight, rest, covered)
        paths = [thin(part) for part in flight.paths if part]
        near_during = _near(quiet, times, during, paths)
        near_control = _near(quiet, times, control, paths)
        table.append(
            {
                "flight_id": flight.flight_id,
                "takeoff_utc": iso(flight.takeoff),
                "minutes_during": round(_minutes(during), 2),
                "minutes_control": round(_minutes(control), 2),
                "records_during": len(near_during),
                "records_control": len(near_control),
            }
        )
        shared.append((during, control, near_during, near_control))
    chosen = [
        index
        for index, item in enumerate(table)
        if item["minutes_during"] > 0 and item["minutes_control"] > 0
    ]
    usable = [table[index] for index in chosen]
    pooled = {
        "minutes_during": round(_minutes(span for i in chosen for span in shared[i][0]), 2),
        "minutes_control": round(_minutes(span for i in chosen for span in shared[i][1]), 2),
        "records_during": len(set().union(*(shared[i][2] for i in chosen))),
        "records_control": len(set().union(*(shared[i][3] for i in chosen))),
    }
    return {
        "records_with_no_transponder": len(quiet),
        "match_radius_m": config.BACKTEST_MATCH_M,
        "hours_covered": round(sum(end - start for start, end in covered) / 3600.0, 2),
        "flights_logged_in_recording": len(flights),
        "flights_usable": len(usable),
        "pooled": pooled,
        "rate_per_minute_during": round(_rate(pooled, "during"), 4),
        "rate_per_minute_control": round(_rate(pooled, "control"), 4),
        "flights_with_more_during": sum(
            _rate(item, "during") > _rate(item, "control") for item in usable
        ),
        "flights_with_fewer_during": sum(
            _rate(item, "during") < _rate(item, "control") for item in usable
        ),
        "flights": table,
    }


def run_match(arguments: argparse.Namespace, get: GetJson = get_json) -> int:
    """Fetch the logged flights of the recorded period and compare.

    Args:
        arguments: Parsed command line.
        get: Fetches one flight-layer query; replaced in tests.

    Returns:
        Process exit code.
    """
    rows = _recorded(arguments.out)
    if not rows:
        return 1
    covered = coverage(
        arguments.out, (min(row["t"] for row in rows), max(row["t"] for row in rows))
    )
    if not covered:
        print("swim: the recorder has not yet run long enough to compare")
        return 1
    first, last = covered[0][0], covered[-1][1]
    index = fetch_index(get)
    others = [(item["takeoff"] / 1000.0, item["landing"] / 1000.0) for item in index]
    flights = [
        Flight(
            str(item["flight_id"]),
            item["takeoff"] / 1000.0,
            item["landing"] / 1000.0,
            fetch_paths(item["ObjectId"], get),
        )
        for item in index
        if item["takeoff"] / 1000.0 < last and item["landing"] / 1000.0 > first
    ]
    result = {"recorded_utc": [iso(first), iso(last)], **match(rows, flights, others, covered)}
    (arguments.out / MATCH_FILE).write_text(json.dumps(result, indent=2) + "\n", "utf-8")
    print(
        f"recorded {result['recorded_utc'][0]} to {result['recorded_utc'][1]}, "
        f"{result['hours_covered']} hours covered; "
        f"{result['flights_logged_in_recording']} logged flights in it, "
        f"{result['flights_usable']} usable"
    )
    print(
        f"records with no transponder within {config.BACKTEST_MATCH_M:.0f} m of the path, "
        f"per minute: {result['rate_per_minute_during']} while airborne, "
        f"{result['rate_per_minute_control']} in the control hour"
    )
    print(
        f"flights with more while airborne: {result['flights_with_more_during']}; "
        f"with fewer: {result['flights_with_fewer_during']}"
    )
    if not flights:
        print("no flight of the recorded period is posted yet; run this again when they are")
    print(f"swim: wrote {arguments.out / MATCH_FILE}")
    return 0


# --- command line ----------------------------------------------------------------


def run_trust(arguments: argparse.Namespace) -> int:
    """Build the directory of trusted root certificates."""
    bundle = arguments.bundle or tais.default_bundle()
    count = tais.build_trust(bundle, arguments.trust)
    print(f"swim: wrote {count} certificates from {bundle} to {arguments.trust}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser.

    Returns:
        Parser with one subcommand per step.
    """
    summary = (__doc__ or "").strip().splitlines()[0]
    parser = argparse.ArgumentParser(prog="python -m droneradar.swim", description=summary)
    parser.add_argument("--out", type=Path, default=Path("tais"), help="recording directory")
    parser.add_argument("--trust", type=Path, default=Path("trust"), help="certificate directory")
    sub = parser.add_subparsers(dest="step", required=True)
    trust = sub.add_parser("trust", help="build the certificate directory")
    trust.add_argument("--bundle", type=Path, default=None, help="file of PEM root certificates")
    trust.set_defaults(run=run_trust)
    rec = sub.add_parser("record", help="record the facility's tracks over the city")
    rec.add_argument("--env", type=Path, default=Path("scds.env"), help="connection details")
    rec.add_argument("--hours", type=float, default=48.0, help="stop after this long")
    rec.add_argument(
        "--max-gb", type=float, default=config.SWIM_MAX_GB, help="stop after this much data"
    )
    rec.set_defaults(run=tais.record)
    sub.add_parser("summary", help="count what was recorded").set_defaults(run=run_summary)
    sub.add_parser("match", help="compare with logged flights").set_defaults(run=run_match)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one step.

    Args:
        argv: Command line, without the program name; ``sys.argv`` if None.

    Returns:
        Process exit code: 2 for a mistake that running again will not fix
        (missing settings, a refused sign-in), 3 if the broker never answered,
        which a service manager may try again.
    """
    arguments = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT)
    keep = None
    if arguments.step == "record":
        # A run lasts days; its progress lines are worth having after the window is closed.
        arguments.out.mkdir(parents=True, exist_ok=True)
        keep = logging.FileHandler(arguments.out / LOG_FILE, encoding="utf-8")
        keep.setFormatter(logging.Formatter(_LOG_FORMAT))
        logging.getLogger().addHandler(keep)
    try:
        return int(arguments.run(arguments))
    # First, because it is itself an OSError: a broker that never answered is worth trying again.
    except tais.UnreachableError as exc:
        print(f"swim: {exc}", file=sys.stderr)
        return 3
    # OSError covers a missing file, a refused connection and the flight layer's network and
    # HTTP errors; CalledProcessError is openssl failing while the certificates are built.
    except (ValueError, OSError, LayerError, subprocess.CalledProcessError) as exc:
        print(f"swim: {exc}", file=sys.stderr)
        return 2
    finally:
        if keep is not None:
            logging.getLogger().removeHandler(keep)
            keep.close()


if __name__ == "__main__":
    sys.exit(main())
