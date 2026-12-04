"""Trained detector: gate features, logistic model, and its evaluation.

The fixed-rule monitor failed its backtest, so this module learns a score
from every logged flight instead. Each gate is compared with its own recent
past (ground clutter is static; a drone is a transient), a logistic model is
fitted on flights from the training days, and everything reported as a result
comes from the held-out test days. Periods with precipitation over the city
are left out throughout.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests
from scipy import optimize, stats

from droneradar import config, geometry
from droneradar.detect import hit_cells, paired_permutation
from droneradar.flights import FlightLog, load_frame, load_paths, logged_epochs
from droneradar.grids import (
    FEATURE_NAMES,
    FeatureStream,
    SectorCache,
    SweepGrid,
    collect_wet_starts,
    flight_gates,
    gate_features,
    inject_target,
    load_scan,
    scan_all,
    sweep_hits,
)
from droneradar.timeutil import LOCAL_TZ, iso_utc, nexrad_key_time
from droneradar.tracking import Tracker, load_boundary

os.environ.setdefault("PYART_QUIET", "1")

log = logging.getLogger(__name__)

MODEL_FILE = "monitor_model.json"
FLIGHTS_FILE = "model_flights.csv"

# What rate_summary reports apart from its permutation test.
RATE_KEYS = (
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

# One entry per replayed sweep: its time, whether the tracker was armed, the
# active clusters and the clusters newly alerted on.
Timeline = list[tuple[float, bool, list[Any], list[Any]]]


def _sigmoid(value: np.ndarray) -> np.ndarray:
    """Logistic function, clipped so that it cannot overflow."""
    return 1.0 / (1.0 + np.exp(-np.clip(value, -50.0, 50.0)))


@dataclass(frozen=True)
class Logistic:
    """A fitted logistic model over standardised gate features.

    Attributes:
        mean: Feature means used for standardisation.
        scale: Feature standard deviations used for standardisation.
        weights: Coefficients on the standardised features.
        bias: Intercept.
    """

    mean: np.ndarray
    scale: np.ndarray
    weights: np.ndarray
    bias: float

    def score(self, features: np.ndarray) -> np.ndarray:
        """Score gates.

        Args:
            features: Array whose last axis is the feature vector.

        Returns:
            A value between 0 and 1 for each gate; 0.5 means the model sees
            nothing to tell a flight from the control.
        """
        return _sigmoid(((features - self.mean) / self.scale) @ self.weights + self.bias)

    def to_dict(self) -> dict[str, Any]:
        """Serialise the model.

        Returns:
            Plain lists and floats, keyed by attribute name.
        """
        return {
            "features": list(FEATURE_NAMES),
            "mean": self.mean.tolist(),
            "scale": self.scale.tolist(),
            "weights": self.weights.tolist(),
            "bias": self.bias,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Logistic:
        """Rebuild a model from :meth:`to_dict` output.

        Args:
            data: Serialised model.

        Returns:
            The model.
        """
        return cls(
            np.asarray(data["mean"]),
            np.asarray(data["scale"]),
            np.asarray(data["weights"]),
            float(data["bias"]),
        )


def fit_logistic(features: np.ndarray, labels: np.ndarray) -> Logistic:
    """Fit a class-balanced, L2-regularised logistic regression.

    Args:
        features: ``(n, len(FEATURE_NAMES))`` training rows.
        labels: 1 for gates under a path while the drone was airborne, 0 for
            the same gates in the control period.

    Returns:
        The fitted model.
    """
    mean = features.mean(axis=0)
    scale = np.where(features.std(axis=0) > 1e-9, features.std(axis=0), 1.0)
    rows = (features - mean) / scale
    sign = np.where(labels > 0, 1.0, -1.0)
    weight = np.where(labels > 0, 0.5 / max(labels.sum(), 1), 0.5 / max((1 - labels).sum(), 1))

    def loss(theta: np.ndarray) -> tuple[float, np.ndarray]:
        margin = sign * (rows @ theta[:-1] + theta[-1])
        value = float(np.sum(weight * np.logaddexp(0.0, -margin)))
        slope = -weight * sign * _sigmoid(-margin)
        penalty = config.MODEL_L2 / (2.0 * len(rows))
        gradient = np.append(rows.T @ slope + 2 * penalty * theta[:-1], slope.sum())
        return value + penalty * float(theta[:-1] @ theta[:-1]), gradient

    fitted = optimize.minimize(loss, np.zeros(rows.shape[1] + 1), jac=True, method="L-BFGS-B")
    return Logistic(mean, scale, fitted.x[:-1], float(fitted.x[-1]))


def auc(positive: np.ndarray, negative: np.ndarray) -> float:
    """Area under the ROC curve.

    Args:
        positive: Scores of the positive class.
        negative: Scores of the negative class.

    Returns:
        Probability a random positive outscores a random negative (ties count
        half); NaN if either class is empty.
    """
    if len(positive) == 0 or len(negative) == 0:
        return float("nan")
    ranks = stats.rankdata(np.concatenate([positive, negative]))
    total = ranks[: len(positive)].sum() - len(positive) * (len(positive) + 1) / 2.0
    return float(total / (len(positive) * len(negative)))


def auc_interval(bags: pd.DataFrame) -> list[float]:
    """Bootstrap a 95% interval for the bag-level AUC by resampling flights.

    Sweeps from one flight are not independent, so whole flights are resampled.

    Args:
        bags: Bag table with ``flight_id``, ``period`` and ``score``.

    Returns:
        The 2.5th and 97.5th percentiles; NaNs if there are no flights.
    """
    groups = [
        (
            group.loc[group["period"] == "during", "score"].to_numpy(),
            group.loc[group["period"] == "control", "score"].to_numpy(),
        )
        for _, group in bags.groupby("flight_id")
    ]
    if not groups:
        return [float("nan"), float("nan")]
    rng = np.random.default_rng(config.PERMUTATION_SEED)
    values = []
    for _ in range(config.AUC_BOOTSTRAP):
        draw = rng.integers(0, len(groups), len(groups))
        values.append(
            auc(
                np.concatenate([groups[i][0] for i in draw]),
                np.concatenate([groups[i][1] for i in draw]),
            )
        )
    return [float(v) for v in np.nanpercentile(values, [2.5, 97.5])]


def likelihood_ratio(
    hits_during: float, sweeps_during: float, hits_control: float, sweeps_control: float
) -> float:
    """Ratio of the hit rate with a drone logged to the rate without.

    :data:`config.LR_PRIOR_HITS` pseudo-hits are shared between the two
    periods in proportion to their sweeps, which shrinks the ratio toward 1.
    A handful of hits therefore cannot produce an extreme ratio, and no hits
    on either side gives exactly 1.

    Args:
        hits_during: Sweeps with a detection while a drone was airborne.
        sweeps_during: Sweeps examined while a drone was airborne.
        hits_control: Sweeps with a detection in the control period.
        sweeps_control: Sweeps examined in the control period.

    Returns:
        The likelihood ratio; 1.0 when either period has no sweeps.
    """
    total = sweeps_during + sweeps_control
    if sweeps_during <= 0 or sweeps_control <= 0:
        return 1.0
    during = (hits_during + config.LR_PRIOR_HITS * sweeps_during / total) / sweeps_during
    control = (hits_control + config.LR_PRIOR_HITS * sweeps_control / total) / sweeps_control
    return float(during / control)


def rate_summary(table: pd.DataFrame, prefix: str) -> dict[str, Any]:
    """Compare a detection's rate during flights with its control rate.

    Args:
        table: One row per flight with ``{prefix}_during``, ``sweeps_during``,
            ``{prefix}_control`` and ``sweeps_control``.
        prefix: Which detection's counts to use.

    Returns:
        Pooled rates, the likelihood ratio with a bootstrap 95% interval over
        flights, and a paired permutation test on per-flight rates.
    """
    usable = table[(table["sweeps_during"] > 0) & (table["sweeps_control"] > 0)]
    columns = [f"{prefix}_during", "sweeps_during", f"{prefix}_control", "sweeps_control"]
    counts = usable[columns].to_numpy(dtype=float)
    totals = counts.sum(axis=0) if len(counts) else np.zeros(4)
    rng = np.random.default_rng(config.PERMUTATION_SEED)
    ratios = [
        likelihood_ratio(*counts[rng.integers(0, len(counts), len(counts))].sum(axis=0))
        for _ in range(config.BACKTEST_BOOTSTRAP if len(counts) else 0)
    ]
    return {
        "flights": len(usable),
        "sweeps_during": int(totals[1]),
        "hits_during": int(totals[0]),
        "rate_during": float(totals[0] / max(totals[1], 1)),
        "sweeps_control": int(totals[3]),
        "hits_control": int(totals[2]),
        "rate_control": float(totals[2] / max(totals[3], 1)),
        "likelihood_ratio": likelihood_ratio(*totals),
        "likelihood_ratio_ci95": [float(v) for v in np.percentile(ratios, [2.5, 97.5])]
        if ratios
        else [None, None],
        "permutation": paired_permutation(counts[:, 0] / counts[:, 1], counts[:, 2] / counts[:, 3])
        if len(counts)
        else {},
    }


def split_train_dates(dates: list[Any]) -> set[Any]:
    """Choose the training days at random with a fixed seed.

    Args:
        dates: Local calendar dates on which flights took off.

    Returns:
        The dates assigned to training; the rest are for testing.
    """
    unique = sorted(set(dates))
    order = np.random.default_rng(config.SPLIT_SEED).permutation(len(unique))
    count = round(config.TRAIN_FRACTION * len(unique))
    return {unique[i] for i in order[:count]}


def is_wet(times: np.ndarray, wet_starts: np.ndarray) -> np.ndarray:
    """Flag times that fall close to a volume with precipitation over the city.

    Args:
        times: Times to test, Unix seconds.
        wet_starts: Sorted start times of wet volumes from either radar.

    Returns:
        True where a wet volume started within :data:`config.PRECIP_HOLD_MIN`.
    """
    times = np.atleast_1d(np.asarray(times, dtype=float))
    if wet_starts.size == 0:
        return np.zeros(times.shape, dtype=bool)
    after = np.clip(np.searchsorted(wet_starts, times), 0, wet_starts.size - 1)
    before = np.clip(after - 1, 0, wet_starts.size - 1)
    gap = np.minimum(np.abs(wet_starts[after] - times), np.abs(wet_starts[before] - times))
    return gap <= config.PRECIP_HOLD_MIN * 60.0


@dataclass
class Dataset:
    """Everything the training and evaluation passes need about the flights.

    Attributes:
        flights: One row per flight with ``flight_id``, ``takeoff``, ``landing``
            (Unix seconds), ``date`` (local) and ``train``.
        paths: Flight id mapped to densified path latitudes and longitudes.
        others: Every logged interval as arrays of flight id, start and end
            (Unix seconds).
        boundary: City boundary rings.
        wet_starts: Sorted start times of wet volumes.
        sites: Latitudes and longitudes of known NOPD launch sites.
    """

    flights: pd.DataFrame
    paths: dict[str, tuple[np.ndarray, np.ndarray]]
    others: tuple[np.ndarray, np.ndarray, np.ndarray]
    boundary: list[np.ndarray]
    wet_starts: np.ndarray
    sites: tuple[np.ndarray, np.ndarray] = field(default_factory=lambda: (np.empty(0), np.empty(0)))

    def period(self, flight: Any, moment: float) -> str:
        """Classify a sweep time relative to one flight.

        Args:
            flight: Row of :attr:`flights`.
            moment: Sweep time, Unix seconds.

        Returns:
            ``"during"``, ``"control"`` or ``""``. Control means within the
            hour either side, at least one cluster window after landing, and
            clear of every other logged flight by the same margin.
        """
        window = config.CLUSTER_WINDOW_MIN * 60.0
        margin = config.CONTROL_MINUTES * 60.0
        if flight.takeoff <= moment <= flight.landing:
            return "during"
        before = flight.takeoff - margin <= moment < flight.takeoff
        after = flight.landing + window < moment <= flight.landing + margin
        if not (before or after):
            return ""
        ids, start, end = self.others
        busy = (start <= moment) & (moment <= end + window) & (ids != flight.flight_id)
        return "" if busy.any() else "control"


def iter_sweeps(
    scan_dir: Path, site_id: str, volumes: list[str], wet_starts: np.ndarray, source: Any = None
) -> Iterator[tuple[Any, np.ndarray, np.ndarray, Any]]:
    """Walk one radar's cached sweeps in time order with their gate features.

    Wet sweeps are skipped and do not enter any baseline.

    Args:
        scan_dir: Directory of cached scans.
        site_id: Radar identifier.
        volumes: Volume file names.
        wet_starts: Sorted start times of wet volumes.
        source: The function that reads one cached file and the stream that
            turns its sweeps into features; the Doppler sweeps if omitted.

    Yields:
        The sweep, its features, its usable-gate mask and the baseline the
        features were computed against, for every dry sweep
        that has a baseline.
    """
    load, stream = source or (load_scan, FeatureStream())
    for name in sorted(volumes, key=nexrad_key_time):
        path = scan_dir / site_id / f"{name}.npz"
        if not path.exists():
            continue
        for grid in load(path):
            if is_wet(np.array([grid.time]), wet_starts)[0]:
                continue
            result = stream.push(grid)
            if result is not None:
                yield grid, result[0], result[1], stream.baseline


class BagTable:
    """Feature rows gathered into one bag per flight and sweep."""

    def __init__(self, width: int) -> None:
        """Start empty.

        Args:
            width: Number of feature columns.
        """
        self._bags: list[dict[str, Any]] = []
        self._rows: list[np.ndarray] = [np.empty((0, width))]
        self._offset = 0

    def add(self, flight: Any, period: str, moment: float, rows: np.ndarray, strict: bool) -> None:
        """Add the gates of one sweep under one flight's path.

        Args:
            flight: Row of the flight table.
            period: ``"during"`` or ``"control"``.
            moment: Sweep time, Unix seconds.
            rows: Feature rows of the gates worth scoring.
            strict: Whether the original strict rule fired at the path.
        """
        self._rows.append(rows)
        self._bags.append(
            {
                "flight_id": flight.flight_id,
                "train": bool(flight.train),
                "period": period,
                "time": moment,
                "row_start": self._offset,
                "row_end": self._offset + len(rows),
                "strict_hit": strict,
            }
        )
        self._offset += len(rows)

    def result(self) -> tuple[pd.DataFrame, np.ndarray]:
        """Return the bag table and the stacked feature rows it indexes into."""
        return pd.DataFrame(self._bags), np.concatenate(self._rows)


def _injected_rows(
    grid: SweepGrid, mask: np.ndarray, baseline: Any, dbz: float, rng: np.random.Generator
) -> np.ndarray:
    """Feature rows for a path mask after adding a synthetic target to one of its gates."""
    cells = np.argwhere(mask)
    cell = tuple(cells[rng.integers(len(cells))])
    top = min(15.0, config.MAX_DRONE_SPEED)
    speed = float(rng.choice([-1.0, 1.0]) * rng.uniform(config.HIT_MIN_ABS_VELOCITY, top))
    fake = inject_target(grid, cell, dbz, speed, width=float(rng.uniform(0.5, 3.0)))
    features, usable = gate_features(fake, *baseline)
    return features[mask & usable]


def collect_bags(
    site_id: str,
    scan_dir: Path,
    volumes: list[str],
    data: Dataset,
    inject_dbz: float | None = None,
) -> tuple[pd.DataFrame, np.ndarray]:
    """Gather the gates under every flight path, sweep by sweep.

    Args:
        site_id: Radar identifier.
        scan_dir: Directory of cached scans.
        volumes: Volume file names for this radar.
        data: Flights, paths and exclusions.
        inject_dbz: If given, add a synthetic target of this strength to one
            random path gate on every sweep taken while the flight was
            airborne. Used only to measure sensitivity.

    Returns:
        A table with one row per (flight, sweep) "bag" giving its period, the
        slice of feature rows that belong to it and whether the original
        strict rule fired in it; and the stacked feature rows.
    """
    table = BagTable(len(FEATURE_NAMES))
    rng = np.random.default_rng(config.SPLIT_SEED)
    strict: tuple[Any, Any] = (None, None)
    for flight, period, mask, (grid, features, usable, baseline) in flight_gates(
        site_id, data, iter_sweeps(scan_dir, site_id, volumes, data.wet_starts)
    ):
        if strict[0] is not grid:
            everywhere = np.ones(grid.refl.shape, bool)
            hits = hit_cells(grid.refl, grid.velocity, everywhere, everywhere * 1.0)
            strict = (grid, hits["strict"])
        picked = features[mask & usable]
        if inject_dbz is not None and period == "during":
            picked = _injected_rows(grid, mask, baseline, inject_dbz, rng)
        table.add(flight, period, grid.time, picked, bool(strict[1][mask].any()))
    return table.result()


def per_flight(bags: pd.DataFrame, flag: str) -> pd.DataFrame:
    """Count sweeps and flagged sweeps per flight and period.

    Args:
        bags: Bag table with a boolean column named by ``flag``.
        flag: Column to count.

    Returns:
        One row per flight with ``sweeps_during``, ``sweeps_control``,
        ``{flag}_during`` and ``{flag}_control``.
    """
    grouped = bags.groupby(["flight_id", "period"])[flag].agg(["size", "sum"]).unstack("period")
    out = pd.DataFrame(index=grouped.index)
    for period in ("during", "control"):
        size = grouped["size"].get(period)
        total = grouped["sum"].get(period)
        out[f"sweeps_{period}"] = 0.0 if size is None else size.fillna(0.0)
        out[f"{flag}_{period}"] = 0.0 if total is None else total.fillna(0.0)
    return out.reset_index()


def evaluate_path(
    bags: pd.DataFrame, rows: np.ndarray, names: tuple[str, ...] = FEATURE_NAMES
) -> tuple[Logistic, dict[str, Any], pd.DataFrame]:
    """Fit the gate model on training flights and test it on held-out flights.

    A bag's score is the highest gate score in it (0 if no gate is usable).
    The detection threshold is the score that 5% of training control bags
    reach, so the test false-alarm rate is fixed in advance at about 5%.

    Args:
        bags: Output of :func:`collect_bags`.
        rows: Feature rows the bags index into.
        names: Name of each feature column.

    Returns:
        The fitted model, a record of its performance on the test days
        alongside the original strict rule on all days, and the bag table
        with ``score`` and ``model_hit`` added.
    """
    labels = np.zeros(len(rows))
    train_rows = np.zeros(len(rows), dtype=bool)
    for bag in bags.itertuples():
        labels[bag.row_start : bag.row_end] = bag.period == "during"
        train_rows[bag.row_start : bag.row_end] = bag.train
    model = fit_logistic(rows[train_rows], labels[train_rows])
    scores = model.score(rows) if len(rows) else np.empty(0)
    bags = bags.assign(
        score=[
            float(scores[b.row_start : b.row_end].max()) if b.row_end > b.row_start else 0.0
            for b in bags.itertuples()
        ]
    )
    train, test = bags[bags["train"]], bags[~bags["train"]]
    threshold = float(
        np.quantile(train.loc[train["period"] == "control", "score"], 1 - config.PATH_FALSE_ALARM)
    )
    bags = bags.assign(model_hit=bags["score"] > threshold)
    test = bags[~bags["train"]]
    means = test.groupby(["flight_id", "period"])["score"].mean().unstack("period")
    means = means.reindex(columns=["during", "control"]).dropna()
    record = {
        "train_flights": int(train["flight_id"].nunique()),
        "test_flights": int(test["flight_id"].nunique()),
        "train_rows": int(train_rows.sum()),
        "coefficients": dict(zip(names, model.weights.round(4).tolist(), strict=True)),
        "path_threshold": threshold,
        "test_auc": auc(
            test.loc[test["period"] == "during", "score"].to_numpy(),
            test.loc[test["period"] == "control", "score"].to_numpy(),
        ),
        "test_auc_ci95": auc_interval(test),
        "train_auc": auc(
            train.loc[train["period"] == "during", "score"].to_numpy(),
            train.loc[train["period"] == "control", "score"].to_numpy(),
        ),
        "test_mean_score": paired_permutation(
            means["during"].to_numpy(), means["control"].to_numpy()
        )
        if len(means)
        else {},
        "test_model_hit": rate_summary(per_flight(test, "model_hit"), "model_hit"),
        "all_flights_strict_rule": rate_summary(per_flight(bags, "strict_hit"), "strict_hit"),
    }
    return model, record, bags


def score_thresholds(
    site_id: str, scan_dir: Path, volumes: list[str], data: Dataset, model: Logistic
) -> list[float]:
    """Pick candidate hit thresholds from the training-day score distribution.

    Args:
        site_id: Radar identifier.
        scan_dir: Directory of cached scans.
        volumes: Volume file names for this radar.
        data: Flights, paths and exclusions.
        model: Fitted gate model.

    Returns:
        The scores at :data:`config.SCORE_QUANTILES` of a random sample of
        usable city gates on training days, ascending and without repeats.
    """
    site = config.RADARS[site_id]
    cache = SectorCache(site, data.boundary, data.sites)
    train_dates = set(data.flights.loc[data.flights["train"], "date"])
    rng = np.random.default_rng(config.SPLIT_SEED)
    sample: list[np.ndarray] = []
    for grid, features, usable, _ in iter_sweeps(scan_dir, site_id, volumes, data.wet_starts):
        if datetime.fromtimestamp(grid.time, LOCAL_TZ).date() not in train_dates:
            continue
        found = cache.get(grid.tilt, grid.refl.shape)
        if found is None:
            continue
        scores = model.score(features[usable & found[1]])
        sample.append(scores[rng.uniform(size=scores.size) < config.SCORE_SAMPLE_FRACTION])
    pooled = np.concatenate(sample) if sample else np.empty(0)
    if pooled.size == 0:
        log.warning(
            "%s: no usable gate scores on training days; using 0.5 as the threshold", site_id
        )
        pooled = np.array([0.5])
    return sorted({float(value) for value in np.quantile(pooled, config.SCORE_QUANTILES)})


def envelope_sweeps(
    site_id: str, scan_dir: Path, volumes: list[str], data: Dataset
) -> Iterator[tuple[Any, np.ndarray, np.ndarray, Any, Any, np.ndarray, bool]]:
    """Walk the dry sweeps that hold a gate inside the flight envelope.

    A sweep of a tilt with no such gate is left out: it cannot hold a hit, so
    it must not count as a sweep that saw a spot quiet. The live monitor
    follows the same rule.

    Args:
        site_id: Radar identifier.
        scan_dir: Directory of cached scans.
        volumes: Volume file names for this radar.
        data: Flights, paths and exclusions.

    Yields:
        The sweep, its features, its usable-gate mask and its baseline (as
        :func:`iter_sweeps`), the sweep's sector grid, the gates inside the
        envelope, and whether the gap since the previous such sweep exceeds
        :data:`config.TRACKER_RESET_GAP_S`, so that a tracker should start
        over.
    """
    cache = SectorCache(config.RADARS[site_id], data.boundary, data.sites)
    previous = 0.0
    for grid, features, usable, baseline in iter_sweeps(
        scan_dir, site_id, volumes, data.wet_starts
    ):
        found = cache.get(grid.tilt, grid.refl.shape)
        if found is None or not found[1].any():
            continue
        sector, eligible = found
        reset = grid.time - previous > config.TRACKER_RESET_GAP_S
        previous = grid.time
        yield grid, features, usable, baseline, sector, eligible, reset


def replay_city(
    site_id: str,
    scan_dir: Path,
    volumes: list[str],
    data: Dataset,
    model: Logistic,
    *,
    thresholds: list[float],
) -> dict[float, Timeline]:
    """Run the cluster tracker over the whole city at each candidate threshold.

    Args:
        site_id: Radar identifier.
        scan_dir: Directory of cached scans.
        volumes: Volume file names for this radar.
        data: Flights, paths and exclusions.
        model: Fitted gate model.
        thresholds: Score thresholds to run side by side.

    Returns:
        For each score threshold, one entry per sweep that has a gate inside
        the flight envelope: its time, whether the tracker was armed, the
        active clusters and the clusters newly alerted on.
    """
    trackers = {threshold: Tracker() for threshold in thresholds}
    timeline: dict[float, Timeline] = {t: [] for t in trackers}
    for grid, features, usable, _, sector, eligible, reset in envelope_sweeps(
        site_id, scan_dir, volumes, data
    ):
        if reset:
            trackers = {threshold: Tracker() for threshold in thresholds}
        scores = np.where(usable & eligible, model.score(features), 0.0)
        for threshold, tracker in trackers.items():
            hit = scores > threshold
            clusters = tracker.add(sweep_hits(grid, sector, hit))
            armed = tracker.armed(grid.time)
            alerts = tracker.new_alerts(clusters) if armed else []
            timeline[threshold].append((grid.time, armed, clusters, alerts))
    return timeline


def alert_totals(timeline: Timeline, dates: set[Any] | None = None) -> tuple[int, float]:
    """City-wide alerts and armed hours on a set of local dates.

    Args:
        timeline: One threshold's output from :func:`replay_city`.
        dates: Local calendar dates to include; None for every date.

    Returns:
        The number of alerts and the hours the tracker was armed. Gaps longer
        than the replay's reset gap do not count toward the hours.
    """
    kept = [
        (moment, len(alerts))
        for moment, armed, _, alerts in timeline
        if armed and (dates is None or datetime.fromtimestamp(moment, LOCAL_TZ).date() in dates)
    ]
    gaps = np.diff(np.array([moment for moment, _ in kept]))
    armed_s = gaps[gaps <= config.TRACKER_RESET_GAP_S].sum()
    return sum(alerts for _, alerts in kept), float(armed_s / 3600.0)


def alert_rate(timeline: Timeline, dates: set[Any]) -> float:
    """City-wide alerts per armed hour on a set of local dates.

    Args:
        timeline: One threshold's output from :func:`replay_city`.
        dates: Local calendar dates to include.

    Returns:
        Alerts per hour; NaN if the tracker was never armed on those dates.
    """
    alerts, hours = alert_totals(timeline, dates)
    return alerts / hours if hours else float("nan")


def evaluate_city(timeline: Timeline, data: Dataset, train: bool) -> dict[str, Any]:
    """Score one threshold's clusters against the logged flight paths.

    Args:
        timeline: One threshold's output from :func:`replay_city`.
        data: Flights, paths and exclusions.
        train: Evaluate training-day flights (True) or test-day flights.

    Returns:
        Output of :func:`rate_summary`, where a "hit" is an armed sweep with a
        cluster within :data:`config.BACKTEST_MATCH_M` of the flight's path.
    """
    times = np.array([moment for moment, _, _, _ in timeline])
    margin = config.CONTROL_MINUTES * 60.0
    rows = []
    for flight in data.flights[data.flights["train"] == train].itertuples():
        lat, lon = data.paths[flight.flight_id]
        counts = dict.fromkeys(
            ("sweeps_during", "active_during", "sweeps_control", "active_control"), 0.0
        )
        lo, hi = np.searchsorted(times, [flight.takeoff - margin, flight.landing + margin])
        for moment, armed, clusters, _ in timeline[lo:hi]:
            period = data.period(flight, moment) if armed else ""
            if not period:
                continue
            counts[f"sweeps_{period}"] += 1
            counts[f"active_{period}"] += float(
                any(
                    geometry.local_distance_m(c.lat, c.lon, lat, lon).min()
                    <= config.BACKTEST_MATCH_M
                    for c in clusters
                )
            )
        rows.append(counts)
    return rate_summary(pd.DataFrame(rows), "active")


def pick_threshold(rates: dict[float, float]) -> tuple[float, bool]:
    """Choose the monitor's score threshold from the training-day alert rates.

    Args:
        rates: Candidate threshold mapped to its city-wide alerts per hour on
            training days (NaN if the tracker was never armed).

    Returns:
        The lowest threshold within :data:`config.TARGET_ALERTS_PER_HOUR` and
        True; or, if none is within it, the highest candidate and False.
    """
    within = [t for t, rate in rates.items() if rate <= config.TARGET_ALERTS_PER_HOUR]
    return (min(within), True) if within else (max(rates), False)


def load_dataset(data_dir: Path) -> tuple[Dataset, pd.DataFrame]:
    """Load the flights, paths and plan, and assign the train/test split.

    Args:
        data_dir: Cache directory produced by the ``flights`` and ``radar`` steps.

    Returns:
        The dataset (with no wet times yet) and the radar plan.
    """
    flights_dir = data_dir / "flights"
    sample = load_frame(flights_dir / "sample.csv")
    raw_paths = load_paths(data_dir)
    sample = sample[sample["flight_id"].map(lambda fid: bool(raw_paths.get(fid)))]
    paths = {}
    for flight_id in sample["flight_id"]:
        dense = [
            geometry.densify(p[:, 0], p[:, 1], config.PATH_DENSIFY_M) for p in raw_paths[flight_id]
        ]
        paths[flight_id] = (
            np.concatenate([lat for _, lat in dense]),
            np.concatenate([lon for lon, _ in dense]),
        )
    dates = [stamp.astimezone(LOCAL_TZ).date() for stamp in sample["takeoff_utc"]]
    train_dates = split_train_dates(dates)
    flights = pd.DataFrame(
        {
            "flight_id": sample["flight_id"].to_numpy(),
            "takeoff": sample["takeoff_utc"].map(pd.Timestamp.timestamp).to_numpy(),
            "landing": sample["landing_utc"].map(pd.Timestamp.timestamp).to_numpy(),
            "date": dates,
            "train": [date in train_dates for date in dates],
        }
    )
    with requests.Session() as session:
        boundary = load_boundary(data_dir, session)
    plan = pd.read_csv(data_dir / "radar" / "plan.csv")
    plan = plan.assign(volume=plan["key"].str.rsplit("/", n=1).str[-1]).drop_duplicates("key")
    epochs = logged_epochs(flights_dir)
    others = (
        epochs["flight_id"].to_numpy(dtype=str),
        epochs["start"].to_numpy(dtype=float),
        epochs["end"].to_numpy(dtype=float),
    )
    known = FlightLog(load_frame(flights_dir / "socrata.csv")).sites
    sites = (np.array([s.lat for s in known]), np.array([s.lon for s in known]))
    return Dataset(flights, paths, others, boundary, np.empty(0), sites), plan


def trainable(bags: pd.DataFrame) -> bool:
    """Report whether a bag table can be both trained on and tested.

    Args:
        bags: Output of :func:`collect_bags`.

    Returns:
        True if the bags include held-out flights, and the training flights
        have usable gates both while airborne and in control sweeps: the model
        is fitted on both and the path-level threshold comes from the latter.
    """
    if bags.empty:
        return False
    train = bags["train"].astype(bool)
    gates = bags["row_end"] - bags["row_start"]
    fits = all(gates[train & (bags["period"] == p)].sum() > 0 for p in ("during", "control"))
    return fits and not bool(train.all())


def write_model_file(path: Path, output: dict[str, Any]) -> list[str]:
    """Write the model file without dropping radars this run did not train.

    A run limited to some radars, or one in which a radar had too little data,
    must not remove another radar's model: the monitor would stop watching it
    without saying so. Records for such radars are carried over from the file
    already on disk and marked with the time they were generated.

    Args:
        path: Model file to write.
        output: This run's content, with the radars it trained under ``radars``.

    Returns:
        The radars carried over from the existing file.
    """
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    carried = {
        site_id: {"carried_from_utc": previous.get("generated_utc"), **record}
        for site_id, record in previous.get("radars", {}).items()
        if site_id not in output["radars"]
    }
    merged = {**output, "radars": {**carried, **output["radars"]}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    return sorted(carried)


def write_flight_table(path: Path, tables: list[pd.DataFrame], carried: list[str]) -> None:
    """Write the per-flight counts, keeping carried radars' rows as the model file does."""
    table = pd.concat(tables)
    if carried and path.exists():
        earlier = pd.read_csv(path)
        table = pd.concat([earlier[earlier["site"].isin(carried)], table])
    table.to_csv(path, index=False, float_format="%.0f")


