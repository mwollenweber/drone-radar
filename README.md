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
and prints an alert for each suspected drone flight over New Orleans. Each
alert gives the suspected location, a height range, velocity and direction,
whether a known NOPD launch site is within 1 km, and a confidence. Alerts are
also appended to `data/monitor/alerts.csv`.

On a fresh start it reads the previous two hours of volumes, because it
cannot alert until each gate has a baseline and the tracker has a quiet
period to compare against. The status line names any radar that is still
building history. A volume that fails to download is retried on later polls,
and a failed poll does not stop the monitor.

Detection is suspended for 30 minutes after a volume with precipitation over
the city, on both radars. Rain cannot be seen coming, so when it arrives any
alert from the 30 minutes before it is printed again as `WITHDRAWN` and
logged as a second row in `alerts.csv`.

A suspected flight must fit the flight envelope: inside the NOPD police
district boundary, within 3,250 m of a known launch site, low enough for the
radar beam to reach below 1,097 ft (400 ft above the city's tallest building),
and moving no faster than 20 m/s.

**Read the confidence.** The held-out test in
[REPORT.md](REPORT.md#full-log-retest-and-live-monitor) found no usable
detection on either radar. The monitor raises about 0.7 alerts per hour per
radar, and almost none of them fall on a logged flight. Neither radar's
held-out likelihood ratio is distinguishable from 1, so the confidence is the
base rate of logged flights near the spot: at most 1.11% on the log as of
2026-12-02, which is labelled "very low". The label is computed, not fixed,
and would change if the log or a rebuilt model did.

Options: `--once` (process what is available and exit), `--interval SECONDS`,
`--min-confidence P` and `--near-known-only` (filters on what is printed).
`drone-radar --radars KHDC monitor` scores one radar. The other is still
downloaded and read for precipitation, because the model was calibrated with
rain on either radar holding detection.

The monitor keeps its own copy of the flight log in
`data/monitor/flight_log.csv` and refreshes it once a day. If the number of
known launch sites no longer matches the model file, it logs a warning,
because the area it watches then differs from the one the threshold was
calibrated on.

### Replaying old radar

The monitor itself only reads new volumes. To run its alert rule (the same
model, threshold and cluster tracker) over the radar already cached for the
logged flights, and count the alerts and the flights they fall on:

```bash
.venv/bin/drone-radar --data-dir data/full replay
```

It needs the scans cached by the `model` step and writes
`results/monitor_replay.json` and `results/monitor_replay_flights.csv`. A
flight counts as alerted when an alert is raised within 750 m of its path
while it is airborne; alerts in the 13 minutes after landing and in the
control hour either side are counted separately. Read the held-out counts:
training-day flights were used to fit the model and its threshold. Which days
were training days is read from the model file, so the replay needs a model
file written by the current `model` step.

### Allowing for unlogged aircraft, and looking for rotor blades

The flight log lists NOPD's flights, not everything in the air. Two steps
re-read the cached scans with that in mind:

```bash
.venv/bin/drone-radar --data-dir data/full unlogged
.venv/bin/drone-radar --data-dir data/full blades
```

`unlogged` needs the model file and the `model` step's per-flight table
(`results/model_flights.csv`). It counts
each alert once against the flights that could explain it, tests whether
alerts follow logged flights more than chance, bounds how much unlogged
objects could be hiding, and describes the alerts nothing explains. It writes
`results/unlogged.json` and `results/unlogged_alerts.csv`. The bound on hidden
objects uses `results/model_sensitivity.json` only if the `sensitivity` step ran
after the `model` step; otherwise it is left out with a warning. Values that are
infinite or undefined are written as `null`. `blades` asks
whether echoes under a flight path are spectrally wider while the flight is
airborne, the one trace rotor blades could leave in this data, and writes
`results/blade_signature.json`.

### Slow drones and KHDC's surveillance sweeps

Two more steps test what the detector never reads:

```bash
.venv/bin/drone-radar --data-dir data/full slow
.venv/bin/drone-radar --data-dir data/full --volume-dir data polar
```

`slow` repeats the path test with the speed floor removed, for drones that
hover or fly across the beam: once for echo slower than 1 m/s and once for
0 to 20 m/s. It needs the cached scans and writes `results/slow_echo.json`.

`polar` reads the surveillance cut of KHDC's two lowest tilts from the raw
volumes (every raw KHDC volume is read the first time; the result is cached
under `data/full/polar/`). That cut carries reflectivity free of range
folding, the dual-polarisation moments, and the radar's record of where its
clutter and point-target filters acted. The step repeats the path test on
them, then repeats it with every flight given another flight's path as a
control, and writes `results/surveillance_cut.json`.

Neither finds a usable detection. `polar` finds one weak, unconfirmed trace:
the point-target filter fires slightly more often under a flight's own path
while it is airborne. See
[REPORT.md](REPORT.md#slow-drones-surveillance-sweeps-and-other-radar-sources),
which also covers raw pulse data and other radar sources.
[docs/faa-records-request.md](docs/faa-records-request.md) is a draft request
for the FAA's airport radar recordings.

### FAA terminal-track trial

A different radar: the FAA's own, at the airport. The FAA's SWIM Cloud
Distribution Service (SCDS) publishes, free and live, what each
approach-control radar system is tracking: the TAIS service of the STDDS
product. An NOPD drone has no transponder, so it could be in that feed only as
a record with no beacon code. Whether the feed carries such records for New
Orleans, and whether the airport's radar forms them on a small drone 6 to
32 km away, is not known. This trial records the feed for a day or two to
find out. **It has not yet been run against the live feed.**

It needs a free SCDS account (<https://portal.swim.faa.gov/home>) with a
subscription to product STDDS, service TAIS, filtered to facility `MSY` if the
portal offers a filter. The subscription's connection details go in a file
that stays out of git:

```
SCDS_HOST=tcps://ems2.swim.faa.gov:55443
SCDS_VPN=STDDS
SCDS_USERNAME=...
SCDS_PASSWORD=...
SCDS_QUEUE=...
```

Recording needs Solace's client (`pip install solace-pubsubplus`) and nothing
else this package depends on, so it can run from a small environment of its
own:

```bash
python -m droneradar.swim trust
python -m droneradar.swim record --env scds.env --hours 48
python -m droneradar.swim summary
python -m droneradar.swim match
```

- `trust` splits this machine's root certificates into the `trust/` folder
  the connection is verified against. The server's certificate is always
  checked.
- `record` keeps every record from the facility that lies over the city, in
  hourly files under `tais/`. Beside them it writes `status.json` (each
  minute: messages by kind, facility and topic, records kept by kind),
  `record.log`, and the first raw messages of each kind under `samples/`. It
  stops on Ctrl-C, after `--hours`, or after `--max-gb` (50 by default) has
  arrived, which matters if the subscription could not be filtered and the
  whole national feed comes in.
- `summary` counts the records by kind: tracked or not, transponder or not.
- `match` downloads the logged flights of the recorded period and counts the
  records with no transponder within 750 m of each flight's path while it
  was airborne, against the same path in the hour around it. Only time the
  recorder was receiving counts. NOPD posts flights late, so run it again
  once the flights of the recorded days appear.

Things to know before running it:

- Solace's client sends the login name and computer name of whoever runs it
  to the broker when it connects. No setting was found that stops it.
- The layout of the messages was taken from a public third-party client, not
  from the FAA's schema. The saved samples are there to check it against.
- A record with no position is counted and sampled but not stored.
- A record with no logged flight is not noise. It may be an aircraft the log
  does not list.

### Rebuilding the model

The monitor loads `results/monitor_model.json`. To rebuild it from every
logged flight (about 56 GB of radar):

```bash
.venv/bin/drone-radar --data-dir data/full --volume-dir data flights --all-flights
.venv/bin/drone-radar --data-dir data/full --volume-dir data radar --no-control-days
.venv/bin/drone-radar --data-dir data/full --volume-dir data envelope
.venv/bin/drone-radar --data-dir data/full --volume-dir data model
.venv/bin/drone-radar --data-dir data/full --volume-dir data sensitivity
```

With `--radars`, `model` scans and trains only the radars named, and counts
rain only from their volumes. A radar that is left out, or that has too
little data, keeps the record it already has in `monitor_model.json`, marked
`carried_from_utc`; the totals and bounds at the top of the file then describe
the latest run only.

## Checks

```bash
.venv/bin/pytest
.venv/bin/ruff check
.venv/bin/ruff format --check
.venv/bin/pylint src tests
```

## Layout

- `src/droneradar/config.py`: sources, radar constants, the pre-registered
  detection thresholds, and the later monitor and model settings (the module
  docstring says which are which)
- `src/droneradar/timeutil.py`: UTC conversion
- `src/droneradar/geometry.py`: 4/3 earth beam model, path-to-gate mapping,
  radar equation
- `src/droneradar/flights.py`, `radar.py`, `extract.py`, `detect.py`,
  `plots.py`, `verify.py`: one module per pipeline step
- `src/droneradar/monitor.py`, `tracking.py`: the live monitor and its
  cluster tracker
- `src/droneradar/replay.py`: the monitor's alert rule replayed over cached
  radar
- `src/droneradar/grids.py`, `model.py`: per-gate features, the trained
  detector and its held-out test
- `src/droneradar/envelope.py`: flight bounds measured from the logged paths
- `src/droneradar/unlogged.py`, `echoes.py`: the evaluation that treats echoes
  with no logged flight as unexplained, and the label-free checks on them
- `src/droneradar/blades.py`: the spectrum-width check for rotor blades
- `src/droneradar/slow.py`: the path test with the speed floor removed
- `src/droneradar/polar.py`: KHDC's surveillance sweeps: reflectivity,
  dual-polarisation moments and the clutter-filter record
- `src/droneradar/tais.py`, `swim.py`: the FAA terminal-track trial: reading
  the feed, and the summary and comparison with logged flights
- `docs/`: a draft records request for the FAA's airport radar recordings
