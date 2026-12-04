"""Run the trial's whole pipeline on a made-up recording, without the FAA.

A recording is invented around the latest flight on the city's flight layer:
ordinary traffic throughout, a target with no transponder that follows the
flight's logged path while it was airborne, and a stray one near the start of
the path twice an hour. The recorder's own writer stores it in a temporary
folder, and the summary and the comparison are run on it. The comparison
should find far more records at the path while airborne than in the control
hour.

Nothing here touches the FAA's service. The city's flight layer is read,
which needs the network.

Usage: python dry_run.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

from droneradar import config, swim, tais

_STEP_S = 5
_PAD_S = 2 * 3600.0
_OTHER_MESSAGES = 20
_BEAT_S = 60.0


def _record(moment: float, lat: float, lon: float, track: str, code: str) -> str:
    """Write one record of a track message."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))
    return (
        f"<record><track><trackNum>{track}</trackNum><mrtTime>{stamp}</mrtTime>"
        f"<lat>{lat}</lat><lon>{lon}</lon><vx>8</vx><vy>6</vy>"
        f"<reportedBeaconCode>{code}</reportedBeaconCode></track></record>"
    )


def _message(facility: str, records: list[str]) -> bytes:
    """Write one track message from a facility."""
    return (
        '<ns2:TATrackAndFlightPlan xmlns:ns2="urn:example">'
        f"<src>{facility}</src>{''.join(records)}</ns2:TATrackAndFlightPlan>"
    ).encode()


def build(out: Path) -> tuple[str, float]:
    """Write the made-up recording.

    Args:
        out: Directory to record into.

    Returns:
        The identifier of the flight it was built around, and how many
        messages a second the writer handled.

    Raises:
        RuntimeError: If the layer has no finished flight, or the latest one
            has no path.
    """
    index = swim.fetch_index()
    if not index:
        raise RuntimeError("the flight layer has no finished flight to build around")
    flight = index[-1]
    takeoff, landing = flight["takeoff"] / 1000.0, flight["landing"] / 1000.0
    path = [point for part in swim.fetch_paths(flight["ObjectId"]) for point in part]
    if not path:
        raise RuntimeError("the latest flight on the layer has no path")
    elsewhere = _message("I90", [_record(0.0, 29.99, -90.0, "9", "1234")] * 40)
    sink = tais.Sink(out)
    handled = 0
    started = time.perf_counter()
    moment = takeoff - _PAD_S
    while moment < landing + _PAD_S:
        records = [_record(moment, 29.99, -90.0, "9", "1234")]
        if takeoff <= moment <= landing and int(moment) % 60 < 20:
            share = (moment - takeoff) / (landing - takeoff)
            records.append(_record(moment, *path[int(share * (len(path) - 1))], "55", "0000"))
        if int(moment) % 1800 < _STEP_S:
            records.append(_record(moment, *path[0], "77", "0000"))
        sink.handle(moment, _message(config.SWIM_FACILITY, records), "dry-run")
        for _ in range(_OTHER_MESSAGES):
            sink.handle(moment, elsewhere, "dry-run")
        handled += 1 + _OTHER_MESSAGES
        moment += _STEP_S
    rate = handled / (time.perf_counter() - started)
    sink.close()
    # The recorder notes once a minute that it is receiving; here the made-up clock does.
    beats = int((landing - takeoff + 2 * _PAD_S) // _BEAT_S) + 1
    with (out / tais.COVERAGE_FILE).open("w", encoding="utf-8") as handle:
        for beat in range(beats):
            noted = {"t": takeoff - _PAD_S + beat * _BEAT_S, "facility_messages": beat * 12}
            handle.write(json.dumps(noted) + "\n")
    return str(flight["flight_id"]), rate


def main() -> int:
    """Build the recording, run the summary and the comparison, and judge the result.

    Returns:
        Process exit code: 0 if the comparison found more records at the
        flight's path while it was airborne than in its control hour.
    """
    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch) / "tais"
        flight_id, rate = build(out)
        print(f"made-up recording around flight {flight_id}; {rate:,.0f} messages a second")
        if swim.main(["--out", str(out), "summary"]) or swim.main(["--out", str(out), "match"]):
            return 1
        result = json.loads((out / swim.MATCH_FILE).read_text(encoding="utf-8"))
    ours = next(item for item in result["flights"] if item["flight_id"] == flight_id)
    good = ours["records_during"] > 10 * max(ours["records_control"], 1)
    print(
        f"{'ok' if good else 'FAILED'}: {ours['records_during']} records at the path while "
        f"airborne, {ours['records_control']} in the control hour"
    )
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
