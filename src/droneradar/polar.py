"""The half of each low sweep the detector never read: KHDC's surveillance cuts.

A WSR-88D scans each low tilt twice. The detector uses the second pass, the
Doppler cut, because it carries velocity. The first pass, the surveillance
cut, carries no velocity but does carry three things the Doppler cut lacks:

* reflectivity measured with a long pulse interval, so no gate is lost to
  echoes folded in from beyond the Doppler cut's range;
* the dual-polarisation moments: differential reflectivity (how much wider
  than tall the scatterers are), correlation coefficient (how alike the two
  polarisations' echoes are, near 1 in rain and lower for birds, insects,
  clutter and aircraft) and differential phase;
* the power the ground-clutter filter removed from each gate. The filter
  takes out echo that is not moving, so a drone hovering in a gate that is
  normally empty could show here even though it is erased from everything
  else.

This module reads those sweeps from the raw volumes into their own cache, on
the same sector grids as the Doppler sweeps, and repeats the path-level test
on them. TMSY is single-polarisation and has no such sweeps.

Added on 2026-12-03 with every earlier result known. Read it as a check on
untested data, not a planned test.
"""

from __future__ import annotations

import json
import logging
import os
import zipfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from droneradar import config, geometry
from droneradar.detect import neighbour_count
from droneradar.grids import (
    SectorCache,
    SweepHistory,
    build_sector,
    flight_gates,
    low_sweeps,
    map_volumes,
    median_echo,
    save_arrays,
    sector_fields,
)
from droneradar.model import (
    BagTable,
    Dataset,
    evaluate_path,
    iter_sweeps,
    load_dataset,
    per_flight,
    rate_summary,
    trainable,
)
from droneradar.replay import cached_scans, dataset_with_scans, wet_times
from droneradar.timeutil import iso_utc
from droneradar.tracking import CityMask

log = logging.getLogger(__name__)

OUTPUT_FILE = "surveillance_cut.json"
CACHE = "polar"
FEATURES = (
    "z",
    "dz",
    "new",
    "neighbours",
    "zdr",
    "rho",
    "removed",
    "point",
    "new_filter",
    "has_echo",
)
# Nested feature sets: what reflectivity alone can do, what the polarisation
# moments add, and what the record of the clutter filters adds. The last
# column, ``has_echo``, only marks gates with a reflectivity: ``z`` alone cannot,
# because an echo can be as faint as the value that stands in for no echo.
MODELS = {"reflectivity": 4, "dual_pol": 6, "clutter_filter": 9}
FLAGS = ("echo", "raised", "new", "point", "new_filter", "new_point", "new_ground")
CFP_NONE, CFP_POINT, CFP_POLAR = -8.0, -7.0, -6.0
_SOURCE = {
    "refl": "reflectivity",
    "zdr": "differential_reflectivity",
    "rho": "cross_correlation_ratio",
    "phi": "differential_phase",
    "cfp": "clutter_filter_power_removed",
}


@dataclass(frozen=True)
class PolarGrid:
    """One surveillance sweep resampled onto its sector grid.

    Attributes:
        time: Mean time of the sector's radials, Unix seconds.
        tilt: Nominal elevation angle, degrees, rounded to 0.1.
        refl: Reflectivity, dBZ, NaN where censored.
        zdr: Differential reflectivity, dB, NaN where censored.
        rho: Correlation coefficient, NaN where censored.
        phi: Differential phase, degrees, NaN where censored.
        cfp: What the clutter filters did to the gate, as the file codes it:
            :data:`CFP_NONE` nothing, :data:`CFP_POINT` the point-clutter
            filter replaced it, :data:`CFP_POLAR` only the polarisation
            moments were filtered, and from 0 upward the power the
            ground-clutter filter removed, dB. NaN where there is no radial.
    """

    time: float
    tilt: float
    refl: np.ndarray
    zdr: np.ndarray
    rho: np.ndarray
    phi: np.ndarray
    cfp: np.ndarray


