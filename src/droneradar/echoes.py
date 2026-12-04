"""The echoes behind the alerts: one radar's replay, and what its alerts look like.

The flight log cannot say what an alert with no logged flight under it is.
The radar data can say three things without a log: when and where such alerts
gather, whether the echo moved the way its own Doppler velocity says a single
object would, and whether the other radar saw something at the same place and
time. :mod:`droneradar.unlogged` uses these to sort the alerts no logged
flight explains.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

from droneradar import config, geometry
from droneradar.detect import hit_cells, paired_permutation
from droneradar.grids import SectorCache, sweep_hits
from droneradar.model import Dataset, Logistic, iter_sweeps
from droneradar.timeutil import LOCAL_TZ, iso_utc
from droneradar.tracking import Cluster, SweepHits, Tracker

_DAY_PARTS = (("night", 22, 5), ("morning", 5, 11), ("afternoon", 11, 17), ("evening", 17, 22))
_QUANTILES = (0.1, 0.5, 0.9)
# Columns of :func:`alert_table`, so a radar with no alert still gives a table
# with every column.
ALERT_COLUMNS = (
    "site",
    "time",
    "time_utc",
    "local_date",
    "local_hour",
    "month",
    "held_out",
    "lat",
    "lon",
    "peak_dbz",
    "radial_speed_m_s",
    "doppler_m_s",
    "track_speed_m_s",
    "range_rate_m_s",
    "sky_hits",
    "sweeps_hit",
    "sweeps_seen",
)


# --- One radar's replay, keeping the hits behind the alerts ----------------------
@dataclass(frozen=True)
class Watch:
    """One radar's replay over the cached scans.

    Attributes:
        site_id: Radar identifier.
        times: Time of every sweep that could hold a hit, Unix seconds.
        armed: Whether the tracker could alert at each sweep.
        hits: Gates over the monitor's score threshold on each sweep.
        strict: Gates meeting the original strict rule on each sweep, inside
            the flight envelope.
        alerts: Every alert raised.
        alert_sweep: Index of the sweep each alert was raised on.
        view: Latitudes and longitudes of the gates inside the envelope.
    """

    site_id: str
    times: np.ndarray
    armed: np.ndarray
    hits: list[SweepHits]
    strict: list[SweepHits]
    alerts: list[Cluster]
    alert_sweep: list[int]
    view: tuple[np.ndarray, np.ndarray]

    def armed_hours(self, keep: np.ndarray | None = None) -> float:
        """Hours the tracker was armed.

        Args:
            keep: Optional mask over sweeps; a gap counts when the sweep that
                ends it is kept.

        Returns:
            Armed hours, leaving out gaps longer than the tracker's reset gap,
            as :func:`droneradar.model.alert_totals` does.
        """
        index = np.flatnonzero(self.armed)
        gaps = np.diff(self.times[index])
        counted = gaps <= config.TRACKER_RESET_GAP_S
        if keep is not None:
            counted &= keep[index[1:]]
        return float(gaps[counted].sum() / 3600.0)


def watch(
    site_id: str, record: dict[str, Any], scan_dir: Path, volumes: list[str], data: Dataset
) -> Watch:
    """Replay one radar as :func:`droneradar.model.replay_city` does, keeping the hits.

    Args:
        site_id: Radar identifier.
        record: The radar's entry in the model file.
        scan_dir: Directory of cached scans.
        volumes: Volume names for this radar.
        data: Flights, paths and exclusions, with the wet times set.

    Returns:
        The replay.
    """
    site = config.RADARS[site_id]
    cache = SectorCache(site, data.boundary, data.sites)
    model, threshold = Logistic.from_dict(record["model"]), float(record["threshold"])
    tracker, previous = Tracker(), 0.0
    times: list[float] = []
    armed: list[bool] = []
    hits: list[SweepHits] = []
    strict: list[SweepHits] = []
    alerts: list[Cluster] = []
    alert_sweep: list[int] = []
    view: dict[float, tuple[np.ndarray, np.ndarray]] = {}
    everywhere = np.ones(1)
    for grid, features, usable, _ in iter_sweeps(scan_dir, site_id, volumes, data.wet_starts):
        sector, eligible = cache.get(grid.tilt, grid.refl.shape) or (None, None)
        if eligible is None or not eligible.any():
            continue  # as in model.replay_city: a tilt with no gate in the envelope is not a sweep
        view.setdefault(grid.tilt, (sector.lat[eligible], sector.lon[eligible]))
        if grid.time - previous > config.TRACKER_RESET_GAP_S:
            tracker = Tracker()
        previous = grid.time
        scores = np.where(usable & eligible, model.score(features), 0.0)
        hits.append(sweep_hits(grid, sector, scores > threshold))
        clusters = tracker.add(hits[-1])
        armed.append(tracker.armed(grid.time))
        raised = tracker.new_alerts(clusters) if armed[-1] else []
        alerts.extend(raised)
        alert_sweep.extend([len(times)] * len(raised))
        times.append(grid.time)
        rule = hit_cells(grid.refl, grid.velocity, eligible, everywhere)["strict"]
        strict.append(sweep_hits(grid, sector, rule))
    parts = list(view.values())
    return Watch(
        site_id,
        np.array(times),
        np.array(armed, bool),
        hits,
        strict,
        alerts,
        alert_sweep,
        (
            np.concatenate([part[0] for part in parts]) if parts else np.empty(0),
            np.concatenate([part[1] for part in parts]) if parts else np.empty(0),
        ),
    )


# --- Does the other radar see the same thing? --------------------------------------
def _in_view(hits: SweepHits, view: tuple[np.ndarray, np.ndarray]) -> np.ndarray:
    """Mark the hits that lie where another radar has a gate inside the envelope."""
    if hits.lat.size == 0 or view[0].size == 0:
        return np.zeros(hits.lat.size, dtype=bool)
    north = (hits.lat[:, None] - view[0][None, :]) * 110_850.0
    east = (hits.lon[:, None] - view[1][None, :]) * 111_320.0 * np.cos(np.radians(config.CITY_LAT))
    return (np.hypot(north, east) <= config.CROSS_RADAR_MATCH_M).any(axis=1)


def _partnered(hits: SweepHits, keep: np.ndarray, other: SweepHits, reach: float) -> int:
    """Count the kept hits that have a hit from another radar's sweep within reach."""
    if not keep.any() or other.lat.size == 0:
        return 0
    north = (hits.lat[keep][:, None] - other.lat[None, :]) * 110_850.0
    east = (
        (hits.lon[keep][:, None] - other.lon[None, :])
        * 111_320.0
        * np.cos(np.radians(config.CITY_LAT))
    )
    return int((np.hypot(north, east) <= reach).any(axis=1).sum())