def run(data_dir: Path, results_dir: Path) -> None:
    """Train, test and calibrate the detector, and write the monitor's model file.

    Args:
        data_dir: Cache directory with flights, paths and the radar plan.
        results_dir: Receives ``monitor_model.json`` and ``model_flights.csv``
            (per-flight sweep and hit counts).
    """
    data, plan = load_dataset(data_dir)
    scanned = scan_all(data_dir, plan, data.boundary)
    failed = scanned[scanned["error"] != ""]
    if len(failed):
        log.warning("%d volumes could not be scanned", len(failed))
    data.wet_starts = collect_wet_starts(data_dir / "scan", scanned)
    train_dates = set(data.flights.loc[data.flights["train"], "date"])
    test_dates = set(data.flights.loc[~data.flights["train"], "date"])
    output: dict[str, Any] = {
        "generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")),
        "flights": len(data.flights),
        "train_days": len(train_dates),
        "test_days": len(test_dates),
        "volumes_scanned": len(scanned) - len(failed),
        "volumes_wet": int(data.wet_starts.size),
        "bounds": {
            "max_altitude_m": config.MAX_ALTITUDE_M,
            "max_speed_m_s": config.MAX_DRONE_SPEED,
            "max_site_distance_m": config.MAX_SITE_DISTANCE_M,
            "known_launch_sites": len(data.sites[0]),
        },
        "radars": {},
    }
    tables = []
    for site_id, site in config.RADARS.items():
        volumes = scanned.loc[(scanned["site"] == site_id) & (scanned["error"] == ""), "volume"]
        bags, rows = collect_bags(site_id, data_dir / "scan", list(volumes), data)
        if not trainable(bags):
            log.warning("%s: not enough data to train and test", site_id)
            continue
        model, record, bags = evaluate_path(bags, rows)
        summary = per_flight(bags, "model_hit").merge(
            per_flight(bags, "strict_hit").drop(columns=["sweeps_during", "sweeps_control"]),
            on="flight_id",
        )
        split = bags.groupby("flight_id")["train"].first().rename("train")
        tables.append(summary.merge(split, on="flight_id").assign(site=site_id))
        thresholds = score_thresholds(site_id, data_dir / "scan", list(volumes), data, model)
        timeline = replay_city(
            site_id, data_dir / "scan", list(volumes), data, model, thresholds=thresholds
        )
        rates = {t: alert_rate(timeline[t], train_dates) for t in thresholds}
        threshold, within_budget = pick_threshold(rates)
        if not within_budget:
            log.warning(
                "%s: no candidate threshold keeps training-day alerts within %.1f per hour; "
                "using the highest, %.5f (%.2f per hour)",
                site_id,
                config.TARGET_ALERTS_PER_HOUR,
                threshold,
                rates[threshold],
            )
        city = evaluate_city(timeline[threshold], data, train=False)
        record.update(
            {
                "model": model.to_dict(),
                "coverage": {
                    f"{tilt:.1f}": SectorCache(site, data.boundary, data.sites).coverage(tilt)
                    for tilt in config.LOWEST_TILTS[site_id]
                },
                "train_dates": sorted(day.isoformat() for day in train_dates),  # for replay
                "threshold": threshold,
                "threshold_within_budget": within_budget,
                "train_alerts_per_hour_by_threshold": {f"{t:.5f}": rates[t] for t in rates},
                "train_city": evaluate_city(timeline[threshold], data, train=True),
                "test_alerts_per_hour": alert_rate(timeline[threshold], test_dates),
                "test_city": city,
                "likelihood_ratio": city["likelihood_ratio"],
                "likelihood_ratio_ci95": city["likelihood_ratio_ci95"],
            }
        )
        output["radars"][site_id] = record
        log.info("%s: %s", site_id, json.dumps({k: v for k, v in record.items() if k != "model"}))
    if not output["radars"]:
        log.warning("No radar could be trained; %s was left as it was", results_dir / MODEL_FILE)
        return
    carried = write_model_file(results_dir / MODEL_FILE, output)
    if carried:
        log.warning(
            "%s was not trained in this run; its earlier model was kept in %s. The run "
            "totals and bounds at the top of that file describe this run only",
            "/".join(carried),
            MODEL_FILE,
        )
    write_flight_table(results_dir / FLIGHTS_FILE, tables, carried)