def scan_polar(path: str, site_id: str, boundary: list[np.ndarray]) -> tuple[list[PolarGrid], str]:
    """Read the low-tilt surveillance sweeps of one volume into sector grids.

    Args:
        path: Local path of the Level II file.
        site_id: Radar identifier.
        boundary: City boundary rings.

    Returns:
        The sweeps in time order and an error message (empty if the volume
        was read). A volume with no dual-polarisation sweep gives no sweeps
        and no error.
    """
    try:
        volume, fixed, sweeps = low_sweeps(path, site_id)
        site = config.RADARS[site_id]
        mask = CityMask(boundary)
        names = tuple(name for name in _SOURCE.values() if name in volume.fields)
        grids = []
        for sweep in sweeps if _SOURCE["zdr"] in names else ():
            rays = volume.get_slice(sweep)
            if bool(np.ma.getmaskarray(volume.fields[_SOURCE["zdr"]]["data"][rays]).all()):
                continue
            sector = build_sector(site, mask, float(fixed[sweep]))
            cut = sector_fields(volume, sweep, sector, names, (_SOURCE["cfp"],))
            if cut is None:
                continue
            empty = np.full(sector.lat.shape, np.nan, dtype=np.float32)
            grids.append(
                PolarGrid(
                    cut[0],
                    float(fixed[sweep]),
                    *(cut[1].get(source, empty) for source in _SOURCE.values()),
                )
            )
    except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
        return [], f"{type(exc).__name__}: {exc}"
    return sorted(grids, key=lambda item: item.time), ""


def load_polar(path: Path) -> list[PolarGrid]:
    """Read sector grids written by :func:`polar_to_cache`.

    Args:
        path: ``.npz`` path.

    Returns:
        The sweeps in time order.
    """
    with np.load(path) as archive:
        stored = {name: archive[name] for name in archive.files}
    return [
        PolarGrid(
            float(moment),
            float(stored["tilt"][i]),
            *(stored[f"{name}_{i}"].astype(np.float32) for name in _SOURCE),
        )
        for i, moment in enumerate(stored["time"])
    ]


def _stored(dest: Path) -> int | None:
    """Count the sweeps in a stored file, or None if it cannot be read."""
    try:
        with np.load(dest) as archive:
            return len(archive["time"])
    except (OSError, ValueError, TypeError, KeyError, EOFError, zipfile.BadZipFile):
        return None


def polar_to_cache(
    path: str, site_id: str, boundary: list[np.ndarray], dest: str
) -> dict[str, Any]:
    """Read one volume's surveillance sweeps and store them, unless already stored.

    Written under a temporary name and renamed, so an interrupted run never
    leaves a partial file. A stored file that cannot be read is read again.

    Args:
        path: Local path of the Level II file.
        site_id: Radar identifier.
        boundary: City boundary rings.
        dest: Output ``.npz`` path.

    Returns:
        Record with the volume name, radar, number of sweeps and error.
    """
    record = {"site": site_id, "volume": Path(path).name, "error": ""}
    target = Path(dest)
    stored = _stored(target) if target.exists() else None
    if stored is not None:
        return record | {"sweeps": stored}
    grids, error = scan_polar(path, site_id, boundary)
    if not error:
        arrays: dict[str, Any] = {
            "time": np.array([grid.time for grid in grids]),
            "tilt": np.array([grid.tilt for grid in grids]),
        }
        for i, grid in enumerate(grids):
            for name in _SOURCE:
                arrays[f"{name}_{i}"] = getattr(grid, name).astype(np.float16)
        save_arrays(target, arrays)
    return record | {"sweeps": len(grids), "error": error}


def polar_features(grid: PolarGrid, past: list[PolarGrid]) -> tuple[np.ndarray, np.ndarray]:
    """Describe every gate of a surveillance sweep relative to that gate's recent past.

    Args:
        grid: The sweep.
        past: The tilt's earlier sweeps in the baseline period.

    Returns:
        Features shaped ``(radial, gate, len(FEATURES))`` and a mask of the
        gates worth scoring: those with an echo, and those where a clutter
        filter acted on the echo. The features are reflectivity (``z``), its
        rise over the gate's median (``dz``), the share of past sweeps in
        which the gate was empty (``new``), the count of comparable
        neighbours, differential reflectivity (0 where censored), correlation
        coefficient (1 where censored), the power the ground-clutter filter
        removed (``removed``, dB), whether the point-clutter filter replaced
        the gate (``point``), and, for a gate either filter acted on, the
        share of past sweeps in which neither did (``new_filter``); last,
        whether the gate has a reflectivity at all (``has_echo``).
    """
    echo = np.isfinite(grid.refl)
    filtered = (grid.cfp == CFP_POINT) | (grid.cfp >= 0.0)
    was_echo = np.isfinite(np.stack([item.refl for item in past])).mean(axis=0)
    was_filtered = np.stack([(item.cfp == CFP_POINT) | (item.cfp >= 0.0) for item in past])
    base = median_echo(np.stack([item.refl for item in past]))
    refl = np.where(echo, grid.refl, config.EMPTY_GATE_DBZ)
    features = np.stack(
        [
            refl,
            refl - np.where(np.isfinite(base), base, config.EMPTY_GATE_DBZ),
            1.0 - was_echo,
            neighbour_count(grid.refl, config.POINT_NEIGHBOUR_DB).astype(float),
            np.nan_to_num(grid.zdr),
            np.where(np.isfinite(grid.rho), grid.rho, 1.0),
            np.where(grid.cfp >= 0.0, grid.cfp, 0.0),
            (grid.cfp == CFP_POINT).astype(float),
            np.where(filtered, 1.0 - was_filtered.mean(axis=0), 0.0),
            echo.astype(float),
        ],
        axis=-1,
    )
    return features, echo | filtered