def coincidence(
    first: Watch, second: Watch, kind: str, clear_sky_only: bool = False
) -> dict[str, Any]:
    """Count one radar's hits that the other radar confirms, against chance.

    A hit is confirmed when the other radar has a hit close by on its sweep
    nearest in time, no more than :data:`config.CROSS_RADAR_MAX_GAP_S` away.
    Close means :data:`config.CROSS_RADAR_MATCH_M` plus as far as a drone at
    :data:`config.MAX_DRONE_SPEED` flies in the time between the two sweeps.
    Chance is measured by
    pairing each sweep with the other radar's sweep from 20 to 60 minutes
    earlier or later: echo that is simply common that day is still there, a
    passing object is not. An object that stays put for longer than 20
    minutes is counted as chance, so this understates what is shared.

    Args:
        first: The radar whose hits are tested.
        second: The radar that may confirm them.
        kind: ``"hits"`` for gates over the model threshold, ``"strict"`` for
            the original strict rule.
        clear_sky_only: Use only the first radar's sweeps with no more than
            :data:`config.CROWDED_SKY_HITS` gates over the model threshold,
            where a hit can still be one object.

    Returns:
        Hits in common view, the share confirmed at the true time and at the
        shifted times, their ratio, and a paired permutation test across
        local dates.
    """
    mine: list[SweepHits] = getattr(first, kind)
    theirs: list[SweepHits] = getattr(second, kind)
    away = [minutes * 60.0 for minutes in config.CROSS_RADAR_SHIFTS_MIN]
    shifts = [0.0, *away, *(-shift for shift in away)]
    seen = [_in_view(hits, second.view) for hits in mine]
    days = [datetime.fromtimestamp(moment, LOCAL_TZ).date() for moment in first.times]
    tally: dict[Any, np.ndarray] = {}
    if second.times.size >= 2:
        for k, hits in enumerate(mine):
            crowded = first.hits[k].lat.size > config.CROWDED_SKY_HITS
            if not seen[k].any() or (clear_sky_only and crowded):
                continue
            for s, shift in enumerate(shifts):
                nearest, gap = geometry.nearest_index(second.times, [first.times[k] + shift])
                if gap[0] > config.CROSS_RADAR_MAX_GAP_S:
                    continue
                reach = config.CROSS_RADAR_MATCH_M + config.MAX_DRONE_SPEED * float(gap[0])
                day = tally.setdefault(days[k], np.zeros((len(shifts), 2)))
                day[s] += (
                    _partnered(hits, seen[k], theirs[int(nearest[0])], reach),
                    seen[k].sum(),
                )
    if not tally:
        return {"hits_in_common_view": 0}
    total = np.sum(list(tally.values()), axis=0)
    true_share = total[0, 0] / max(total[0, 1], 1)
    shifted_share = total[1:, 0].sum() / max(total[1:, 1].sum(), 1)
    paired = [
        (day[0, 0] / day[0, 1], day[1:, 0].sum() / day[1:, 1].sum())
        for day in tally.values()
        if day[0, 1] > 0 and day[1:, 1].sum() > 0
    ]
    return {
        "hits_in_common_view": int(total[0, 1]),
        "confirmed": int(total[0, 0]),
        "confirmed_share": float(true_share),
        "confirmed_share_shifted": float(shifted_share),
        "shifted_shares": (total[1:, 0] / np.maximum(total[1:, 1], 1)).round(4).tolist(),
        "ratio": float(true_share / shifted_share) if shifted_share > 0 else float("nan"),
        "by_date": paired_permutation(
            np.array([pair[0] for pair in paired]), np.array([pair[1] for pair in paired])
        ),
    }


