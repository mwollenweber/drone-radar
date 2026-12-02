# drone-radar

An experiment: does public weather radar data show any detectable signature of
logged NOPD drone flights? Results and caveats are in [REPORT.md](REPORT.md).

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

`data/` holds the radar and flight caches (about 10 GB) and is gitignored. In
this checkout `data` and `.venv` are symlinks to `data.nosync` and
`.venv.nosync` so that iCloud Drive does not sync them.

## Running

Each step is a subcommand; `all` runs them in order.

| Step | What it does |
|------|--------------|
| `drone-radar verify` | Re-checks the data-source assumptions and stops if one fails |
| `drone-radar flights` | Fetches the flight log, samples 30 flights, caches their paths |
| `drone-radar radar` | Plans and downloads radar volumes for flight and control windows |
| `drone-radar extract` | Samples the gates under each path; screens for precipitation |
| `drone-radar analyze` | Scores hits and controls, runs the permutation tests |
| `drone-radar plots` | Draws the figures in `results/plots/` |

Outputs land in `results/`: `flights.csv` (one row per flight), `sweeps.csv`
(one row per scored radar sweep), `summary.json`, `verification.json` and
`plots/`.

## Live monitor

```bash
.venv/bin/drone-radar monitor
```

Polls the public radar bucket every two minutes for new KHDC and TMSY volumes
and prints an alert for each suspected drone flight over New Orleans (inside
the NOPD police district boundaries). Each alert gives the suspected location,
whether it is within 1 km of a spot the public log shows repeated NOPD
launches from, and a confidence.

**Read the confidence.** The backtest in [REPORT.md](REPORT.md#live-monitor)
found that these alerts are no more frequent near logged flights than in the
surrounding hour, and that the monitor raises dozens of alerts per hour. It
runs end to end, but it does not yet detect drones.

Options: `--once` (process what is available and exit), `--interval SECONDS`,
`--min-confidence P` and `--near-known-only` (filters on what is printed).
`drone-radar backtest` re-derives the calibration in
`results/monitor_calibration.json` from the experiment's cached volumes.

## Checks

```bash
.venv/bin/pytest
.venv/bin/ruff check
.venv/bin/ruff format --check
.venv/bin/pylint src tests
```

## Layout

- `src/droneradar/config.py`: sources, radar constants and the pre-registered
  detection thresholds
- `src/droneradar/timeutil.py`: UTC conversion
- `src/droneradar/geometry.py`: 4/3 earth beam model, path-to-gate mapping,
  radar equation
- `src/droneradar/flights.py`, `radar.py`, `extract.py`, `detect.py`,
  `plots.py`, `verify.py`: one module per pipeline step
- `src/droneradar/monitor.py`, `backtest.py`: the live monitor and its
  calibration against logged flights