class PolarStream(SweepHistory):
    """Feeds surveillance sweeps in time order and returns features once a baseline exists.

    Attributes:
        baseline: Always None; kept so the stream can stand in for
            :class:`grids.FeatureStream`.
    """

    baseline = None

    def push(self, grid: PolarGrid) -> tuple[np.ndarray, np.ndarray] | None:
        """Add a sweep and compute its gate features from the sweeps before it.

        Args:
            grid: The next sweep in time order.

        Returns:
            Output of :func:`polar_features`, or None while the tilt has fewer
            than :data:`config.BASELINE_MIN_SWEEPS` earlier sweeps in the
            baseline period.
        """
        history = self.recent(grid)
        enough = len(history) >= config.BASELINE_MIN_SWEEPS
        result = polar_features(grid, list(history)) if enough else None
        history.append(grid)
        return result


def collect(site_id: str, data_dir: Path, data: Dataset) -> tuple[pd.DataFrame, np.ndarray]:
    """Gather the surveillance-sweep gates under every flight path, sweep by sweep.

    Args:
        site_id: Radar identifier.
        data_dir: Cache directory; sweeps are read from ``polar/SITE/``.
        data: Flights, paths and exclusions.

    Returns:
        The bag table and feature rows of :func:`model.collect_bags`, with
        :data:`FEATURES` as the columns. The strict rule needs a velocity, so
        ``strict_hit`` is always False.
    """
    return collect_many(site_id, data_dir, data, [data.paths])[0]


def collect_many(
    site_id: str,
    data_dir: Path,
    data: Dataset,
    path_sets: list[dict[str, tuple[np.ndarray, np.ndarray]]],
) -> list[tuple[pd.DataFrame, np.ndarray]]:
    """Do :func:`collect` for several sets of flight paths in one pass over the sweeps.

    Reading and featurising the sweeps is the costly part, and it does not
    depend on the paths, so each sweep is read once and measured under every
    set.

    Args:
        site_id: Radar identifier.
        data_dir: Cache directory; sweeps are read from ``polar/SITE/``.
        data: Flights and exclusions; its own paths are not used.
        path_sets: Flight id mapped to path, one mapping per result.

    Returns:
        One :func:`collect` result per set of paths, in order.
    """
    volumes = [
        path.name.removesuffix(".npz") for path in (data_dir / CACHE / site_id).glob("*.npz")
    ]
    sweeps = iter_sweeps(
        data_dir / CACHE, site_id, volumes, data.wet_starts, (load_polar, PolarStream())
    )
    cache = SectorCache(config.RADARS[site_id], data.boundary, data.sites)
    each = [replace(data, paths=paths) for paths in path_sets]
    masks: list[dict[tuple[str, float], np.ndarray]] = [{} for _ in path_sets]
    tables = [BagTable(len(FEATURES)) for _ in path_sets]
    for item in sweeps:
        for which, table in enumerate(tables):
            for flight, period, mask, (grid, features, usable, _) in flight_gates(
                site_id, each[which], [item], cache, masks[which]
            ):
                table.add(flight, period, grid.time, features[mask & usable], False)
    return [table.result() for table in tables]