# --- What the unattributed alerts look like ----------------------------------------
def alert_table(watched: Watch, train_dates: set[Any]) -> pd.DataFrame:
    """Lay one radar's alerts out as a table.

    Args:
        watched: The radar's replay.
        train_dates: Local dates the radar's model was fitted on.

    Returns:
        One row per alert. ``doppler_m_s`` is the mean signed radial velocity
        of the supporting hits and ``range_rate_m_s`` is how fast the hits
        actually moved away from the radar between sweeps; for one object on
        a steady course the two agree. ``sky_hits`` is the number of gates
        over the score threshold on the sweep that raised the alert.
    """
    site = config.RADARS[watched.site_id]
    rows = []
    for alert, sweep in zip(watched.alerts, watched.alert_sweep, strict=True):
        local = datetime.fromtimestamp(alert.time, LOCAL_TZ)
        bearing = geometry.azimuth_range(site.latitude, site.longitude, alert.lat, alert.lon)[0][0]
        rows.append(
            {
                "site": watched.site_id,
                "time": alert.time,
                "time_utc": iso_utc(pd.Timestamp(alert.time, unit="s", tz="UTC")),
                "local_date": local.date(),
                "local_hour": local.hour,
                "month": local.month,
                "held_out": local.date() not in train_dates,
                "lat": alert.lat,
                "lon": alert.lon,
                "peak_dbz": alert.peak_dbz,
                "radial_speed_m_s": alert.mean_speed,
                "doppler_m_s": alert.radial_velocity,
                "track_speed_m_s": alert.track_speed,
                "range_rate_m_s": alert.track_speed
                * np.cos(np.radians(alert.track_heading - bearing)),
                "sky_hits": int(watched.hits[sweep].lat.size),
                "sweeps_hit": alert.sweeps_hit,
                "sweeps_seen": alert.sweeps_seen,
            }
        )
    return pd.DataFrame(rows, columns=list(ALERT_COLUMNS))