def run_sensitivity(data_dir: Path, results_dir: Path) -> None:
    """Measure how strong a return the pipeline needs in order to detect it.

    A synthetic point target is added to one path gate on every sweep taken
    while a flight was airborne, the model is refitted on the training days
    and scored on the test days. Repeating this at several strengths shows
    where detection would begin.

    Args:
        data_dir: Cache directory with flights, paths, plan and cached scans.
        results_dir: Receives ``model_sensitivity.json``.
    """
    data, plan = load_dataset(data_dir)
    scanned = scan_all(data_dir, plan, data.boundary)
    data.wet_starts = collect_wet_starts(data_dir / "scan", scanned)
    output: dict[str, Any] = {"generated_utc": iso_utc(pd.Timestamp.now(tz="UTC")), "radars": {}}
    for site_id in config.RADARS:
        volumes = scanned.loc[(scanned["site"] == site_id) & (scanned["error"] == ""), "volume"]
        levels = {}
        for dbz in config.SENSITIVITY_DBZ:
            bags, rows = collect_bags(site_id, data_dir / "scan", list(volumes), data, dbz)
            if not trainable(bags):
                break
            _, record, _ = evaluate_path(bags, rows)
            levels[f"{dbz:g}"] = {
                "test_auc": record["test_auc"],
                "test_auc_ci95": record["test_auc_ci95"],
                "test_rate_during": record["test_model_hit"]["rate_during"],
                "test_rate_control": record["test_model_hit"]["rate_control"],
                "likelihood_ratio": record["test_model_hit"]["likelihood_ratio"],
            }
            log.info("%s injected %g dBZ: %s", site_id, dbz, json.dumps(levels[f"{dbz:g}"]))
        if not levels:
            log.warning("%s: not enough data to train and test", site_id)
            continue
        output["radars"][site_id] = levels
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / "model_sensitivity.json").write_text(
        json.dumps(output, indent=2), encoding="utf-8"
    )