def measure(rows: np.ndarray) -> dict[str, Any]:
    """Describe the scored gates of one sweep under one path.

    Args:
        rows: Feature rows (:data:`FEATURES`) of the gates under the path,
            inside the flight envelope, that are worth scoring.

    Returns:
        Whether any gate holds an echo (``echo``), one at least
        :data:`config.RAISED_ECHO_DB` above its median (``raised``), one in a
        gate that was empty on at least :data:`config.NEW_ECHO_SHARE` of past
        sweeps (``new``), one the point-clutter filter replaced (``point``),
        and one a clutter filter acted on in a gate where it rarely does
        (``new_filter``), split by whether that was the point-clutter filter
        (``new_point``) or the ground-clutter filter (``new_ground``); with
        the number of echo gates and the sums of their differential
        reflectivity and correlation coefficient.
    """
    column = {name: rows[:, i] for i, name in enumerate(FEATURES)}
    echo = column["has_echo"] > 0
    fresh = column["new_filter"] >= config.NEW_ECHO_SHARE
    return {
        "echo": bool(echo.any()),
        "raised": bool((echo & (column["dz"] >= config.RAISED_ECHO_DB)).any()),
        "new": bool((echo & (column["new"] >= config.NEW_ECHO_SHARE)).any()),
        "point": bool(column["point"].any()),
        "new_filter": bool(fresh.any()),
        "new_point": bool((fresh & (column["point"] > 0)).any()),
        "new_ground": bool((fresh & (column["point"] == 0)).any()),
        "echo_gates": int(echo.sum()),
        "zdr_sum": float(column["zdr"][echo].sum()),
        "rho_sum": float(column["rho"][echo].sum()),
    }


def flag_table(bags: pd.DataFrame, rows: np.ndarray) -> pd.DataFrame:
    """Measure every bag.

    Args:
        bags: Bag table of :func:`collect`.
        rows: Feature rows the bags index into.

    Returns:
        One row per (flight, sweep) with ``flight_id``, ``period`` and the
        columns of :func:`measure`.
    """
    found = pd.DataFrame(
        [
            measure(rows[start:end])
            for start, end in zip(bags["row_start"], bags["row_end"], strict=True)
        ]
    )
    return pd.concat([bags[["flight_id", "period"]].reset_index(drop=True), found], axis=1)


def flight_excess(table: pd.DataFrame, flag: str) -> pd.DataFrame:
    """Weigh each flight's rise in a flag's rate by how many sweeps back it.

    A flight with ``d`` airborne and ``c`` control sweeps gets the weight
    ``d * c / (d + c)``, as in a Mantel-Haenszel risk difference, so a flight
    seen on two sweeps does not count as much as one seen on twenty.

    Args:
        table: Output of :func:`flag_table`.
        flag: Column to compare.

    Returns:
        Per flight with sweeps in both periods: ``weight`` and ``excess``,
        the weight times (rate while airborne minus rate in the control
        hour). ``excess.sum() / weight.sum()`` is the weighted difference.
    """
    per = per_flight(table, flag).set_index("flight_id")
    per = per[(per["sweeps_during"] > 0) & (per["sweeps_control"] > 0)]
    weight = per["sweeps_during"] * per["sweeps_control"]
    weight /= per["sweeps_during"] + per["sweeps_control"]
    rise = per[f"{flag}_during"] / per["sweeps_during"]
    rise -= per[f"{flag}_control"] / per["sweeps_control"]
    return pd.DataFrame({"weight": weight, "excess": weight * rise})


def date_test(excess: pd.Series, dates: pd.Series) -> float:
    """Test whether per-flight excesses sum to more than chance, flipping whole dates.

    Flights on one date share weather, and often sweeps, so they are not
    independent. The sign of each date's summed excess is flipped at random
    instead of each flight's.

    Args:
        excess: Per-flight excess indexed by flight id.
        dates: Local date of each flight, indexed by flight id.

    Returns:
        The share of :data:`config.ELSEWHERE_RESAMPLES` random flips whose sum
        is at least the observed sum (one-sided p-value).
    """
    sums = excess.groupby(dates.reindex(excess.index).to_numpy()).sum().to_numpy()
    rng = np.random.default_rng(config.PERMUTATION_SEED)
    flips = rng.choice([-1.0, 1.0], size=(config.ELSEWHERE_RESAMPLES, len(sums)))
    return float(((flips * sums).sum(axis=1) >= sums.sum() - 1e-12).mean())