def _day_part(hour: int) -> str:
    """Name the part of the local day an hour falls in."""
    for name, start, end in _DAY_PARTS:
        if (start <= hour < end) if start < end else (hour >= start or hour < end):
            return name
    return ""


def rates_by(alerts: pd.DataFrame, watches: list[Watch], key: str) -> dict[str, Any]:
    """Alerts per armed hour, split by part of the day or by month.

    Args:
        alerts: Alerts to count.
        watches: The replays the alerts came from, for the armed hours.
        key: ``"day_part"`` or ``"month"``.

    Returns:
        For each group the alerts, armed hours and rate, and a chi-square
        test of one rate for all groups.
    """
    hours: dict[Any, float] = {}
    for watched in watches:
        local = [datetime.fromtimestamp(moment, LOCAL_TZ) for moment in watched.times]
        group = np.array([_day_part(m.hour) if key == "day_part" else m.month for m in local])
        for name in np.unique(group):
            hours[name] = hours.get(name, 0.0) + watched.armed_hours(group == name)
    column = alerts["local_hour"].map(_day_part) if key == "day_part" else alerts["month"]
    counts = column.value_counts()
    names = [name for name, spent in hours.items() if spent > 0]
    seen = np.array([int(counts.get(name, 0)) for name in names], dtype=float)
    spent = np.array([hours[name] for name in names])
    test = (
        stats.chisquare(seen, seen.sum() * spent / spent.sum())
        if len(names) > 1 and seen.sum() > 0
        else None
    )
    return {
        "groups": {
            str(name): {
                "alerts": int(count),
                "armed_hours": round(float(hour), 1),
                "per_hour": round(float(count / hour), 3),
            }
            for name, count, hour in zip(names, seen, spent, strict=True)
        },
        "p_same_rate": float(test.pvalue) if test is not None else float("nan"),
    }


def hot_spots(alerts: pd.DataFrame, top: int = 10) -> dict[str, Any]:
    """Find the places alerts keep coming back to.

    Args:
        alerts: Alerts with ``lat``, ``lon``, ``local_date`` and ``site``.
        top: How many places to list.

    Returns:
        The busiest cells of a grid about one cluster radius across, with
        their alert counts and the number of distinct days, and the share of
        all alerts that fall in them.
    """
    if alerts.empty:
        return {"cells": [], "share_in_listed_cells": 0.0}
    step_lat = config.CLUSTER_RADIUS_M / 110_850.0
    step_lon = config.CLUSTER_RADIUS_M / (111_320.0 * np.cos(np.radians(config.CITY_LAT)))
    cells = alerts.assign(
        cell_lat=np.round(alerts["lat"] / step_lat), cell_lon=np.round(alerts["lon"] / step_lon)
    ).groupby(["cell_lat", "cell_lon"])
    table = cells.agg(
        alerts=("lat", "size"),
        days=("local_date", "nunique"),
        lat=("lat", "mean"),
        lon=("lon", "mean"),
        radars=("site", lambda s: "/".join(sorted(set(s)))),
    ).sort_values("alerts", ascending=False)
    listed = table.head(top)
    return {
        "cells_with_an_alert": len(table),
        "cells": [
            {
                "lat": round(float(r.lat), 4),
                "lon": round(float(r.lon), 4),
                "alerts": int(r.alerts),
                "days": int(r.days),
                "radars": r.radars,
            }
            for r in listed.itertuples()
        ],
        "share_in_listed_cells": float(listed["alerts"].sum() / len(alerts)),
    }


