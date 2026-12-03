# Do NOPD drone flights show up in public weather radar data?

Analysis run: 2026-12-02T16:09:25Z. All times in this report are UTC, ISO 8601.

## Result

This section is the original 30-flight experiment. A later retest on all 769
logged flights, with a trained model, reached the same conclusion; see
[Full-log retest and live monitor](#full-log-retest-and-live-monitor).

**Null.** On the pre-registered primary comparison, neither radar shows a
drone signature. Path-consistent moving point echoes appear over the logged
flight paths about as often when no drone is logged as when one is.

| Radar | Flights | Hit rate, drone airborne | False-alarm rate, hour before/after | Paired permutation p (one-sided / two-sided) |
|-------|--------:|-------------------------:|------------------------------------:|---------------------------------------------:|
| KHDC  | 26 | 32.7% (70 of 214 sweeps) | 28.9% (173 of 598 sweeps) | 0.27 / 0.53 |
| TMSY  | 23 | 39.3% (95 of 242 sweeps) | 37.8% (247 of 653 sweeps) | 0.13 / 0.27 |

A "hit" is a Doppler sweep with at least one gate meeting the strict
criterion defined under [Method](#method). False-alarm rates of 29% to 40%
mean the detector fires on background echo roughly one sweep in three, so it
could not single out a drone even if one were contributing.

One secondary comparison on KHDC is nominally significant (flight versus the
same hour on no-flight days, p = 0.007 one-sided). It is not evidence of drone
detection, for the reasons given under [Inference](#inference).

## Method

1. **Flights.** 30 flights were drawn from the 437 that lasted at least 10
   minutes and appear in both the Socrata log and the ArcGIS path layer. The
   draw was random without replacement, weighted by path length, seed
   `20261202`. Full path geometry was fetched for those 30 only.
2. **Radar.** For each flight, every KHDC and TMSY volume from 60 minutes
   before takeoff to 60 minutes after landing, plus the flight's own
   clock-time window on the three nearest local calendar days with no logged
   flight (1 to 13 days away, median 2). 120 windows, 1,900 volumes, 9.87 GB.
3. **Precipitation screen.** A window is wet if any volume has more than 1%
   of the gates within 25 km of 29.95, -90.07 at or above 20 dBZ on the sweep
   whose beam centre passes nearest 2 km (with correlation coefficient at or
   above 0.95 where the sweep carries it). KHDC decided 119 of 120 windows.
4. **Gate mapping.** Each path is densified to 50 m, converted to azimuth and
   surface distance with a WGS84 geodesic, then to slant range with a 4/3
   earth model at each sweep's elevation. The gates touched are buffered by
   one gate and one radial. Sweeps used: the lowest two tilts, which are
   0.3 and 0.5 degrees on KHDC and 0.3 and 1.0 degrees on TMSY.
5. **Hit definition (strict).** A gate inside the buffered mask with all of:
   reflectivity from -5 to 30 dBZ; absolute radial velocity of at least 1 m/s;
   radial speed no more than 20 m/s times the path's radial alignment near
   that gate, plus 1 m/s; and at most 3 of its 8 neighbours within 6 dB of it
   (point-like). The **loose** criterion keeps only the first two tests.
6. **Controls.** (a) The same gates in the hour before takeoff and the hour
   after landing, leaving out any sweep taken while another logged flight was
   airborne. (b) The same gates at the same local hour on no-flight days.
7. **Test.** Per flight, hit rate while airborne minus hit rate in the
   control. Sign-flip paired permutation test across flights, 99,999
   resamples, seed `20261202`, per radar.

Thresholds were committed (`7156aa2`) before any radar volume was sampled. A
threshold-free secondary statistic (mean strongest moving echo per sweep) was
added in `de57253`, after one smoke-test volume per radar and before any
flight-versus-control number existed. The primary thresholds were never
changed. One diagnostic was added after the results were seen and is labelled
post hoc wherever it appears.

## Confirmed findings

These were measured directly in this run.

### Step 1 checks

- **Socrata times are not US Central.** For the 608 flights present in both
  sources, `takeoff_datetime` read as UTC differs from the ArcGIS `takeoff`
  instant by a median of -0.5 minutes and at most 1.0 minute, in every month
  from January through November, with no shift at either daylight-saving
  change. The Socrata values are the ArcGIS instants truncated to the minute.
  A Central-time column would differ by -6 h in winter and -5 h in summer.
- **Path geometry has no per-vertex time or altitude.** The layer reports
  `hasZ: false`, `hasM: false`. A query that explicitly requested Z and M
  returned two values per vertex (longitude, latitude) and nothing else.
- **The bucket has 2026 data for both radars and Py-ART parses both.** Sample
  days returned 133 to 248 KHDC volumes and 52 to 239 TMSY volumes.
  `read_nexrad_archive` read 1,899 of 1,900 volumes; one KHDC file
  (`KHDC20260210_181639_V06`) failed.
- **Radar constants agree with the files.** KHDC files give 30.5193,
  -90.4074, 47.0 m and 250 m gates; TMSY files give 29.9385, -90.3811,
  30.18 m and 150 m gates. Lowest fixed angle is 0.31 degrees on both. KHDC's
  Nyquist velocity and unambiguous range imply a wavelength of 10.0 cm. TMSY
  carries reflectivity, velocity and spectrum width only; KHDC also carries
  differential reflectivity, correlation coefficient, differential phase and
  clutter-filter power removed.
- **The two flight sources disagree.** Socrata has 742 flights (last takeoff
  2026-11-05T21:20:00Z), ArcGIS has 774 (last landing 2026-11-28T23:06:13Z),
  and only 608 flight IDs appear in both.

### Sample and attrition

- 30 flights sampled, spanning 2026-01-13T22:50:29Z to 2026-11-05T14:27:11Z.
  Durations 10.9 to 28.3 minutes (median 20.7). Path length 173 to 6,754 m
  (median 1,718 m), but the bounding-box diagonal is only 53 to 2,808 m
  (median 499 m): most flights loiter over a small area.
- 3 flights dropped for precipitation: takeoffs 2026-04-05T21:39:13Z,
  2026-04-05T22:22:22Z and 2026-09-16T21:46:42Z. 5 of 90 control-day windows
  were also wet and left out.
- Of the 27 dry flights, KHDC had Doppler sweeps during 26 (none for
  2026-10-24T02:19:19Z) and TMSY during 23 (none for 2026-03-20T02:44:46Z,
  2026-04-04T14:52:40Z, 2026-10-30T23:18:41Z, 2026-11-05T14:27:11Z).

### Hit rate against control false-alarm rate

Strict criterion (primary):

| Radar | Drone airborne | Hour before/after | Same hour, no-flight day |
|-------|---------------:|------------------:|-------------------------:|
| KHDC  | 32.7% (70/214) | 28.9% (173/598) | 20.7% (103/498) |
| TMSY  | 39.3% (95/242) | 37.8% (247/653) | 40.4% (193/478) |

Loose criterion (any moving echo in the mask):

| Radar | Drone airborne | Hour before/after | Same hour, no-flight day |
|-------|---------------:|------------------:|-------------------------:|
| KHDC  | 61.2% (131/214) | 57.2% (342/598) | 42.8% (213/498) |
| TMSY  | 81.4% (197/242) | 76.7% (501/653) | 65.9% (315/478) |

![Pooled hit rates](results/plots/hit_rates.png)

Paired permutation tests (mean per-flight difference; one-sided p for
"airborne greater", then two-sided p):

| Radar | Statistic | vs. hour before/after | vs. no-flight day |
|-------|-----------|-----------------------|-------------------|
| KHDC | Strict hit rate (primary) | +0.044, n=26, 0.27 / 0.53 | +0.140, n=26, 0.007 / 0.014 |
| KHDC | Loose hit rate | +0.074, n=26, 0.17 / 0.34 | +0.195, n=26, 0.004 / 0.009 |
| KHDC | Mean strongest moving echo | +0.5 dB, n=20, 0.15 / 0.29 | +1.9 dB, n=21, 0.06 / 0.13 |
| TMSY | Strict hit rate (primary) | +0.048, n=23, 0.13 / 0.27 | +0.029, n=23, 0.33 / 0.65 |
| TMSY | Loose hit rate | +0.066, n=23, 0.06 / 0.12 | +0.101, n=23, 0.03 / 0.07 |
| TMSY | Mean strongest moving echo | +0.2 dB, n=22, 0.35 / 0.71 | -0.1 dB, n=22, 0.54 / 0.92 |

That is 12 pre-declared tests. The smallest one-sided p is 0.0045; multiplied
by 12 it is 0.054.

Post hoc diagnostic, comparing the two controls with each other (strict hit
rate, hour before/after minus no-flight day): KHDC +0.096, n=26, two-sided
p = 0.017. TMSY -0.008, n=24, two-sided p = 0.89.

Other counts:

- Strict hits occurred on at least one sweep during 20 of 26 KHDC flights and
  21 of 23 TMSY flights, and in the hour before/after for 21 of 26 and 22 of
  24.
- On KHDC only about a quarter of path gates on Doppler sweeps carry a
  velocity at all (25.5% airborne, 26.1% before/after, 23.6% no-flight day);
  the rest are censored. On TMSY the shares are 86.9%, 83.3% and 73.1%.
- Median strongest moving echo in the path mask per sweep: KHDC 7.0 dBZ
  airborne, 8.0 before/after, 5.0 no-flight day. TMSY 2.0, 1.5 and 2.5 dBZ.

![Per-flight paired rates](results/plots/paired_rates.png)
![KHDC timeline](results/plots/timeline_khdc.png)
![TMSY timeline](results/plots/timeline_tmsy.png)

### Beam geometry and the prior estimate

Computed with the 4/3 earth model and the radar equation for a point target
of 0.01 m^2, using the 30 sampled paths:

| | KHDC | TMSY |
|---|---|---|
| Range to flights | 66.7 to 72.9 km | 24.6 to 39.0 km |
| Beam centre height, 0.3 degree tilt | 659 to 742 m | 195 to 324 m |
| Beam lower 3 dB edge | 106 to 138 m | 76 to 137 m |
| Expected dBZ at beam centre | 12.3 to 13.1 | 13.8 to 17.8 |
| Expected dBZ at lower 3 dB edge | 6.3 to 7.1 | 7.8 to 11.8 |
| Expected dBZ if drone at 120 m | 5.9 to 7.4 | 6.6 to 15.4 |
| Expected dBZ if drone at 60 m | 4.6 to 6.0 | 1.8 to 10.0 |

The prior of 9 to 14 dBZ at the beam's lower edge is about right for TMSY
(7.8 to 11.8) and 3 to 7 dB too high for KHDC (6.3 to 7.1). The data offers no
empirical check of the prior, because no return could be attributed to a
drone.

![Beam geometry](results/plots/beam_geometry.png)
![Example sweep](results/plots/example_gates.png)

## Inference

These are interpretations. None was tested directly.

- **The expected drone return is no stronger than the background.** A
  0.01 m^2 target is predicted at roughly 5 to 7 dBZ on KHDC and 2 to 15 dBZ
  on TMSY. Typical strongest moving echo in the same gates with no drone
  logged is 5 to 8 dBZ on KHDC and 1.5 to 2.5 dBZ on TMSY, with a 90th
  percentile of 17 to 21 dBZ and about 8.5 dBZ. A drone-sized return would
  sit inside that distribution on KHDC and only modestly above its median on
  TMSY, which is consistent with the null result.
- **The KHDC no-flight-day difference is probably a day-level effect, not the
  drone.** The hour before and after each flight is elevated over no-flight
  days by nearly as much as the flight itself (post hoc p = 0.017), and the
  flight is not distinguishable from its own surrounding hour (p = 0.53).
  Whatever raises the rate is present when the drone is on the ground.
  Candidates include weather or propagation conditions that correlate with
  when NOPD flies, different KHDC scan patterns (484 volumes in VCP 35, 439 in
  VCP 212), events that bring other aircraft, and unlogged flights. The run
  cannot tell these apart. TMSY shows no such difference.
- **KHDC mostly cannot see these gates.** With three quarters of path gates
  censored on Doppler sweeps and the beam's lower 3 dB edge at or above the
  400 ft ceiling, KHDC had little opportunity to detect a low-flying drone.
  Whether the censoring is clutter filtering or low signal was not examined.
- **TMSY's strict criterion is partly triggered by noise.** Median
  reflectivity in the path gates is around -7 dBZ and the hit floor is
  -5 dBZ, so velocity at near-noise gates can pass. This was noticed in a
  smoke test before the comparison was run and the floor was left as written.
- **Both sources' timestamps are real UTC.** The match between Socrata and
  ArcGIS is confirmed; that the shared basis is UTC rests on the layer
  declaring UTC, on the layer's last edit (2026-11-28T23:13:33Z) falling
  7 minutes after the last logged landing, and on logged takeoffs being
  rarest from 08:00Z to 11:59Z (roughly 02:00 to 06:00 local).
- **A null here does not show that weather radar cannot see drones.** No
  known-detectable target was available to measure the method's sensitivity.

## Not verified

- Flight altitude. The log has none. 60 m and 120 m are assumptions, and
  ground level was taken as sea level with no terrain or building model.
- Where the drone was at the time of any sweep. With no per-vertex
  timestamps, every sweep is scored against the whole path footprint.
- The drone's radar cross-section (0.01 m^2 is the prior) and top speed
  (20 m/s assumed for the path-consistency test).
- TMSY wavelength (5.33 cm nominal; the files do not allow it to be derived)
  and TMSY Nyquist velocity (the files report 0).
- Radar range resolution. Gate spacing was used in place of pulse length in
  the radar equation.
- Atmospheric propagation. Standard 4/3 refraction was assumed; ducting and
  anomalous propagation were not assessed.
- Completeness of the flight log. The two sources disagree on which flights
  exist, so "no-flight" days and hours may contain unlogged NOPD flights, and
  nothing is known about other agencies' or private drones, helicopters or
  aircraft.
- What the background hits are. Birds, insects, vehicles on elevated roads,
  clutter residue and noise were not separated. No bird or traffic data was
  used.
- Spectrum width, dual-polarisation moments and clutter-filter power removed.
  They are extracted and cached for every sweep, and mean correlation
  coefficient is in `results/sweeps.csv`, but none enters the hit definition
  or any test.
- The precipitation screen. It is a radar-derived proxy and was not checked
  against surface observations.
- Py-ART's handling of the TMSY long-range surveillance sweep, which has a
  different gate spacing. Only Doppler sweeps count toward hits.
- That the ArcGIS query URL matches GitHub. It was read from the local
  DroneWatch checkout (`src/dump.py`, imported by `src/app.py`), not fetched
  from github.com.
- Statistical power. 30 flights were sampled and 23 to 26 analysed per radar.
  No power calculation was done.

## Departures from the brief

- Socrata was read through the dataset's SODA endpoint
  (`/resource/ay9z-ynxz.csv` with `$select`) instead of the full
  `export.csv`, so that only the eight approved columns are ever downloaded.
- ArcGIS attributes (flight ID, takeoff, landing, path length) were fetched
  for all 774 flights, without geometry and without the pilot field. They are
  needed to weight the sample and to find no-flight days.
- Takeoff and landing instants come from ArcGIS (millisecond resolution);
  Socrata's minute-truncated values are kept in `results/flights.csv` as
  `socrata_takeoff_utc`.
- The virtualenv uses Python 3.14 rather than the system 3.15. Installing the
  approved packages pulled their own dependencies from PyPI (for Py-ART:
  xarray, netCDF4, cartopy, xradar and others). PyPI is not on the approved
  source list.
- `data` and `.venv` are symlinks to `data.nosync` and `.venv.nosync`, so
  that iCloud Drive does not upload 10 GB of radar files.

## Full-log retest and live monitor

Added 2026-12-02 after the experiment above. Run: 2026-12-03T13:25:24Z, with
the cluster window at 13 minutes and the tracker counting only sweeps that can
hold a hit. The first run, 2026-12-02T19:06:37Z, used 12 minutes and counted
every sweep; see the last two points under [What changed](#what-changed).

**Still no usable detection.** With every logged flight ingested, a trained
model, rain excluded and detections confined to where and how NOPD drones can
fly, neither radar separates logged flights from the surrounding hour well
enough to act on. The monitor now raises under one alert per hour, and on
held-out days almost none of its alerts fell on a logged flight.

### What changed

- **All flights, not a sample.** Path geometry for all 769 flights that have
  one, and radar for the hour either side of each: 10,735 volumes, 55.8 GB
  (one KHDC volume unreadable). No-flight-day controls were not fetched; the
  control is the hour before and after each flight.
- **Trained model.** A logistic model per radar scores each gate against the
  median of that gate's previous sweeps (up to 12 within an hour), using
  reflectivity, change from baseline, radial speed, spectrum width, whether
  the gate is newly valid and how isolated the echo is.
- **Held-out test.** Flights were split by local date, seed `20261202`: 64
  flight days for training, 43 for testing. Every result below marked
  "held-out" uses only the 43 test days.
- **Precipitation excluded.** Any sweep within 30 minutes of a volume with
  precipitation over the city (626 volumes), before or after it and from
  either radar, is dropped from training and testing. The monitor applies the
  same rule as far as a live process can: it skips sweeps for 30 minutes after
  a wet volume, and when a wet volume arrives it discards the sweeps from the
  30 minutes before it and withdraws any alert raised in them (printed as
  `WITHDRAWN` and logged as a second row). Those alerts are still printed
  first, so the live alert rate can exceed the calibrated one just before rain.
- **Flight envelope.** Detections must fit the bounds in the next section.
- **Alert budget.** The monitor's score threshold is the lowest one that gave
  at most 1 alert per hour per radar on training days.
- **Cluster window widened from 12 to 13 minutes, after the first run.** An
  alert needs hits on 3 Doppler sweeps inside the window, and only the lowest
  tilt can produce a hit. TMSY's low sweeps usually come 359.9 s apart, so
  three of them span 719.8 s, 0.2 s inside a 12-minute window. Whenever a gap
  ran long the window held two low sweeps and no alert was possible: 7.6% of
  TMSY's low sweeps in the full-log scans (630 of 8,282), against 0.3% at 13
  minutes (23 of 8,265). This is the one monitor setting changed after seeing
  a backtest. It was changed for the timing reason, the model was rebuilt and
  every figure below is from the rebuild; the 12-minute figures are kept at
  the end of [Confirmed: results](#confirmed-results) for comparison. The
  timing counts are a one-off tally over the cached scans, not a pipeline
  step. The wider window does not help short flights: where TMSY sweeps low
  once every 6 minutes, a flight under about 12 minutes spans two low sweeps
  and cannot raise an alert at either width.
- **Sweeps that cannot hold a hit no longer count, after a code review.** The
  second tilt of both radars has no gate inside the flight envelope, but its
  sweeps were still passed to the cluster tracker as sweeps with no hits. They
  counted toward the 3 sweeps that must have seen a spot quiet before an alert
  is possible, toward the "hits on 3 of 5 sweeps" in an alert, and toward the
  sweep totals in the tables below. They are now left out, in the monitor, the
  threshold calibration and the replay, and the model was rebuilt. The
  thresholds did not move and the replay raised 510 alerts where it raised
  514. The sweep totals fall by a third on KHDC and a half on TMSY, because
  they now count only sweeps in which a cluster was possible; the 13-minute
  figures from before this change are kept beside the 12-minute ones for
  comparison. The same review found that the replay worked out the training
  days again from the flight list. The model file now records them and the
  replay reads them from there, so a log that has grown since the model was
  built cannot move a training day into the held-out counts.

### Flight envelope

The flight logs record no height and no speed (Socrata has neither column;
ArcGIS paths are longitude and latitude only).

| Bound | Value | Source |
|-------|-------|--------|
| Height | 400 ft (122 m) above ground | NOPD Operations Manual Chapter 43.5 (revised 2026-07-01), paragraph 50(d); 14 CFR 107.51(b) sets the same ceiling |
| Speed | 20 m/s | Not in the logs or the policy. Airframe's published maximum; the 99th-percentile step along a logged path is at most 20.1 m. 14 CFR 107.51(a) allows 87 knots (44.8 m/s) |
| Distance | 3,250 m from a known launch site | Farthest any logged flight went from its own launch point: 3,249 m |

Measured from the 769 logged paths (`results/flight_envelope.json`):

- Farthest point from launch: median 326 m, 95th percentile 1,539 m,
  maximum 3,249 m. Launch is the logged takeoff point for the 607 flights that
  have one and the first stored path point for the other 162. A path's parts
  are not stored in flight order, so its first point is often along the route
  and not at the start.
- Average ground speed: median 1.2 m/s, maximum 12.9 m/s.
- 98.3% of flights stay entirely within 3,250 m of one of the 28 known launch
  sites (100 m cells with at least 3 logged launches). The rest launched from
  one-off locations and fall outside the bound.

A gate can produce a hit only if it is inside the police district boundary,
within 3,250 m of a known launch site, and the bottom of the beam there is at
or below 122 m. Echoes with radial speed above 20 m/s are ignored and a
cluster whose hits move faster than 20 m/s is dropped.

| Radar | Tilt | Gates over the city | Gates that fit the envelope |
|-------|------|--------------------:|----------------------------:|
| KHDC | 0.3 degrees | 3,505 | 760 |
| KHDC | 0.5 degrees | 3,503 | 0 |
| TMSY | 0.3 degrees | 4,958 | 1,738 |
| TMSY | 1.0 degree | 4,960 | 0 |

The second tilt of both radars is entirely above 400 ft over New Orleans.

Two limits on these bounds:

- Beam heights are above mean sea level and the ceiling is above ground. With
  no terrain model, the ground is taken as sea level (`GROUND_MSL_M = 0`).
- The 3,250 m distance and the 28 launch sites were measured from all 769
  flights, including those on the 43 held-out days. The held-out results are
  therefore not fully blind to the test flights. The leak favours detection,
  so it does not weaken the null result.

### Confirmed: results

At the flight path, per Doppler sweep. A "hit" is a sweep with a qualifying
gate among the path gates that fit the envelope.

| Radar | Detector | Flights | Hit rate, airborne | Hit rate, control hour | Likelihood ratio (95% CI) | Paired p (two-sided) |
|-------|----------|--------:|-------------------:|-----------------------:|--------------------------:|---------------------:|
| KHDC | Original strict rule, all days | 223 | 15.9% (150/941) | 16.2% (507/3,124) | 0.98 (0.80 to 1.19) | 0.57 |
| KHDC | Trained model, held-out | 101 | 12.4% (43/347) | 7.4% (96/1,302) | 1.67 (1.04 to 2.63) | 0.20 |
| TMSY | Original strict rule, all days | 465 | 37.6% (659/1,751) | 41.0% (1,958/4,771) | 0.92 (0.83 to 1.00) | 0.52 |
| TMSY | Trained model, held-out | 205 | 9.5% (57/602) | 8.2% (164/1,988) | 1.15 (0.73 to 1.68) | 0.97 |

Held-out AUC of the trained model (0.5 is chance; interval from resampling
flights): KHDC 0.531 (0.493 to 0.571), TMSY 0.532 (0.501 to 0.563).

The monitor, city-wide, on held-out days:

| Radar | Alerts per hour | Sweeps with a cluster at a logged path, airborne | Same, control hour |
|-------|----------------:|-------------------------------------------------:|-------------------:|
| KHDC | 0.65 | 2 of 818 | 2 of 3,346 |
| TMSY | 0.74 | 0 of 571 | 0 of 1,764 |

A cluster counts as "at a logged path" within 750 m of it.

A live run at 2026-12-02T19:13Z processed the previous hour on both radars
and raised no alerts. That is weak evidence. The monitor then read only 60
minutes of history on a fresh start, and it cannot alert until each gate has a
baseline (4 earlier sweeps of the same tilt) and the tracker then holds 3
scored sweeps older than the cluster window (12 minutes then, 13 now; the
figures that follow are the same for both). In the slowest case,
one low sweep per volume, that takes 45 minutes at 5-minute volumes, 56 at
7-minute and 80 at 10-minute, so a 60-minute start could alert only near its
end or not at all.

A fresh start now reads 120 minutes. A second live run at 2026-12-02T21:01Z
read 31 volumes from 19:03Z onward (12 KHDC, 19 TMSY). KHDC was first able to
alert at its 19:42Z volume and TMSY at its 19:44Z volume, about 40 minutes in,
so both were armed for all of the 30 minutes in which an alert may be printed.
It raised no alerts. No flight is known to have been in the air during it, so
it shows that the monitor runs, not what it detects.

Sensitivity. A synthetic point target was added to one path gate on every
airborne sweep, the model refitted and re-tested (`results/model_sensitivity.json`):

| Synthetic target | TMSY held-out AUC | KHDC held-out AUC |
|------------------|------------------:|------------------:|
| none (real data) | 0.53 | 0.53 |
| -10 dBZ | 0.57 | 0.86 |
| 0 dBZ | 0.70 | 0.86 |
| 10 dBZ | 0.87 | 0.96 |
| 15 dBZ | 0.92 | 0.98 |

Cluster window, 12 minutes against 13, and the current run. The 12-minute
column is the first run. The 13-minute column is the run of
2026-12-03T05:06:34Z, on the same code as the first: a 12-minute rerun on that
code reproduced the first run exactly. The last column is the current result
files, in which the tracker also leaves out the sweeps that cannot hold a hit.

| Measure | 12 minutes | 13 minutes | 13 minutes, current |
|---------|-----------:|-----------:|--------------------:|
| Score threshold, KHDC / TMSY | 0.6939 / 0.7110 | 0.6934 / 0.7100 | 0.6934 / 0.7100 |
| Alerts per hour on held-out days, KHDC / TMSY | 0.55 / 0.66 | 0.65 / 0.73 | 0.65 / 0.74 |
| Held-out AUC, KHDC | 0.530 (0.492 to 0.570) | 0.531 (0.493 to 0.571) | 0.531 (0.493 to 0.571) |
| Held-out AUC, TMSY | 0.534 (0.499 to 0.567) | 0.532 (0.501 to 0.563) | 0.532 (0.501 to 0.563) |
| Alerts in the replay over all cached radar, both radars | 467 | 514 | 510 |
| Flights with an alert at their path while airborne, either radar | 4 of 667 | 4 of 667 | 4 of 659 |
| Same, held-out flights only | 3 of 280 | 3 of 280 | 3 of 278 |
| Flights with an alert at their path in a control hour | 3 of 655 | 3 of 649 | 3 of 646 |

The wider window removes the timing gap and raises about a tenth more alerts.
Leaving out the sweeps that cannot hold a hit changes almost nothing but the
denominators: 8 fewer flights have a sweep on which the tracker was armed
while they were airborne. Neither change alters how many flights are found.
The sensitivity table above is from the 13-minute run, where no entry moved
by more than 0.002. It was not run again for the current column, because that
step does not use the tracker.

### Inference

- **For a drone moving along the beam, the radar return is the limit, not the
  model.** On TMSY the pipeline would notice a moving target as weak as 0 dBZ,
  and real flights score no higher than a synthetic -10 dBZ target would. The
  radar equation predicted 2 to 15 dBZ, so one reading is that these drones
  are below the beam or removed by clutter filtering most of the time.
- **For a slow or hovering drone, the detector is a limit too, and that case
  was never tested.** Gates with a radial speed under 1 m/s are discarded
  before scoring (`HIT_MIN_ABS_VELOCITY`), and the synthetic target always
  moves at 1 to 15 m/s along the beam. The median logged flight averages
  1.15 m/s over the ground, and only part of that is along the beam. A drone
  that hovers or moves slowly is therefore excluded by the detector itself,
  however strong its return, and the sensitivity figures say nothing about it.
- **KHDC's one favourable number is not reliable.** Its trained-model hit rate
  is higher while airborne (likelihood ratio 1.67), but the per-flight paired
  test is not significant (p = 0.20), its AUC interval includes chance, and at
  the city level the difference is 2 sweeps against 2. KHDC also sees only 760
  eligible gates, all at the near edge of the city.
- **The KHDC sensitivity figures are too optimistic to use.** Most KHDC gates
  over the city are censored, and the synthetic target makes a censored gate
  valid regardless of its strength, which the real radar would not do. That is
  why -10 dBZ scores as high as 0 dBZ.
- **TMSY was looked at more than once.** Before the bounds were added its
  held-out AUC was 0.523 (0.496 to 0.549); a TMSY-only run with the bounds gave
  0.540. The 13-minute rebuild moved the lower end of its interval from 0.499
  to 0.501, which is the same kind of difference: the window changes which
  sweeps count as control, and at the city level TMSY still has no cluster at
  any held-out flight path. Small differences between these runs should not
  be read as progress.
- **Alert volume is solved only by silence.** The first, fixed-rule monitor
  raised 52 to 77 alerts per hour and matched logged flights no better than
  chance (likelihood ratios 0.55 and 0.84 on 27 sampled flights). The current
  one raises about 0.7 per hour because the threshold is high, not because it
  finds drones.

### What an alert reports

Location; a height range from the bottom of the beam up to the 122 m ceiling,
in metres above sea level with the ground taken as sea level; Doppler radial
velocity and an apparent ground speed and heading fitted to how the hits
moved; whether a known launch site is within 1 km; and a confidence. Each
alert is also appended to `monitor/alerts.csv` in the data directory.

Confidence is the share of the log's span with a logged flight launched within
1 km of the spot, updated by the radar's held-out likelihood ratio only if
that ratio's 95% interval excludes 1. Neither radar's does (KHDC 2.71,
interval 0.35 to 9.05, from 2 sweeps against 2; TMSY 1.00), so the monitor
applies a ratio of 1 on both and the confidence equals the base rate.

On the log as cached on 2026-12-02 (742 flights, 2026-01-01 to 2026-11-05)
the highest base rate at any launch point is 1.11%, near 29.956, -90.075, so
every alert is labelled "very low" (under 5%). Nothing in the code enforces
that label. It follows the base rate, which the monitor now re-reads from the
public log once a day, and it would follow a likelihood ratio whose interval
excluded 1 after a rebuild.

### Not verified

- The structure exception to the 400 ft ceiling. Drones may legally fly up to
  400 ft above a nearby structure; that is not modelled, so flights around
  tall buildings could sit higher than the bound assumes.
- That 14 CFR 107.51 was read from the official source. It was read from a
  mirror (Cornell LII) because eCFR refused automated access.
- Whether NOPD holds FAA waivers that change these limits. The policy refers
  to waivers but lists none.
- That the airframe maximum applies to every aircraft in the fleet. The policy
  does not name aircraft models.
- Flights outside the public log, and anything flying from the 1.7% of launch
  locations outside the distance bound.
- How far behind real time the bucket runs, and so how late alerts are.
- Detection of a hovering or slow drone. See the second point under
  Inference above.
- Ground elevation. Heights compare a beam measured above sea level with a
  ceiling defined above ground, taking the ground as sea level.
- That the live rain hold reproduces the training exclusion. Alerts raised in
  the 30 minutes before rain are withdrawn, not prevented.
- The height, speed and heading in an alert. They describe the radar echo; no
  alert has been matched to a known aircraft.

## Files

- `results/monitor_model.json`: the trained models, thresholds, bounds and
  every full-log test result; the monitor loads it.
- `results/model_flights.csv`: per-flight sweep and hit counts from the
  full-log test.
- `results/model_sensitivity.json`: the synthetic-target sensitivity check.
- `results/monitor_replay.json`, `results/monitor_replay_flights.csv`: the
  monitor's alert rule replayed over all cached radar (`drone-radar replay`):
  alerts raised, and the flights with an alert at their path.
- `results/flight_envelope.json`: speed and reach measured from the logged
  paths, with the sources for each bound.

- `results/flights.csv`: one row per sampled flight, with geometry, expected
  dBZ, sweep counts, hit counts and rates per radar and period.
- `results/sweeps.csv`: one row per scored sweep.
- `results/summary.json`: thresholds, pooled rates, every test.
- `results/verification.json`: Step 1 check output.
- `results/plots/`: the figures above.