def swapped_paths(data: Dataset, seed: int) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Give every flight the path of a flight that flew somewhere else.

    Args:
        data: Flights and paths.
        seed: Seed of the random choice.

    Returns:
        The paths, with each flight's replaced by that of a random flight
        whose path centre is at least :data:`config.ELSEWHERE_MIN_M` away
        (its own is kept if there is none).
    """
    rng = np.random.default_rng(seed)
    ids = list(data.paths)
    centre = np.array([[np.mean(data.paths[i][0]), np.mean(data.paths[i][1])] for i in ids])
    out = {}
    for row, flight_id in enumerate(ids):
        apart = geometry.local_distance_m(
            centre[row, 0], centre[row, 1], centre[:, 0], centre[:, 1]
        )
        far = np.flatnonzero(apart >= config.ELSEWHERE_MIN_M)
        out[flight_id] = data.paths[ids[rng.choice(far)] if far.size else flight_id]
    return out


def _elsewhere_draws(job: tuple[str, str, tuple[int, ...], float]) -> list[dict[str, pd.DataFrame]]:
    """Measure several draws of swapped paths: :func:`flight_excess` for every flag.

    Runs in a worker process, which starts with the default settings, so the
    job carries the altitude ceiling in force in the parent. The draws share
    one pass over the sweeps (:func:`collect_many`).
    """
    site_id, data_dir, seeds, ceiling = job
    config.MAX_ALTITUDE_MSL_M = ceiling
    data, _ = dataset_with_scans(Path(data_dir))
    found = collect_many(
        site_id, Path(data_dir), data, [swapped_paths(data, seed) for seed in seeds]
    )
    tables = [flag_table(*result) for result in found]
    return [{flag: flight_excess(table, flag) for flag in FLAGS} for table in tables]


def own_minus_other(own: pd.DataFrame, draws: list[pd.DataFrame]) -> tuple[pd.Series, pd.Series]:
    """Set each flight's rise at its own path against its mean rise at other paths.

    Args:
        own: :func:`flight_excess` at the flights' own paths.
        draws: :func:`flight_excess` for each draw of swapped paths.

    Returns:
        Per flight measured in at least one draw: the own weight times (own
        rise minus the mean rise over the draws that measured it), and that
        weight. The rise is ``excess / weight``, so a draw's sweep counts,
        which differ with the path, do not leak into the comparison. A flight
        no draw measured is left out rather than compared with nothing.
    """
    rises = [draw["excess"] / draw["weight"] for draw in draws if not draw.empty]
    other = pd.concat(rises, axis=1).reindex(own.index).mean(axis=1) if rises else None
    if other is None or other.notna().sum() == 0:
        empty = pd.Series(dtype=float)
        return empty, empty
    kept = own[other.notna()]
    rise = kept["excess"] / kept["weight"]
    return kept["weight"] * (rise - other[other.notna()]), kept["weight"]


def elsewhere(site_id: str, data_dir: Path, table: pd.DataFrame, dates: pd.Series) -> dict:
    """Right time, wrong place: compare each flight's own path with other flights' paths.

    Anything that changes with the time of day (ducting, birds, the clutter
    filter's reach) rises under every path at once. A drone is under one. The
    pass is repeated :data:`config.ELSEWHERE_DRAWS` times with every flight
    given a path from elsewhere in the city, flight times unchanged.

    Args:
        site_id: Radar identifier.
        data_dir: Cache directory.
        table: Output of :func:`flag_table` for the real paths.
        dates: Local date of each flight, indexed by flight id.

    Returns:
        For each name in :data:`FLAGS`: the weighted difference in percentage
        points at the flights' own paths with its by-date p-value, its mean
        and range over the draws, how many draws reach the own-path value,
        and own path minus the mean of the draws (:func:`own_minus_other`)
        with its by-date p-value and the number of flights it covers.
    """
    workers = max(min(8, os.cpu_count() or 1, config.ELSEWHERE_DRAWS), 1)
    seeds = np.array_split(np.arange(1, config.ELSEWHERE_DRAWS + 1), workers)
    jobs = [
        (site_id, str(data_dir), tuple(int(seed) for seed in part), config.MAX_ALTITUDE_MSL_M)
        for part in seeds
        if part.size
    ]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        draws = [draw for batch in pool.map(_elsewhere_draws, jobs) for draw in batch]
    out = {}
    for flag in FLAGS:
        own = flight_excess(table, flag)
        points = 100.0 * own["excess"].sum() / max(own["weight"].sum(), 1e-9)
        other = [
            100.0 * draw[flag]["excess"].sum() / max(draw[flag]["weight"].sum(), 1e-9)
            for draw in draws
        ]
        net, weight = own_minus_other(own, [draw[flag] for draw in draws])
        out[flag] = {
            "flights": len(own),
            "own_points": float(points),
            "own_p_by_date": date_test(own["excess"], dates),
            "other_points_mean": float(np.mean(other)),
            "other_points_range": [float(min(other)), float(max(other))],
            "draws_reaching_own": int(sum(value >= points for value in other)),
            "flights_measured_elsewhere": len(net),
            "own_minus_other_points": float(100.0 * net.sum() / max(weight.sum(), 1e-9)),
            "own_minus_other_p_by_date": date_test(net, dates),
        }
    return out


def compare(bags: pd.DataFrame, rows: np.ndarray, table: pd.DataFrame) -> dict[str, Any]:
    """Compare the surveillance sweeps while airborne with the control hour.

    Args:
        bags: Bag table of :func:`collect`.
        rows: Feature rows the bags index into.
        table: Output of :func:`flag_table` for the same bags.

    Returns:
        ``counts``: for each name in :data:`FLAGS`, the pooled rates,
        likelihood ratio and paired test of :func:`model.rate_summary`.
        ``mean``: echo gates per sweep and their mean differential
        reflectivity and correlation coefficient, by period. ``models``: for
        each feature set in :data:`MODELS`, the held-out result of
        :func:`model.evaluate_path`; empty if there is too little to train on.
    """
    out: dict[str, Any] = {"sweeps": len(table), "counts": {}, "mean": {}, "models": {}}
    for flag in FLAGS:
        out["counts"][flag] = rate_summary(per_flight(table, flag), flag)
    for period, group in table.groupby("period"):
        gates = max(int(group["echo_gates"].sum()), 1)
        out["mean"][period] = {
            "echo_gates_per_sweep": float(group["echo_gates"].mean()),
            "zdr_db": float(group["zdr_sum"].sum() / gates),
            "rho": float(group["rho_sum"].sum() / gates),
        }
    for name, width in MODELS.items() if trainable(bags) else ():
        _, record, _ = evaluate_path(bags, rows[:, :width], FEATURES[:width])
        out["models"][name] = {
            key: record[key]
            for key in ("test_flights", "test_auc", "test_auc_ci95", "train_auc", "coefficients")
        } | {"test_model_hit": record["test_model_hit"]}
    return out


def run(data_dir: Path, results_dir: Path) -> None:
    """Read the surveillance sweeps and test them against the logged flights.

    Volumes already in the cache are not read again, so the raw files are
    needed only the first time.

    Args:
        data_dir: Cache directory with flights, paths, plan and cached scans.
        results_dir: Receives ``surveillance_cut.json``.
    """
    data, plan = load_dataset(data_dir)
    plan = plan[plan["site"].isin(config.DUAL_POL_RADARS)]
    records = pd.DataFrame(
        map_volumes(polar_to_cache, data_dir, plan, data.boundary, CACHE),
        columns=["site", "volume", "sweeps", "error"],
    )
    for error, count in records.loc[records["error"] != "", "error"].value_counts().items():
        log.warning("%d volumes not read: %s", count, error)
    data.wet_starts = wet_times(cached_scans(data_dir / "scan"))
    output: dict[str, Any] = {
        "generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")),
        "max_altitude_ft": config.MAX_ALTITUDE_FT,
        "features": list(FEATURES),
        "elsewhere_draws": config.ELSEWHERE_DRAWS,
        "radars": {},
    }
    for site_id in config.DUAL_POL_RADARS:
        if site_id not in config.RADARS:
            continue
        bags, rows = collect(site_id, data_dir, data)
        if bags.empty:
            log.warning("%s: no surveillance sweeps at any flight path", site_id)
            continue
        table = flag_table(bags, rows)
        output["radars"][site_id] = compare(bags, rows, table)
        dates = data.flights.set_index("flight_id")["date"]
        output["radars"][site_id]["elsewhere"] = elsewhere(site_id, data_dir, table, dates)
        log.info("%s elsewhere: %s", site_id, json.dumps(output["radars"][site_id]["elsewhere"]))
        for name, record in output["radars"][site_id]["models"].items():
            log.info("%s %s: held-out AUC %.3f", site_id, name, record["test_auc"])
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / OUTPUT_FILE).write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(f"polar: wrote {results_dir / OUTPUT_FILE}")
