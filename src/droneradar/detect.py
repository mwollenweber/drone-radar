"""Detection statistic, controls and the paired permutation test.

A "hit" is defined once, in :func:`hit_cells`, from the thresholds in
:mod:`droneradar.config`. Nothing here adapts to the data. The ``hover``
criterion was added on 2026-12-04, after the strict and loose results were
known; it scores the gates the other two discard.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import NDArray
from scipy import stats

from droneradar import config, geometry
from droneradar.extract import load_samples
from droneradar.flights import load_frame, load_paths, logged_epochs
from droneradar.radar import FLIGHT_WINDOW
from droneradar.timeutil import iso_utc

log = logging.getLogger(__name__)

PERIODS = ("during", "prepost", "ctrlday")
CRITERIA = ("strict", "loose", "hover")
_SHIFTS = [(dr, dg) for dr in (-1, 0, 1) for dg in (-1, 0, 1) if (dr, dg) != (0, 0)]


def neighbour_count(refl: NDArray[np.floating], within_db: float) -> NDArray[np.intp]:
    """Count adjacent cells whose echo is comparable to each cell's own.

    Args:
        refl: Reflectivity on a ``(radial, gate)`` grid, NaN where there is
            no echo.
        within_db: A neighbour counts when it is no more than this many dB
            weaker than the cell.

    Returns:
        For every cell, how many of its eight neighbours qualify. Cells beyond
        the grid edge count as empty.
    """
    padded = np.pad(refl.astype(float), 1, constant_values=np.nan)
    count = np.zeros(refl.shape, dtype=np.intp)
    rows, cols = refl.shape
    with np.errstate(invalid="ignore"):
        for d_row, d_col in _SHIFTS:
            shifted = padded[1 + d_row : 1 + d_row + rows, 1 + d_col : 1 + d_col + cols]
            count += shifted >= refl - within_db
    return count


def hit_cells(
    refl: NDArray[np.floating],
    velocity: NDArray[np.floating],
    buffered: NDArray[np.bool_],
    alignment: NDArray[np.floating],
) -> dict[str, NDArray[np.bool_]]:
    """Flag cells that look like a small target on the flight path.

    The strict criterion needs all of: inside the buffered path mask; a
    reflectivity in the plausible band; a radial speed clear of zero; a radial
    speed the airframe could produce given how the path runs relative to the
    beam; and an isolated, point-like echo. The loose criterion keeps only
    the first three and is reported as a sensitivity check.

    The hover criterion takes the gates both of those discard: inside the
    mask, reflectivity in the band, an isolated point-like echo, and no
    velocity at all. A hovering drone has no radial speed, and the radars
    censor the velocity of an echo in the clutter notch, so this is what a
    hover would look like in the files. Ground clutter looks the same, so the
    criterion only means something against the controls. It must be read on
    Doppler sweeps only: on a sweep with no velocity field every echo has no
    velocity.

    Args:
        refl: Reflectivity, dBZ, NaN where censored.
        velocity: Radial velocity, m/s, NaN where censored.
        buffered: Buffered path mask.
        alignment: Largest radial alignment of the path near each cell.

    Returns:
        Boolean grids keyed ``"strict"``, ``"loose"`` and ``"hover"``.
    """
    with np.errstate(invalid="ignore"):
        speed = np.abs(velocity)
        in_band = (
            buffered
            & np.isfinite(refl)
            & (refl >= config.HIT_DBZ_MIN)
            & (refl <= config.HIT_DBZ_MAX)
        )
        loose = in_band & np.isfinite(velocity) & (speed >= config.HIT_MIN_ABS_VELOCITY)
        consistent = speed <= config.MAX_DRONE_SPEED * alignment + config.VELOCITY_TOLERANCE
    isolated = neighbour_count(refl, config.POINT_NEIGHBOUR_DB) <= config.POINT_MAX_NEIGHBOURS
    return {
        "strict": loose & consistent & isolated,
        "loose": loose,
        "hover": in_band & ~np.isfinite(velocity) & isolated,
    }


def paired_permutation(
    during: NDArray[np.floating], control: NDArray[np.floating]
) -> dict[str, float | int]:
    """Sign-flip permutation test on per-flight paired rates.

    Under the null hypothesis a flight's "during" and "control" rates are
    exchangeable, so the sign of each paired difference is arbitrary.

    Args:
        during: One rate per flight while the drone was logged airborne.
        control: The matching control rate for the same flights.

    Returns:
        Number of pairs, mean difference, and one-sided (during greater) and
        two-sided p-values. P-values are NaN with fewer than two pairs.
    """
    during = np.asarray(during, dtype=float)
    control = np.asarray(control, dtype=float)
    result: dict[str, float | int] = {
        "n_pairs": int(during.size),
        "mean_difference": float(np.mean(during - control)) if during.size else float("nan"),
        "p_greater": float("nan"),
        "p_two_sided": float("nan"),
    }
    if during.size < 2:
        return result

    def statistic(first: np.ndarray, second: np.ndarray, axis: int = -1) -> np.ndarray:
        return np.mean(first - second, axis=axis)

    for key, alternative in (("p_greater", "greater"), ("p_two_sided", "two-sided")):
        outcome = stats.permutation_test(
            (during, control),
            statistic,
            permutation_type="samples",
            vectorized=True,
            n_resamples=config.PERMUTATION_RESAMPLES,
            alternative=alternative,
            rng=np.random.default_rng(config.PERMUTATION_SEED),
        )
        result[key] = float(outcome.pvalue)
    return result


def flight_geometry(site: config.RadarSite, parts: list[np.ndarray]) -> dict[str, float]:
    """Summarise where a flight sits in one radar's lowest beam.

    Args:
        site: Radar the flight is viewed from.
        parts: Polyline parts, each an ``(n, 2)`` array of ``lon, lat``.

    Returns:
        Range, azimuth, beam heights over the path and the reflectivity the
        prior radar cross-section would produce at the beam centre, at the
        beam's lower 3 dB edge and at each assumed flight altitude.
    """
    lon = np.concatenate([part[:, 0] for part in parts])
    lat = np.concatenate([part[:, 1] for part in parts])
    azimuth, ground = geometry.azimuth_range(site.latitude, site.longitude, lat, lon)
    centre = float(np.mean(ground))
    tilt = site.lowest_tilt_deg
    slant = float(geometry.slant_range_m(centre, tilt, site.antenna_msl_m))
    half = site.beamwidth_deg / 2.0

    def expected(off_axis: float) -> float:
        return float(
            geometry.point_target_dbz(
                config.PRIOR_RCS_M2,
                slant,
                site.wavelength_m,
                site.beamwidth_deg,
                site.gate_m,
                off_axis_deg=off_axis,
                dielectric_k2=config.DIELECTRIC_K2,
            )
        )

    out = {
        "range_km": centre / 1000.0,
        "azimuth_deg": float(np.degrees(np.angle(np.exp(1j * np.radians(azimuth)).mean())) % 360),
        "beam_centre_m": float(geometry.beam_height_m(slant, tilt, site.antenna_msl_m)),
        "beam_bottom_m": float(geometry.beam_height_m(slant, tilt - half, site.antenna_msl_m)),
        "prior_dbz_centre": expected(0.0),
        "prior_dbz_lower_edge": expected(half),
    }
    for altitude in config.ASSUMED_ALTITUDES_M:
        seen = float(geometry.target_elevation_deg(centre, altitude, site.antenna_msl_m))
        out[f"prior_dbz_at_{altitude:.0f}m"] = expected(tilt - seen)
    return out


def _window_bounds(plan: pd.DataFrame) -> dict[tuple[str, str], tuple[float, float]]:
    """Start and end of each (flight, window) as Unix seconds."""
    unique = plan.drop_duplicates(["flight_id", "window_id"])
    start = pd.to_datetime(unique["window_start_utc"], utc=True)
    end = pd.to_datetime(unique["window_end_utc"], utc=True)
    return {
        (row.flight_id, row.window_id): (begin.timestamp(), finish.timestamp())
        for row, begin, finish in zip(unique.itertuples(), start, end, strict=True)
    }


def wet_windows(plan: pd.DataFrame, volumes: pd.DataFrame) -> pd.DataFrame:
    """Decide which windows had precipitation over the city.

    A window is wet when any of its volumes exceeds the area-fraction
    threshold. KHDC decides whenever it has volumes for the window, because
    its correlation coefficient separates rain from birds; TMSY decides only
    when KHDC has none.

    Args:
        plan: Download plan, one row per (flight, window, site, volume).
        volumes: Per-volume records from the extract step.

    Returns:
        One row per (flight, window) with the peak fraction, the deciding
        radar and a boolean ``wet`` (None if no volume could be read).
    """
    plan = plan.assign(volume=plan["key"].str.rsplit("/", n=1).str[-1])
    merged = plan.merge(volumes[["site", "volume", "precip_fraction"]], on=["site", "volume"])
    rows = []
    for (flight_id, window_id), group in merged.groupby(["flight_id", "window_id"]):
        row = {"flight_id": flight_id, "window_id": window_id, "wet": None, "precip_radar": ""}
        for site in ("KHDC", "TMSY"):
            fraction = group.loc[group["site"] == site, "precip_fraction"].dropna()
            row[f"precip_peak_{site.lower()}"] = float(fraction.max()) if len(fraction) else np.nan
            if len(fraction) and row["wet"] is None:
                row["wet"] = bool(fraction.max() > config.PRECIP_AREA_FRACTION)
                row["precip_radar"] = site
        rows.append(row)
    return pd.DataFrame(rows)


def sweep_table(
    data_dir: Path, site_id: str, flight: Any, bounds: dict, others: pd.DataFrame
) -> pd.DataFrame:
    """Score every sampled sweep for one flight and radar.

    Args:
        data_dir: Cache directory holding ``extract/``.
        site_id: Radar identifier.
        flight: Sampled flight row with ``flight_id``, ``takeoff_utc`` and
            ``landing_utc``.
        bounds: Window bounds from :func:`_window_bounds`.
        others: Logged intervals of all other flights, as Unix seconds in
            columns ``start`` and ``end``.

    Returns:
        One row per sweep that falls in a scored period, or an empty frame if
        the radar has no data for the flight.
    """
    path = data_dir / "extract" / site_id / f"{flight.flight_id}.npz"
    if not path.exists():
        return pd.DataFrame()
    takeoff = flight.takeoff_utc.timestamp()
    landing = flight.landing_utc.timestamp()
    margin = config.CONTROL_MINUTES * 60.0
    other_start = others["start"].to_numpy()
    other_end = others["end"].to_numpy()
    rows = []
    data = load_samples(path)
    for i, moment in enumerate(data["time"]):
        window_id = str(data["window_id"][i])
        if window_id == FLIGHT_WINDOW:
            if takeoff <= moment <= landing:
                period = "during"
            elif takeoff - margin <= moment <= landing + margin:
                period = "prepost"
                if np.any((other_start <= moment) & (moment <= other_end)):
                    continue
            else:
                continue
        else:
            begin, finish = bounds[(flight.flight_id, window_id)]
            if not begin <= moment <= finish:
                continue
            period = "ctrlday"
        shape = (int(data["n_radials"][i]), int(data["n_gates"][i]))
        cut = (i, slice(0, shape[0]), slice(0, shape[1]))
        refl = data["reflectivity"][cut]
        velocity = data["velocity"][cut]
        buffered = data["buffered"][cut]
        hits = hit_cells(refl, velocity, buffered, data["alignment"][cut])
        moving = hits["loose"]
        has_velocity = bool(data["has_velocity"][i])
        # Without a velocity field every echo is "reflectivity only".
        hover = hits["hover"] if has_velocity else np.zeros_like(hits["hover"])
        rho = data["cross_correlation_ratio"][cut][buffered]
        rows.append(
            {
                "flight_id": flight.flight_id,
                "site": site_id,
                "window_id": window_id,
                "period": period,
                "time_utc": iso_utc(pd.Timestamp(moment, unit="s", tz="UTC")),
                "volume": str(data["volume"][i]),
                "sweep": int(data["sweep"][i]),
                "elevation_deg": round(float(data["elevation"][i]), 3),
                "has_velocity": has_velocity,
                "n_gates": int(buffered.sum()),
                "n_refl_valid": int(np.isfinite(refl[buffered]).sum()),
                "n_velocity_valid": int(np.isfinite(velocity[buffered]).sum()),
                "n_strict": int(hits["strict"].sum()),
                "n_loose": int(moving.sum()),
                "n_hover": int(hover.sum()),
                "max_refl_moving": float(refl[moving].max()) if moving.any() else np.nan,
                "max_refl_hover": float(refl[hover].max()) if hover.any() else np.nan,
                "median_refl": float(np.nanmedian(refl[buffered]))
                if np.isfinite(refl[buffered]).any()
                else np.nan,
                "mean_rhohv": float(np.nanmean(rho)) if np.isfinite(rho).any() else np.nan,
            }
        )
    return pd.DataFrame(rows)


def flight_rates(sweeps: pd.DataFrame) -> dict[str, float]:
    """Collapse one flight-radar sweep table into per-period rates.

    Only Doppler sweeps count, since a hit needs a velocity, and a hover
    candidate needs to know that the velocity field was there to censor.

    Args:
        sweeps: Output of :func:`sweep_table` with wet windows removed.

    Returns:
        Sweep counts, hit counts and hit rates per period and criterion, the
        share of path gates that carried any velocity, the mean over sweeps of
        the strongest moving echo (a threshold-free secondary statistic), and
        the number of path gates.
    """
    out: dict[str, float] = {}
    doppler = sweeps[sweeps["has_velocity"]] if len(sweeps) else sweeps
    for period in PERIODS:
        part = doppler[doppler["period"] == period] if len(doppler) else doppler
        count = len(part)
        out[f"sweeps_{period}"] = count
        for criterion in CRITERIA:
            hits = int((part[f"n_{criterion}"] > 0).sum()) if count else 0
            out[f"hits_{criterion}_{period}"] = hits
            out[f"rate_{criterion}_{period}"] = hits / count if count else np.nan
        gates = part["n_gates"].sum() if count else 0
        out[f"velocity_coverage_{period}"] = (
            float(part["n_velocity_valid"].sum() / gates) if gates else np.nan
        )
        peaks = part["max_refl_moving"].dropna() if count else []
        out[f"mean_peak_dbz_{period}"] = float(np.mean(peaks)) if len(peaks) else np.nan
    out["mask_gates"] = float(doppler["n_gates"].median()) if len(doppler) else np.nan
    return out


def radar_summary(table: pd.DataFrame, site_id: str) -> dict[str, Any]:
    """Pool one radar's per-flight results and run the permutation tests.

    Args:
        table: Per-flight table with columns prefixed by the lower-case site.
        site_id: Radar identifier.

    Returns:
        Flight counts, pooled hit and false-alarm rates, and one test per
        criterion and control.
    """
    prefix = site_id.lower()
    dry = table[table["dropped"] == ""]
    has_during = dry[dry[f"{prefix}_sweeps_during"] > 0]
    summary: dict[str, Any] = {
        "flights_sampled": len(table),
        "flights_dropped_precip": int((table["dropped"] == "precipitation").sum()),
        "flights_dropped_no_radar": int((table["dropped"] == "no radar data").sum()),
        "flights_with_during_sweeps": len(has_during),
        "pooled": {},
        "tests": {},
    }
    for criterion in CRITERIA:
        pooled = {}
        for period in PERIODS:
            sweeps = int(has_during[f"{prefix}_sweeps_{period}"].sum())
            hits = int(has_during[f"{prefix}_hits_{criterion}_{period}"].sum())
            pooled[period] = {
                "sweeps": sweeps,
                "hits": hits,
                "rate": hits / sweeps if sweeps else None,
            }
        summary["pooled"][criterion] = pooled
        for control in ("prepost", "ctrlday"):
            pairs = has_during[has_during[f"{prefix}_sweeps_{control}"] > 0]
            summary["tests"][f"{criterion}_vs_{control}"] = paired_permutation(
                pairs[f"{prefix}_rate_{criterion}_during"].to_numpy(),
                pairs[f"{prefix}_rate_{criterion}_{control}"].to_numpy(),
            )
    for control in ("prepost", "ctrlday"):
        columns = [f"{prefix}_mean_peak_dbz_during", f"{prefix}_mean_peak_dbz_{control}"]
        pairs = has_during.dropna(subset=columns)
        summary["tests"][f"peak_dbz_vs_{control}"] = paired_permutation(
            pairs[columns[0]].to_numpy(), pairs[columns[1]].to_numpy()
        )
    # Post hoc diagnostic, added after the results were seen: do the two
    # controls differ from each other? If they do, a gap between "during" and
    # the no-flight-day control cannot be credited to the flight itself.
    both = dry[(dry[f"{prefix}_sweeps_prepost"] > 0) & (dry[f"{prefix}_sweeps_ctrlday"] > 0)]
    summary["post_hoc"] = {
        f"{criterion}_prepost_vs_ctrlday": paired_permutation(
            both[f"{prefix}_rate_{criterion}_prepost"].to_numpy(),
            both[f"{prefix}_rate_{criterion}_ctrlday"].to_numpy(),
        )
        for criterion in CRITERIA
    }
    return summary


def describe_sweeps(sweeps: pd.DataFrame, analysed: set[str]) -> dict[str, Any]:
    """Describe the echo under the flight paths, pooled by radar and period.

    Args:
        sweeps: Every scored sweep.
        analysed: Flight ids that were not dropped.

    Returns:
        Per radar and period: the share of path gates on Doppler sweeps that
        carried a velocity, and the median and 90th percentile of the
        strongest moving echo per sweep.
    """
    kept = sweeps[sweeps["has_velocity"] & sweeps["flight_id"].isin(analysed)]
    out: dict[str, Any] = {}
    for (site_id, period), part in kept.groupby(["site", "period"]):
        peaks = part["max_refl_moving"].dropna()
        out.setdefault(site_id, {})[period] = {
            "velocity_coverage": float(part["n_velocity_valid"].sum() / part["n_gates"].sum()),
            "median_peak_dbz": float(peaks.median()) if len(peaks) else None,
            "p90_peak_dbz": float(peaks.quantile(0.9)) if len(peaks) else None,
        }
    return out


def flight_row(flight: Any, parts: list[np.ndarray], state: Any) -> dict[str, Any]:
    """Build the radar-independent part of one flight's result row.

    Args:
        flight: Sampled flight row.
        parts: Polyline parts, each an ``(n, 2)`` array of ``lon, lat``.
        state: The flight window's precipitation verdict from
            :func:`wet_windows`, or None if there is none.

    Returns:
        Identity, timing, path size, precipitation measures and the reason the
        flight was dropped (empty if it was kept).
    """
    lon = np.concatenate([part[:, 0] for part in parts])
    lat = np.concatenate([part[:, 1] for part in parts])
    row: dict[str, Any] = {
        "flight_id": flight.flight_id,
        "serial": flight.serial,
        "deployment_purpose": flight.deployment_purpose,
        "takeoff_utc": iso_utc(flight.takeoff_utc),
        "landing_utc": iso_utc(flight.landing_utc),
        "socrata_takeoff_utc": ""
        if pd.isna(flight.socrata_takeoff_utc)
        else iso_utc(flight.socrata_takeoff_utc),
        "duration_s": round(flight.duration_s, 1),
        "takeoff_latitude": flight.latitude,
        "takeoff_longitude": flight.longitude,
        "path_parts": len(parts),
        "path_vertices": int(lon.size),
        "path_length_m": round(sum(geometry.path_length_m(p[:, 0], p[:, 1]) for p in parts)),
        "path_extent_m": round(
            float(geometry.azimuth_range(lat.min(), lon.min(), lat.max(), lon.max())[1][0])
        ),
    }
    row["precip_radar"] = state["precip_radar"] if state is not None else ""
    row["precip_peak_khdc"] = state["precip_peak_khdc"] if state is not None else np.nan
    row["precip_peak_tmsy"] = state["precip_peak_tmsy"] if state is not None else np.nan
    if state is None or state["wet"] is None:
        row["dropped"] = "no radar data"
    elif state["wet"]:
        row["dropped"] = "precipitation"
    else:
        row["dropped"] = ""
    return row


def run(data_dir: Path, results_dir: Path) -> None:
    """Score all flights and write the result tables.

    Args:
        data_dir: Cache directory.
        results_dir: Output directory for ``flights.csv``, ``sweeps.csv`` and
            ``summary.json``.
    """
    flights_dir = data_dir / "flights"
    sample = load_frame(flights_dir / "sample.csv")
    paths = load_paths(data_dir)
    plan = pd.read_csv(data_dir / "radar" / "plan.csv")
    volumes = pd.read_csv(data_dir / "extract" / "volumes.csv")
    epoch = logged_epochs(flights_dir)
    bounds = _window_bounds(plan)
    wet = wet_windows(plan, volumes)
    wet_keys = {(r.flight_id, r.window_id) for r in wet.itertuples() if r.wet is None or r.wet}
    flight_wet = wet[wet["window_id"] == FLIGHT_WINDOW].set_index("flight_id")

    all_sweeps = []
    rows = []
    for flight in sample.itertuples():
        parts = paths.get(flight.flight_id, [])
        state = flight_wet.loc[flight.flight_id] if flight.flight_id in flight_wet.index else None
        row = flight_row(flight, parts, state)
        others = epoch[epoch["flight_id"] != flight.flight_id]
        for site_id, site in config.RADARS.items():
            prefix = site_id.lower()
            row.update({f"{prefix}_{k}": v for k, v in flight_geometry(site, parts).items()})
            sweeps = sweep_table(data_dir, site_id, flight, bounds, others)
            if len(sweeps):
                keep = [
                    (f, w) not in wet_keys
                    for f, w in zip(sweeps.flight_id, sweeps.window_id, strict=True)
                ]
                sweeps = sweeps[keep]
                all_sweeps.append(sweeps)
            row.update({f"{prefix}_{k}": v for k, v in flight_rates(sweeps).items()})
            row[f"{prefix}_control_days"] = (
                int(sweeps.loc[sweeps["period"] == "ctrlday", "window_id"].nunique())
                if len(sweeps)
                else 0
            )
        rows.append(row)

    table = pd.DataFrame(rows)
    results_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(results_dir / "flights.csv", index=False, float_format="%.4f")
    scored = pd.concat(all_sweeps, ignore_index=True)
    scored.to_csv(results_dir / "sweeps.csv", index=False, float_format="%.3f")
    summary = {
        "generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")),
        "thresholds": {
            name: getattr(config, name)
            for name in (
                "HIT_DBZ_MIN",
                "HIT_DBZ_MAX",
                "HIT_MIN_ABS_VELOCITY",
                "MAX_DRONE_SPEED",
                "VELOCITY_TOLERANCE",
                "POINT_NEIGHBOUR_DB",
                "POINT_MAX_NEIGHBOURS",
                "HOVER_RISE_DB",
                "PRECIP_DBZ",
                "PRECIP_AREA_FRACTION",
                "CONTROL_MINUTES",
                "PERMUTATION_RESAMPLES",
            )
        },
        "volumes": {
            site_id: {
                "read": int(((volumes["site"] == site_id) & volumes["error"].isna()).sum()),
                "unreadable": int(((volumes["site"] == site_id) & volumes["error"].notna()).sum()),
            }
            for site_id in config.RADARS
        },
        "radars": {site_id: radar_summary(table, site_id) for site_id in config.RADARS},
        "echo": describe_sweeps(scored, set(table.loc[table["dropped"] == "", "flight_id"])),
    }
    (results_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    for site_id, block in summary["radars"].items():
        log.info("%s: %s", site_id, json.dumps(block["pooled"]["strict"]))
        log.info("%s tests: %s", site_id, json.dumps(block["tests"]))