def steady_course(alerts: pd.DataFrame) -> pd.Series:
    """Mark the alerts whose echo moved the way its Doppler velocity says.

    Args:
        alerts: Alerts with ``doppler_m_s``, ``radial_speed_m_s`` and
            ``range_rate_m_s``.

    Returns:
        True where every supporting hit moves the same way along the beam and
        the hits' movement between sweeps matches that velocity within
        :data:`config.KINEMATIC_TOLERANCE_M_S`. False where either velocity
        is unknown.
    """
    one_way = alerts["doppler_m_s"].abs() >= 0.9 * alerts["radial_speed_m_s"]
    gap = (alerts["doppler_m_s"] - alerts["range_rate_m_s"]).abs()
    return one_way & (gap <= config.KINEMATIC_TOLERANCE_M_S)


def motion(alerts: pd.DataFrame) -> pd.Series:
    """Sort alerts by how their echo behaved over the sweeps that support them.

    Args:
        alerts: Alerts with ``doppler_m_s``, ``radial_speed_m_s`` and
            ``range_rate_m_s``.

    Returns:
        ``"steady course"`` where :func:`steady_course` holds: one object
        flying slowly in a straight line would look like this. ``"stream"``
        where every hit moves the same way along the beam but the echo stays
        put: scatterers carried through one spot, not one object.
        ``"back and forth"`` where the hits move both ways: a loitering drone
        or a circling bird would look like this, and so would noise.
    """
    one_way = alerts["doppler_m_s"].abs() >= 0.9 * alerts["radial_speed_m_s"]
    kind = np.where(steady_course(alerts), "steady course", np.where(one_way, "stream", ""))
    return pd.Series(np.where(kind == "", "back and forth", kind), index=alerts.index)


def kinematics(alerts: pd.DataFrame) -> dict[str, Any]:
    """Compare each alert's Doppler velocity with how its echo moved.

    Every hit has a radial speed of at least :data:`config.HIT_MIN_ABS_VELOCITY`,
    yet a cluster is hits that stay within one cluster radius for several
    sweeps. One object on a steady course cannot do both unless it is slow.
    What is left is an object that turns back on itself (a loitering drone, a
    circling bird), different objects passing one spot, or echo that is not a
    flying object.

    Args:
        alerts: Alerts with ``doppler_m_s``, ``radial_speed_m_s`` and
            ``range_rate_m_s``.

    Returns:
        The share of alerts whose hits all move the same way along the beam,
        the share whose movement matches their Doppler velocity within
        :data:`config.KINEMATIC_TOLERANCE_M_S`, and the rank correlation
        between the two velocities.
    """
    known = alerts.dropna(subset=["doppler_m_s", "range_rate_m_s"])
    if known.empty:
        return {"alerts": 0}
    one_way = known["doppler_m_s"].abs() >= 0.9 * known["radial_speed_m_s"]
    matches = (known["doppler_m_s"] - known["range_rate_m_s"]).abs() <= (
        config.KINEMATIC_TOLERANCE_M_S
    )
    rank = stats.spearmanr(known["doppler_m_s"], known["range_rate_m_s"])
    return {
        "alerts": len(known),
        "share_hits_all_one_way": float(one_way.mean()),
        "share_movement_matches_doppler": float(matches.mean()),
        "share_one_way_and_matching": float((one_way & matches).mean()),
        "doppler_vs_movement_spearman": float(rank.statistic) if len(known) > 2 else float("nan"),
        "doppler_vs_movement_p": float(rank.pvalue) if len(known) > 2 else float("nan"),
    }


