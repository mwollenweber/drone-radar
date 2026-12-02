"""Static figures for the report."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from matplotlib.colors import LinearSegmentedColormap

from droneradar import config, geometry
from droneradar.extract import load_samples

plt.switch_backend("Agg")

log = logging.getLogger(__name__)

SURFACE = "#fcfcfb"
TEXT = "#0b0b0b"
TEXT_SECONDARY = "#52514e"
MUTED = "#898781"
GRID = "#e1e0d9"
AXIS = "#c3c2b7"
PERIOD_COLOURS = {"during": "#2a78d6", "prepost": "#eb6834", "ctrlday": "#1baf7a"}
PERIOD_LABELS = {
    "during": "Flight airborne",
    "prepost": "Hour before / after",
    "ctrlday": "Same hour, no-flight day",
}
SEQUENTIAL = LinearSegmentedColormap.from_list("seq_blue", ["#eaf1fb", "#2a78d6", "#0c2f5e"])
DIVERGING = LinearSegmentedColormap.from_list("div", ["#2a78d6", "#e1e0d9", "#e34948"])


def _style(axis: Axes, grid_axis: str = "y") -> None:
    """Apply the shared recessive axis styling."""
    axis.set_facecolor(SURFACE)
    for side in ("top", "right"):
        axis.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        axis.spines[side].set_color(AXIS)
    axis.tick_params(colors=TEXT_SECONDARY, labelsize=9, length=3, color=AXIS)
    axis.grid(axis=grid_axis, color=GRID, linewidth=0.8)
    axis.set_axisbelow(True)
    axis.title.set_color(TEXT)
    axis.xaxis.label.set_color(TEXT_SECONDARY)
    axis.yaxis.label.set_color(TEXT_SECONDARY)


def _save(figure: plt.Figure, path: Path) -> None:
    """Write a figure and close it."""
    figure.patch.set_facecolor(SURFACE)
    figure.savefig(path, dpi=160, bbox_inches="tight", facecolor=SURFACE)
    plt.close(figure)
    log.info("Wrote %s", path)


def plot_beam_geometry(table: pd.DataFrame, out: Path) -> None:
    """Show how high the lowest beam is where the sampled flights took place.

    Args:
        table: Per-flight results.
        out: Output image path.
    """
    figure, axes = plt.subplots(1, 2, figsize=(11, 4.2), sharey=True)
    for axis, (site_id, site) in zip(axes, config.RADARS.items(), strict=True):
        ranges = table[f"{site_id.lower()}_range_km"]
        slant = np.linspace(1e3, 100e3, 200)
        tilt, half = site.lowest_tilt_deg, site.beamwidth_deg / 2
        centre = geometry.beam_height_m(slant, tilt, site.antenna_msl_m)
        bottom = geometry.beam_height_m(slant, tilt - half, site.antenna_msl_m)
        top = geometry.beam_height_m(slant, tilt + half, site.antenna_msl_m)
        axis.fill_between(slant / 1e3, bottom, top, color="#2a78d6", alpha=0.18, linewidth=0)
        axis.plot(slant / 1e3, centre, color="#2a78d6", linewidth=2)
        axis.axvspan(ranges.min(), ranges.max(), color=MUTED, alpha=0.18, linewidth=0)
        axis.axhline(122, color=TEXT_SECONDARY, linewidth=1, linestyle=(0, (4, 3)))
        axis.text(2, 135, "122 m (400 ft)", color=TEXT_SECONDARY, fontsize=9)
        axis.text(
            ranges.mean(),
            1150,
            f"sampled flights\n{ranges.min():.0f}–{ranges.max():.0f} km",
            color=TEXT_SECONDARY,
            fontsize=9,
            ha="center",
            va="top",
        )
        axis.set_title(
            f"{site_id}: {tilt}° tilt, {site.beamwidth_deg}° beam", fontsize=11, loc="left"
        )
        axis.set_xlabel("Range from radar (km)")
        axis.set_xlim(0, 100)
        axis.set_ylim(0, 1200)
        _style(axis)
    axes[0].set_ylabel("Height above sea level (m)")
    figure.suptitle(
        "Lowest beam (centre line, 3 dB width shaded) under 4/3 earth propagation",
        fontsize=12,
        color=TEXT,
        x=0.01,
        ha="left",
    )
    figure.tight_layout()
    _save(figure, out)


def plot_hit_rates(summary: dict, out: Path) -> None:
    """Compare pooled hit rates during flights with both control rates.

    Args:
        summary: Contents of ``summary.json``.
        out: Output image path.
    """
    figure, axes = plt.subplots(2, 2, figsize=(11, 6.8), sharey="row")
    titles = {"strict": "Strict: isolated, path-consistent", "loose": "Loose: any moving echo"}
    for row, criterion in enumerate(("strict", "loose")):
        for col, site_id in enumerate(config.RADARS):
            axis = axes[row, col]
            pooled = summary["radars"][site_id]["pooled"][criterion]
            for i, period in enumerate(PERIOD_COLOURS):
                cell = pooled[period]
                rate = cell["rate"] or 0.0
                axis.bar(i, rate, width=0.55, color=PERIOD_COLOURS[period])
                axis.text(
                    i,
                    rate,
                    f"{rate:.1%}\n{cell['hits']}/{cell['sweeps']}",
                    ha="center",
                    va="bottom",
                    fontsize=9,
                    color=TEXT,
                )
            axis.set_xticks(range(3), [PERIOD_LABELS[p] for p in PERIOD_COLOURS], fontsize=9)
            axis.set_title(f"{site_id} · {titles[criterion]}", fontsize=11, loc="left")
            axis.yaxis.set_major_formatter(lambda value, _: f"{value:.0%}")
            axis.margins(y=0.25)
            _style(axis)
        axes[row, 0].set_ylabel("Doppler sweeps with a hit")
    figure.suptitle(
        "Hit rate while a drone was logged airborne vs. control false-alarm rates",
        fontsize=12,
        color=TEXT,
        x=0.01,
        ha="left",
    )
    figure.tight_layout()
    _save(figure, out)


def plot_paired(table: pd.DataFrame, out: Path) -> None:
    """Plot each flight's hit rate during the flight against its control rate.

    Args:
        table: Per-flight results.
        out: Output image path.
    """
    figure, axes = plt.subplots(1, 2, figsize=(10, 4.8))
    dry = table[table["dropped"].fillna("") == ""]
    for axis, site_id in zip(axes, config.RADARS, strict=True):
        prefix = site_id.lower()
        pairs = dry[(dry[f"{prefix}_sweeps_during"] > 0) & (dry[f"{prefix}_sweeps_prepost"] > 0)]
        axis.plot([0, 1], [0, 1], color=AXIS, linewidth=1)
        axis.scatter(
            pairs[f"{prefix}_rate_strict_prepost"],
            pairs[f"{prefix}_rate_strict_during"],
            s=46,
            color="#2a78d6",
            edgecolor=SURFACE,
            linewidth=1.5,
            alpha=0.9,
            clip_on=False,
            zorder=3,
        )
        axis.text(0.97, 0.9, "equal rates", color=MUTED, fontsize=9, ha="right", rotation=38)
        axis.set_xlim(0, 1)
        axis.set_ylim(0, 1)
        axis.set_aspect("equal")
        axis.set_xlabel("Hit rate, hour before / after")
        axis.set_ylabel("Hit rate, flight airborne")
        axis.set_title(f"{site_id}: {len(pairs)} flights", fontsize=11, loc="left")
        _style(axis, grid_axis="both")
    figure.suptitle(
        "Per-flight strict hit rate: airborne vs. control (points above the line favour detection)",
        fontsize=12,
        color=TEXT,
        x=0.01,
        ha="left",
    )
    figure.tight_layout()
    _save(figure, out)


def plot_timeline(table: pd.DataFrame, sweeps: pd.DataFrame, site_id: str, out: Path) -> None:
    """Lay every Doppler sweep on a time axis relative to takeoff.

    Args:
        table: Per-flight results.
        sweeps: Per-sweep results.
        site_id: Radar to draw.
        out: Output image path.
    """
    part = sweeps[
        (sweeps["site"] == site_id) & sweeps["has_velocity"] & (sweeps["window_id"] == "flight")
    ]
    flights = table.reset_index(drop=True)
    figure, axis = plt.subplots(figsize=(11, 0.26 * len(flights) + 1.6))
    takeoff = pd.to_datetime(flights["takeoff_utc"], utc=True)
    for row, flight in flights.iterrows():
        axis.barh(row, flight["duration_s"] / 60, left=0, height=0.7, color=GRID, zorder=1)
        mine = part[part["flight_id"] == flight["flight_id"]]
        minutes = (
            pd.to_datetime(mine["time_utc"], utc=True) - takeoff[row]
        ).dt.total_seconds() / 60
        hit = mine["n_strict"] > 0
        axis.scatter(minutes[~hit], [row] * int((~hit).sum()), s=7, color=MUTED, zorder=2)
        axis.scatter(
            minutes[hit],
            [row] * int(hit.sum()),
            s=46,
            color="#2a78d6",
            edgecolor=SURFACE,
            linewidth=1,
            zorder=3,
        )
    labels = [
        f"{t:%Y-%m-%d %H:%M}Z" + (f"  ({d})" if isinstance(d, str) and d else "")
        for t, d in zip(takeoff, flights["dropped"], strict=True)
    ]
    axis.set_yticks(range(len(flights)), labels, fontsize=8)
    axis.invert_yaxis()
    axis.set_xlim(-62, 95)
    axis.set_xlabel("Minutes from takeoff")
    axis.set_title(
        f"{site_id}: Doppler sweeps on the lowest two tilts (small dots) and strict hits "
        "(large dots); bar = logged flight",
        fontsize=11,
        loc="left",
    )
    _style(axis, grid_axis="x")
    figure.tight_layout()
    _save(figure, out)


def plot_example(table: pd.DataFrame, sweeps: pd.DataFrame, data_dir: Path, out: Path) -> None:
    """Draw the gates under one flight path on one sweep while it was airborne.

    The flight with the most strict hits while airborne on TMSY is shown, or
    the first usable flight if there are none.

    Args:
        table: Per-flight results.
        sweeps: Per-sweep results.
        data_dir: Cache directory holding ``extract/``.
        out: Output image path.
    """
    site_id = "TMSY"
    during = sweeps[
        (sweeps["site"] == site_id) & (sweeps["period"] == "during") & sweeps["has_velocity"]
    ]
    if during.empty:
        log.warning("No %s sweeps during any flight; skipping example figure", site_id)
        return
    pick = during.sort_values("n_strict", ascending=False).iloc[0].to_dict()
    data = load_samples(data_dir / "extract" / site_id / f"{pick['flight_id']}.npz")
    same = (data["volume"] == str(pick["volume"])) & (data["sweep"] == int(pick["sweep"]))
    i = int(np.flatnonzero(same)[0])
    rows, cols = int(data["n_radials"][i]), int(data["n_gates"][i])
    blocks = {name: data[name][i, :rows, :cols] for name in ("reflectivity", "velocity")}
    buffered = data["buffered"][i, :rows, :cols]
    azimuth = data["azimuth"][i, :rows]
    slant = data["slant"][i, :cols] / 1000
    takeoff = table.loc[table["flight_id"] == pick["flight_id"], "takeoff_utc"].iloc[0]
    figure, axes = plt.subplots(1, 2, figsize=(11, 4.4), sharey=True)
    settings = (
        ("reflectivity", "Reflectivity (dBZ)", SEQUENTIAL, -10, 50),
        ("velocity", "Radial velocity (m/s)", DIVERGING, -15, 15),
    )
    for axis, (name, label, cmap, low, high) in zip(axes, settings, strict=True):
        mesh = axis.pcolormesh(
            slant, azimuth, blocks[name], cmap=cmap, vmin=low, vmax=high, shading="nearest"
        )
        axis.contour(
            slant, azimuth, buffered.astype(float), levels=[0.5], colors=TEXT, linewidths=1.2
        )
        figure.colorbar(mesh, ax=axis, label=label, pad=0.02)
        axis.set_xlabel("Slant range (km)")
        axis.set_title(label, fontsize=11, loc="left")
        _style(axis, grid_axis="both")
        axis.grid(False)
    axes[0].set_ylabel("Azimuth (°)")
    figure.suptitle(
        f"{site_id} sweep at {pick['time_utc']} during the flight that took off {takeoff}; "
        "outline = buffered path gates, blank = censored",
        fontsize=11,
        color=TEXT,
        x=0.01,
        ha="left",
    )
    figure.tight_layout()
    _save(figure, out)


def run(data_dir: Path, results_dir: Path) -> None:
    """Draw every figure from the result tables.

    Args:
        data_dir: Cache directory.
        results_dir: Directory holding the result tables; figures go under
            ``plots/``.
    """
    table = pd.read_csv(results_dir / "flights.csv")
    sweeps = pd.read_csv(results_dir / "sweeps.csv")
    summary = json.loads((results_dir / "summary.json").read_text(encoding="utf-8"))
    out = results_dir / "plots"
    out.mkdir(parents=True, exist_ok=True)
    plot_beam_geometry(table, out / "beam_geometry.png")
    plot_hit_rates(summary, out / "hit_rates.png")
    plot_paired(table, out / "paired_rates.png")
    for site_id in config.RADARS:
        plot_timeline(table, sweeps, site_id, out / f"timeline_{site_id.lower()}.png")
    plot_example(table, sweeps, data_dir, out / "example_gates.png")
