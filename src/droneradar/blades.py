"""Look for rotor blades in the one place the public data could show them.

A drone's rotor blades spread part of its echo over Doppler shifts several
times wider than either radar can sample, so that part folds over the whole
velocity interval and reaches the radar's processor looking like noise. The
public files hold no pulse-by-pulse data, only three moments per gate, and
the one moment folded power can move is spectrum width. This module asks
whether the echoes under a logged flight path are spectrally wider while the
flight is airborne than in the hour around it, and works out how large the
effect could be at most.

The gates compared are the ones the detector scores: under the path, inside
the flight envelope, holding an echo that moves at a speed a drone can fly.

Added on 2026-12-03 with every detection result already known, and after a
first look at the same comparison in nine variants per radar (any echo and
moving echo, each at three widths, and faint wide echo), none of which showed
wider echoes during flights. Read it as a check, not a planned test.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from droneradar import config
from droneradar.detect import paired_permutation
from droneradar.grids import FEATURE_NAMES
from droneradar.model import Dataset, collect_bags, load_dataset, per_flight, rate_summary
from droneradar.replay import cached_scans, wet_times
from droneradar.timeutil import iso_utc

log = logging.getLogger(__name__)

OUTPUT_FILE = "blade_signature.json"

_KEPT = (
    "flights",
    "hits_during",
    "sweeps_during",
    "rate_during",
    "hits_control",
    "sweeps_control",
    "rate_control",
    "likelihood_ratio",
    "likelihood_ratio_ci95",
)


def flags() -> list[str]:
    """Names of the per-sweep tests, in the order they are reported."""
    return ["moving", *(f"wide_{level:g}" for level in config.WIDE_SPECTRUM_M_S), "faint_wide"]


def rotor_width(nyquist_m_s: float, blade_db: float) -> float:
    """Spectrum width a radar would report for a steady body plus folded blade power.

    Both radars estimate width from the ratio of total power to the lag-one
    autocorrelation: ``nyquist * sqrt(2) / pi * sqrt(ln(S / |R1|))``. A narrow
    body echo of power 1 adds 1 to both. Blade power spread evenly over the
    velocity interval adds to ``S`` only. Receiver noise that has not been
    subtracted does exactly the same, at a signal-to-noise ratio of
    ``-blade_db``, so the two cannot be told apart from the width.

    Args:
        nyquist_m_s: Largest unambiguous velocity, m/s.
        blade_db: Blade power relative to the body, dB (negative).

    Returns:
        Spectrum width, m/s.
    """
    share = 10.0 ** (blade_db / 10.0)
    return float(nyquist_m_s * np.sqrt(2.0) / np.pi * np.sqrt(np.log1p(share)))


def physics() -> dict[str, Any]:
    """What a rotor would do to each radar's spectrum, from the constants in config.

    Returns:
        Per radar: the blade tips' Doppler shift, how many times that exceeds
        the velocity interval the radar can sample, and the width a blade
        component of each strength would add to a steady body echo.
    """
    out: dict[str, Any] = {
        "tip_speed_m_s": config.ROTOR_TIP_SPEED_M_S,
        "blade_to_body_db": list(config.BLADE_TO_BODY_DB),
        "radars": {},
    }
    for site_id, site in config.ALL_RADARS.items():
        nyquist = config.NYQUIST_M_S[site_id]
        out["radars"][site_id] = {
            "nyquist_m_s": nyquist,
            "blade_doppler_hz": 2.0 * config.ROTOR_TIP_SPEED_M_S / site.wavelength_m,
            "sampled_doppler_hz": 2.0 * nyquist / site.wavelength_m,
            "times_folded": config.ROTOR_TIP_SPEED_M_S / nyquist,
            "width_added_m_s": {
                f"{level:g}": rotor_width(nyquist, level) for level in config.BLADE_TO_BODY_DB
            },
        }
    return out


def measure(rows: np.ndarray) -> dict[str, Any]:
    """Describe the echoes the detector scores in one sweep's path gates.

    Args:
        rows: Feature rows (:data:`grids.FEATURE_NAMES`) of the gates under
            the path, inside the flight envelope, that hold an echo moving at
            a speed a drone can fly. A censored width counts as 0.

    Returns:
        Whether there is any such echo (``moving``), one at least as wide as
        each level in :data:`config.WIDE_SPECTRUM_M_S` (``wide_<level>``), and
        a wide one too faint to be a drone's body (``faint_wide``); with the
        number of echo gates and the sum of their widths.
    """
    width = rows[:, FEATURE_NAMES.index("width")]
    faint = rows[:, FEATURE_NAMES.index("z")] < config.FAINT_ECHO_DBZ
    row: dict[str, Any] = {
        "moving": bool(len(rows)),
        "faint_wide": bool((faint & (width >= config.FAINT_WIDE_M_S)).any()),
        "echo_gates": len(rows),
        "width_sum": float(width.sum()),
    }
    for level in config.WIDE_SPECTRUM_M_S:
        row[f"wide_{level:g}"] = bool((width >= level).any())
    return row


def collect(site_id: str, scan_dir: Path, volumes: list[str], data: Dataset) -> pd.DataFrame:
    """Measure the path gates of every flight on every dry sweep around it.

    The sweeps, periods and gates are the detector's own
    (:func:`model.collect_bags`).

    Args:
        site_id: Radar identifier.
        scan_dir: Directory of cached scans.
        volumes: Volume file names for this radar.
        data: Flights, paths and exclusions.

    Returns:
        One row per (flight, sweep) with ``flight_id``, ``period`` and the
        columns of :func:`measure`; empty if no sweep crosses a flight path.
    """
    bags, rows = collect_bags(site_id, scan_dir, volumes, data)
    if bags.empty:
        return pd.DataFrame()
    found = [
        measure(rows[start:end])
        for start, end in zip(bags["row_start"], bags["row_end"], strict=True)
    ]
    return pd.concat(
        [bags[["flight_id", "period"]].reset_index(drop=True), pd.DataFrame(found)], axis=1
    )


def mean_width(bags: pd.DataFrame) -> dict[str, Any]:
    """Compare the mean width of echo gates while airborne with the control hour.

    Args:
        bags: Output of :func:`collect`.

    Returns:
        The number of flights with an echo in both periods, the mean of their
        per-flight mean widths in each, and a paired permutation test.
    """
    sums = bags.groupby(["flight_id", "period"])[["echo_gates", "width_sum"]].sum()
    sums = sums.unstack("period").reindex(
        columns=pd.MultiIndex.from_product([["echo_gates", "width_sum"], ["during", "control"]]),
        fill_value=0.0,
    )
    both = sums[(sums["echo_gates"] > 0).all(axis=1)]
    means = both["width_sum"] / both["echo_gates"]
    return {
        "flights": len(both),
        "during_m_s": float(means["during"].mean()) if len(both) else float("nan"),
        "control_m_s": float(means["control"].mean()) if len(both) else float("nan"),
        "permutation": paired_permutation(
            means["during"].to_numpy(dtype=float), means["control"].to_numpy(dtype=float)
        ),
    }


def compare(bags: pd.DataFrame) -> dict[str, Any]:
    """Compare every per-sweep test while airborne with the control hour.

    Args:
        bags: Output of :func:`collect`.

    Returns:
        For each name in :func:`flags`, the pooled rates, likelihood ratio and
        paired test of :func:`model.rate_summary`; and ``mean_width``.
    """
    out: dict[str, Any] = {"sweeps": len(bags)}
    for flag in flags():
        summary = rate_summary(per_flight(bags, flag), flag)
        out[flag] = {key: summary[key] for key in _KEPT} | {"permutation": summary["permutation"]}
    out["mean_width"] = mean_width(bags)
    return out


def run(data_dir: Path, results_dir: Path) -> None:
    """Test whether echoes under a flight are spectrally wider while it is airborne.

    Args:
        data_dir: Cache directory with flights, paths and cached scans.
        results_dir: Receives ``blade_signature.json``.
    """
    data, _ = load_dataset(data_dir)
    scan_dir = data_dir / "scan"
    cached = cached_scans(scan_dir)
    data.wet_starts = wet_times(cached)
    output: dict[str, Any] = {
        "generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")),
        "max_altitude_ft": config.MAX_ALTITUDE_FT,
        "wide_spectrum_m_s": list(config.WIDE_SPECTRUM_M_S),
        "faint_echo_dbz": config.FAINT_ECHO_DBZ,
        "physics": physics(),
        "radars": {},
    }
    for site_id in config.RADARS:
        volumes = cached.get(site_id, ([], []))[0]
        bags = collect(site_id, scan_dir, volumes, data) if volumes else pd.DataFrame()
        if bags.empty:
            log.warning("%s: no sweeps at any flight path", site_id)
            continue
        output["radars"][site_id] = compare(bags)
        wide = output["radars"][site_id][f"wide_{config.FAINT_WIDE_M_S:g}"]
        log.info(
            "%s: wide echo on %.1f%% of airborne sweeps, %.1f%% of control sweeps",
            site_id,
            100.0 * wide["rate_during"],
            100.0 * wide["rate_control"],
        )
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / OUTPUT_FILE).write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(f"blades: wrote {results_dir / OUTPUT_FILE}")