def by_date(alerts: pd.DataFrame, watched: Watch) -> dict[str, Any]:
    """Measure how far one radar's alerts bunch on a few dates, and why.

    Args:
        alerts: The radar's alerts.
        watched: The radar's replay.

    Returns:
        The share of alerts on the busiest tenth of dates, and the rank
        correlation across dates between alerts per armed hour and the mean
        number of gates over threshold per sweep anywhere in the watched
        area. A high correlation means alerts follow a condition that fills
        the whole area, not individual aircraft.
    """
    day = np.array([datetime.fromtimestamp(moment, LOCAL_TZ).date() for moment in watched.times])
    lit = np.array([hits.lat.size for hits in watched.hits], dtype=float)
    counts = alerts["local_date"].value_counts()
    rows = []
    for date in np.unique(day):
        mask = day == date
        hours = watched.armed_hours(mask)
        if hours > 0:
            rows.append((int(counts.get(date, 0)), hours, float(lit[mask].mean())))
    table = np.array(rows)
    if len(table) < 3 or table[:, 0].sum() == 0:
        return {"dates": len(table)}
    busiest = np.sort(table[:, 0])[::-1][: max(round(len(table) / 10), 1)]
    rank = stats.spearmanr(table[:, 0] / table[:, 1], table[:, 2])
    return {
        "dates": len(table),
        "dates_with_an_alert": int((table[:, 0] > 0).sum()),
        "share_on_busiest_tenth_of_dates": float(busiest.sum() / table[:, 0].sum()),
        "rate_vs_lit_gates_spearman": float(rank.statistic),
        "rate_vs_lit_gates_p": float(rank.pvalue),
        "lit_gates_per_sweep": {
            f"p{round(q * 100)}": float(np.quantile(lit, q)) for q in (0.5, 0.9, 0.99)
        },
    }


def describe(alerts: pd.DataFrame, watches: list[Watch], data: Dataset) -> dict[str, Any]:
    """Describe a set of alerts: when, where, how strong and how fast.

    Args:
        alerts: The alerts.
        watches: The replays they came from.
        data: For the known launch sites.

    Returns:
        Rates by part of day and month, the places that recur, quantiles of
        echo strength and speed, the share near a known launch site, how the
        alerts bunch by date, whether their movement matches their Doppler
        velocity, and how many were raised under a crowded sky.
    """
    to_site = np.full(len(alerts), np.inf)
    for lat, lon in zip(*data.sites, strict=True):
        to_site = np.minimum(
            to_site, geometry.local_distance_m(lat, lon, alerts["lat"], alerts["lon"])
        )
    record: dict[str, Any] = {
        "alerts": len(alerts),
        "by_day_part": rates_by(alerts, watches, "day_part"),
        "by_month": rates_by(alerts, watches, "month"),
        "places": hot_spots(alerts),
        "share_within_1km_of_known_site": float((to_site <= config.KNOWN_SITE_NEAR_M).mean())
        if len(alerts)
        else float("nan"),
    }
    record["kinematics"] = kinematics(alerts)
    record["by_date"] = {
        watched.site_id: by_date(alerts[alerts["site"] == watched.site_id], watched)
        for watched in watches
    }
    if len(alerts):
        crowded = alerts["sky_hits"] > config.CROWDED_SKY_HITS
        record["crowded_sky"] = {
            "alerts_under_crowded_sky": int(crowded.sum()),
            "alerts_under_clear_sky": int((~crowded).sum()),
            "share_crowded": float(crowded.mean()),
        }
    for column in ("peak_dbz", "radial_speed_m_s", "track_speed_m_s", "sky_hits"):
        values = alerts[column].dropna()
        record[column] = (
            {f"p{round(q * 100)}": float(np.quantile(values, q)) for q in _QUANTILES}
            if len(values)
            else {}
        )
    return record
