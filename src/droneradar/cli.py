"""Command line entry point: one subcommand per pipeline step."""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from pathlib import Path

from droneradar import (
    blades,
    config,
    detect,
    envelope,
    extract,
    flights,
    model,
    monitor,
    plots,
    polar,
    radar,
    replay,
    slow,
    unlogged,
    verify,
)

log = logging.getLogger(__name__)

EXPERIMENT_STEPS = ("verify", "flights", "radar", "extract", "analyze", "plots")


def _steps() -> dict[str, tuple[str, Callable[[Path, Path], None]]]:
    """Map each subcommand to its help text and implementation."""
    return {
        "verify": (
            "check the data-source assumptions and stop if one fails",
            verify.run,
        ),
        "extract": (
            "sample gates under each path and screen for precipitation",
            lambda data, results: extract.run(data),
        ),
        "analyze": (
            "score hits and controls, run the permutation tests, write tables",
            detect.run,
        ),
        "plots": (
            "draw the report figures from the result tables",
            plots.run,
        ),
        "envelope": (
            "measure speed and reach from every logged path and record the flight bounds",
            envelope.run,
        ),
        "sensitivity": (
            "inject synthetic targets along flight paths to measure what could be detected",
            model.run_sensitivity,
        ),
        "model": (
            "train the detector on all flights, test it on held-out days, calibrate the monitor",
            model.run,
        ),
        "replay": (
            "replay the monitor over the cached scans; count alerts and the flights they fall on",
            replay.run,
        ),
        "unlogged": (
            "redo the evaluation allowing for flights the log does not list",
            unlogged.run,
        ),
        "blades": (
            "test whether echoes under a flight are spectrally wider while it is airborne",
            blades.run,
        ),
        "slow": (
            "repeat the path test with the speed floor removed, for slow and hovering drones",
            slow.run,
        ),
        "polar": (
            "test KHDC's surveillance sweeps: clean reflectivity, dual-pol, clutter-filter record",
            polar.run,
        ),
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser.

    Returns:
        Parser with one subcommand per step plus ``all``.
    """
    parser = argparse.ArgumentParser(prog="drone-radar", description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=config.DEFAULT_DATA_DIR)
    parser.add_argument("--results-dir", type=Path, default=config.DEFAULT_RESULTS_DIR)
    parser.add_argument(
        "--volume-dir",
        type=Path,
        default=None,
        help="directory holding the radar volume cache (default: the data directory)",
    )
    parser.add_argument(
        "--radars",
        default=None,
        help="comma-separated radar ids to use (default: all configured)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="log at DEBUG level")
    sub = parser.add_subparsers(dest="step", required=True)
    for name, (text, _) in _steps().items():
        sub.add_parser(name, help=text)
    fetch = sub.add_parser("flights", help="fetch the flight log, choose flights, cache paths")
    fetch.add_argument(
        "--all-flights", action="store_true", help="use every flight with a path, not a sample"
    )
    volumes = sub.add_parser("radar", help="plan and download radar volumes for every window")
    volumes.add_argument(
        "--no-control-days", action="store_true", help="skip the no-flight-day control windows"
    )
    sub.add_parser("all", help="run the experiment steps in order (verify through plots)")
    watch = sub.add_parser(
        "monitor", help="watch new radar volumes and print an alert per suspected drone flight"
    )
    watch.add_argument(
        "--interval",
        type=float,
        default=config.MONITOR_INTERVAL_S,
        help="seconds between polls of the radar bucket",
    )
    watch.add_argument(
        "--once", action="store_true", help="process what is available now, then exit"
    )
    watch.add_argument(
        "--min-confidence",
        type=float,
        default=0.0,
        help="print only alerts at or above this probability (0 to 1)",
    )
    watch.add_argument(
        "--near-known-only",
        action="store_true",
        help="print only alerts within 1 km of a known NOPD launch site",
    )
    watch.add_argument(
        "--hover",
        action="store_true",
        help="also raise alerts from the hover channel (reflectivity-only gates); "
        "off by default, since the replay found it alerts about 14 times an hour on KHDC",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the requested step.

    Args:
        argv: Arguments to parse; defaults to ``sys.argv[1:]``.

    Returns:
        Process exit status.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    for noisy in ("botocore", "boto3", "urllib3", "s3transfer", "matplotlib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    config.VOLUME_DIR = args.volume_dir
    if args.radars:
        wanted = [name.strip().upper() for name in args.radars.split(",")]
        unknown = [name for name in wanted if name not in config.RADARS]
        if unknown:
            parser.error(
                f"unknown radar id {', '.join(unknown)}; choose from {', '.join(config.RADARS)}"
            )
        for name in [name for name in config.RADARS if name not in wanted]:
            del config.RADARS[name]
    if args.step == "monitor":
        monitor.run(
            args.data_dir,
            args.results_dir,
            interval_s=args.interval,
            once=args.once,
            min_confidence=args.min_confidence,
            near_only=args.near_known_only,
            hover=args.hover,
        )
        return 0
    steps = _steps()
    steps["flights"] = (
        "",
        lambda data, results: flights.run(data, getattr(args, "all_flights", False)),
    )
    steps["radar"] = (
        "",
        lambda data, results: radar.run(data, not getattr(args, "no_control_days", False)),
    )
    names = list(EXPERIMENT_STEPS) if args.step == "all" else [args.step]
    for name in names:
        log.info("Step: %s", name)
        steps[name][1](args.data_dir, args.results_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
