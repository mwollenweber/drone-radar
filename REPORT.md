# Do NOPD drone flights show up in public weather radar data?

Analysis run: 2026-12-02T16:09:25Z. All times in this report are UTC, ISO 8601.

## Result

This section is the original 30-flight experiment. A later retest on all 769
logged flights, with a trained model, reached the same conclusion; see
[Full-log retest and live monitor](#full-log-retest-and-live-monitor).

A third pass raised the height ceiling to 400 ft above the city's tallest
building, stopped treating echoes with no logged flight as false alarms,
looked for rotor-blade signatures and asked whether both radars are worth
keeping; see
[Higher ceiling, unlogged aircraft and rotor blades](#higher-ceiling-unlogged-aircraft-and-rotor-blades).
Where the two earlier sections say "false alarm", read "echo with no logged
flight": the log does not list everything in the air.

The first flights logged after the model was built, 62 of them from
2026-12-02 to 2026-12-09, were then scored by every detector, live and
replayed. None detected them; see
[First test on newly posted flights](#first-test-on-newly-posted-flights).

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

The figures in this section are for a 400 ft ceiling. The files in `results/`
have since been rebuilt for a 1,097 ft ceiling and no longer hold them; the
[next section](#higher-ceiling-unlogged-aircraft-and-rotor-blades) sets the
two side by side.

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
  (The slow-echo test below later removed the floor, and a hover channel on
  the gates with no velocity at all was added on 2026-12-04. Neither finds
  anything. See
  [The hover channel](#reflectivity-only-gates-the-hover-channel).)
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
  tall buildings could sit higher than the bound assumes. (The next section
  models it as an upper bound.)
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
  Inference above; the slow-echo test and the hover channel below are the
  later attempts.
- Ground elevation. Heights compare a beam measured above sea level with a
  ceiling defined above ground, taking the ground as sea level.
- That the live rain hold reproduces the training exclusion. Alerts raised in
  the 30 minutes before rain are withdrawn, not prevented.
- The height, speed and heading in an alert. They describe the radar echo; no
  alert has been matched to a known aircraft.

## Higher ceiling, unlogged aircraft and rotor blades

Added 2026-12-03. Runs: model 2026-12-03T17:57:59Z, replay
2026-12-03T18:58:14Z, unlogged 2026-12-03T18:59:41Z (rerun
2026-12-04T05:16:07Z with alerts moved by local days; only the other-days
test changed), blades 2026-12-03T19:00:02Z. The files in `results/`
are now from these runs. The 400 ft figures in the section above are left as
written and repeated here wherever the two are compared.

Three things this section left untried (slow and hovering drones, KHDC's
dual-polarisation data, raw pulse data) are taken up in
[Slow drones, surveillance sweeps and other radar sources](#slow-drones-surveillance-sweeps-and-other-radar-sources).

This section changes two assumptions and asks two further questions.

1. **Ceiling.** Drones may fly 400 ft above a building, so the ceiling is
   raised from 400 ft to 400 ft above the city's tallest building.
2. **Unlogged aircraft.** The flight log lists NOPD's flights, not everything
   in the air. Echoes with no logged flight are treated as unexplained, some
   of them possibly drones, and no longer as false alarms.
3. **Rotor blades.** Can the radar signature of spinning blades be found in
   this data?
4. **Two radars.** Should both be kept?

**Answers.**

- The higher ceiling doubles the gates KHDC can use and changes no
  conclusion. Neither radar separates logged flights from the hour around
  them.
- Allowing for unlogged aircraft does not rescue detection. The alerts do not
  follow logged flights more than chance predicts (one held-out comparison
  reaches p 0.009, but its chance rate rests on 2 alerts), the two radars do not
  confirm each other, and in bulk the unexplained echoes behave like
  wind-borne scatter, not aircraft. 77 alerts remain that this data can
  neither explain nor dismiss.
- Rotor blades cannot be detected in this data. The reasons are physical and
  a direct test found nothing.
- **Keep both radars.** See [Should both radars be kept?](#should-both-radars-be-kept).

### The ceiling

14 CFR 107.51(b) caps flight at 400 ft above ground, or, within 400 ft of a
structure, at 400 ft above its top. The tallest building in New Orleans is
the Hancock Whitney Center, 697 ft (212 m). The ceiling is therefore
697 + 400 = 1,097 ft (334 m), and it is applied to the whole city. That is an
upper bound: the rule allows it only within 400 ft of that one tower.

| Measure | 400 ft | 1,097 ft |
|---------|-------:|---------:|
| Gates that fit the envelope, KHDC 0.3 / 0.5 degrees | 760 / 0 | 1,199 / 298 |
| Gates that fit the envelope, TMSY 0.3 / 1.0 degrees | 1,738 / 0 | 2,166 / 0 |
| Held-out flights with a usable path gate, KHDC / TMSY | 101 / 205 | 263 / 205 |
| Held-out AUC, KHDC | 0.531 (0.493 to 0.571) | 0.519 (0.492 to 0.543) |
| Held-out AUC, TMSY | 0.532 (0.501 to 0.563) | 0.530 (0.499 to 0.561) |
| Trained model, held-out, KHDC: airborne / control | 12.4% / 7.4% | 10.9% (90/827) / 8.0% (295/3,690) |
| Likelihood ratio (95% CI), paired p | 1.67 (1.04 to 2.63), 0.20 | 1.36 (1.00 to 1.81), 0.31 |
| Trained model, held-out, TMSY: airborne / control | 9.5% / 8.2% | 11.3% (68/602) / 8.9% (177/1,988) |
| Likelihood ratio (95% CI), paired p | 1.15 (0.73 to 1.68), 0.97 | 1.27 (0.88 to 1.75), 0.36 |
| Strict rule, all days, KHDC: airborne / control | 15.9% / 16.2% | 20.6% (452/2,193) / 22.7% (1,686/7,416) |
| Likelihood ratio (95% CI) | 0.98 (0.80 to 1.19) | 0.91 (0.81 to 1.01) |
| Strict rule, all days, TMSY: airborne / control | 37.6% / 41.0% | 37.5% (676/1,803) / 40.3% (1,986/4,931) |
| Likelihood ratio (95% CI) | 0.92 (0.83 to 1.00) | 0.93 (0.85 to 1.01) |
| Score threshold, KHDC / TMSY | 0.6934 / 0.7100 | 0.6113 / 0.7020 |
| Alerts per hour on held-out days, KHDC / TMSY | 0.65 / 0.74 | 0.84 / 0.98 |
| Alerts in the replay, KHDC + TMSY | 294 + 216 = 510 | 402 + 262 = 664 |
| Sweeps with a cluster at a held-out flight's path, KHDC: airborne / control | 2 of 818 / 2 of 3,346 | 3 of 1,247 / 0 of 5,101 |
| Same, TMSY | 0 of 571 / 0 of 1,764 | 0 of 571 / 0 of 1,764 |

KHDC gains the most because its beam is high: the second tilt now reaches
298 gates and 162 more held-out flights have a gate that can be scored. Its
evidence gets weaker, not stronger: the one interval that excluded 1 at
400 ft (1.67, 1.04 to 2.63) now touches it. The three KHDC sweeps with a
cluster at a held-out path belong to two flights on one afternoon,
2026-09-27; the
city-level likelihood ratio is 8.64 with an interval of 1.00 to 22.44 and a
paired p of 0.50, so the monitor still applies a ratio of 1 and every alert
is still labelled "very low".

Synthetic targets at the new ceiling (`results/model_sensitivity.json`):

| Synthetic target | TMSY held-out AUC | KHDC held-out AUC |
|------------------|------------------:|------------------:|
| -10 dBZ | 0.56 | 0.87 |
| -5 dBZ | 0.63 | 0.87 |
| 0 dBZ | 0.70 | 0.87 |
| 5 dBZ | 0.79 | 0.91 |
| 10 dBZ | 0.87 | 0.96 |
| 15 dBZ | 0.92 | 0.99 |

The KHDC column is still too optimistic to use, for the reason given above.

### Unlogged aircraft

Other drones, helicopters, light aircraft and birds are in this data and are
on no list. So a "control" sweep is not known to be empty, and an alert with
no logged flight is not known to be false. Both are unlabelled. This has
three consequences, taken in turn: the comparisons above are biased toward
finding nothing, and the size of that bias can be bounded; alerts have to be
counted once each against the flights that could explain them; and the
alerts nothing explains have to be examined with tests that need no log.
Everything here is written by `drone-radar unlogged` to
`results/unlogged.json` and `results/unlogged_alerts.csv`.

#### How much could unlogged objects be hiding?

If a share *s* of control sweeps holds a real object as visible as an NOPD
drone, the true AUC is (observed - s/2) / (1 - s).

| Share of control sweeps holding a real object | KHDC AUC | TMSY AUC |
|----------------------------------------------:|---------:|---------:|
| 0 (as reported above) | 0.519 (0.492 to 0.543) | 0.530 (0.499 to 0.561) |
| 10% | 0.521 (0.491 to 0.547) | 0.533 (0.499 to 0.568) |
| 25% | 0.526 (0.489 to 0.557) | 0.540 (0.498 to 0.581) |
| 50% | 0.539 (0.483 to 0.585) | 0.559 (0.498 to 0.622) |
| 75% | 0.577 (0.466 to 0.671) | 0.619 (0.495 to 0.743) |

The share cannot be anything. A synthetic target is told apart from the
control sweeps with a known AUC, and that could not happen if more than
2 x (1 - that AUC) of the control sweeps already held an object as strong.
On TMSY:

| Object strength | Most control sweeps that could hold one | AUC if they all did (upper 95%) |
|----------------:|----------------------------------------:|--------------------------------:|
| 15 dBZ | 17% | 0.536 (0.573) |
| 10 dBZ | 26% | 0.540 (0.583) |
| 5 dBZ | 42% | 0.551 (0.604) |
| 0 dBZ | 60% | 0.575 (0.653) |
| -5 dBZ | 74% | 0.613 (0.732) |
| -10 dBZ | 87% | 0.729 (0.970) |

For objects as bright as the radar equation predicts a drone's body to be
(5 dBZ and up), the null result survives the worst contamination the data
allows. For objects at -5 dBZ and below it does not: the sky could be full
of them and this method would not know. KHDC gives 0.526 or less at every
strength, but rests on its optimistic synthetic test.

A second measure asks what share of airborne sweeps show the logged drone
itself, whatever the background is: (airborne rate - control rate) /
(1 - control rate). KHDC 3.1% (0.0% to 6.6%); TMSY 2.6% (-1.3% to 6.8%). At
400 ft: 5.4% (0.4% to 10.9%) and 1.3% (-2.6% to 5.6%). At most about one
airborne sweep in fifteen shows the drone.

#### Do alerts follow logged flights?

Each alert is counted once. It is put down to a logged flight if it lies
within 750 m of the flight's path while the flight is airborne or in the 13
minutes after it lands.

| | All flights | Held-out flights |
|---|---:|---:|
| Alerts | 664 | |
| At a logged flight (airborne / just after) | 6 (3 / 3) | |
| With no logged flight | 658 | |
| Flights with an armed sweep in their window | 692 | 291 |
| Flights with an alert at their path | 6 | 4 |
| Alerts in flight windows / control hours; expected in flight windows by exposure | 3 / 1; 2.5 | 3 / 0; 2.2 |
| p, flight window against control hour | 0.54 | 0.40 |
| Alerts raised while a flight was up; of those at its path | 366; 6 (1.64%) | 199; 4 (2.01%) |
| Same with every alert moved 1 to 28 local days either way | 2,412; 39 (1.62%) | 493; 2 (0.41%) |
| Expected at the path by chance; p | 5.9; 0.54 | 0.8; 0.009 |

Six alerts fall on logged flights where chance predicts six. Alerts are moved
to the same local clock time on other days, so a move across a
daylight-saving change does not shift them an hour. The first run moved
them by whole 24-hour periods and gave 2,340; 34 (p 0.44) and 482; 4
(p 0.085); only these two rows changed.

- **The held-out p of 0.009 is fragile.** Its chance rate is 2 moved alerts
  in 493. With 3 it would be p 0.034, and with 4 (the first run's count)
  p 0.080. The 4 held-out alerts at their flights' paths are 4 of
  the 6 above, which over all flights sit at chance. Read it as one of
  several comparisons in this section, not as alerts following flights.
- A recount from the raw files alone, sharing no code with the package,
  gives the same 6 of 366. Its other-days figure, 34 of 2,340, used the
  first run's 24-hour moves. With those moves the answer does not depend on
  the 750 m radius: 2 against 1.4 expected at 375 m, 20 against 16.7 at
  1,500 m, 58 against 59.6 at 3,000 m. That recount was not repeated with
  local-day moves.

The replay table above this section counts flights, not alerts. At the new
ceiling it shows 9 flight-radar pairs with an alert while airborne or just
after, against 1 in a control hour, which looks like a signal. It is the same
6 alerts: one alert is counted for every concurrent flight near it, and a
control hour is not counted while another flight is up.

#### Could the unexplained alerts be unlogged drones?

Four checks that need no flight log.

**The numbers do not add up.** The alert rule found 3 of 680 logged flights
on KHDC and 3 of 580 on TMSY: at most 1.3% and 1.5% (upper 95% bounds). If
the 399 and 259 unexplained alerts were drones like NOPD's, they would imply
at least 31,000 flights in KHDC's 508 armed hours (61 an hour) and 17,200 in
TMSY's 413 (42 an hour). So the alerts are either not drones, or objects far
more visible than NOPD's drones.

**The two radars do not confirm each other.** A real object in both radars'
view should be seen by both. A hit counts as confirmed if the other radar
has a hit within 3 minutes and 750 m, plus 20 m/s for the time between them.
Chance is the same count with the other radar's hits moved 20 to 60 minutes.

| Hits | Confirmed | At shifted times | Ratio |
|------|----------:|-----------------:|------:|
| KHDC model hits, by TMSY | 7.24% (1,598 of 22,071) | 7.03% | 1.03 |
| KHDC model hits under a clear sky | 6.49% (780 of 12,015) | 6.86% | 0.95 |
| TMSY model hits, by KHDC | 6.97% (1,623 of 23,296) | 6.35% | 1.10 |
| TMSY model hits under a clear sky | 7.03% (390 of 5,546) | 6.69% | 1.05 |

No by-date test is significant (smallest one-sided p 0.14).

**They do not move like aircraft.** An alert needs hits on 3 sweeps within
500 m, each with a radial speed of at least 1 m/s. Unexplained alerts have a
median Doppler speed of 4.4 m/s (KHDC) and 10.6 m/s (TMSY), yet their
positions drift at 0.41 and 0.42 m/s. About four in five have every hit
moving the same way along the beam (79% and 82%), but in only 24% and 7%
does the position move as the Doppler says, and Doppler and movement are
uncorrelated (Spearman 0.03 and 0.00). Echo is passing through a fixed
place; nothing is travelling. The tracker also cannot alert on anything that
simply flies across the city, because that leaves no 3 hits within 500 m.

**They come in crowds.** The busiest tenth of dates holds 59% (KHDC) and 84%
(TMSY) of the alerts. A date's alert rate tracks how many gates are over
threshold per sweep (Spearman 0.74 and 0.69), and 74% of alerts are raised
on a sweep with more than 10 such gates (65% and 88%). KHDC alerts peak in
the morning (1.95 an hour) and at night (1.49) against 0.49 in the afternoon
and 0.33 in the evening; TMSY runs 1.06, 0.21, 0.64 and 0.65. KHDC's rate is
4.97 an hour in August and 2.85 in March against 0.38 in October. No place
collects them: 382 cells 500 m across hold an alert and the ten busiest
hold 8%. Median peak strength is -2.0 dBZ on KHDC and -7.5 dBZ on TMSY.

**What is left.** 171 of the 658 were raised under a clear sky (10 or fewer
gates over threshold). Sorted by motion:

| | KHDC | TMSY | Both |
|---|---:|---:|---:|
| Unexplained alerts | 399 | 259 | 658 |
| Under a clear sky | 140 | 31 | 171 |
| Stream: hits all one way, position not following | 80 | 14 | 94 |
| Back and forth: hits in both directions | 41 | 13 | 54 |
| Steady course: hits one way, position following | 19 | 4 | 23 |

The 54 and the 23 are what a loitering drone, a circling bird or a slow
aircraft on a line would look like. They are also what noise looks like.
They are listed in `results/unlogged_alerts.csv` with their place, time and
motion. This data cannot say which of them, if any, is a drone.

The six alerts at logged flights look no different from the rest: all six
have hits moving one way with a position that does not follow, and five were
raised under a crowded sky.

### Rotor blades

**No.** Spinning blades do make a distinctive radar signature, and it cannot
be seen with these two radars' public data.

What the signature is, from the published measurements:

- Blades flash once per half turn and spread part of the echo across a wide
  band of Doppler shifts. A small quadcopter's blade tips move at about
  80 m/s (13 cm blades at about 100 turns a second). That spreads the blade
  echo over +/-1,640 Hz at KHDC's wavelength and +/-3,080 Hz at TMSY's.
- The blade echo is weak: 20 to 40 dB below the body at 24 and 94 GHz. At
  S-band, KHDC's band, one study reports that plastic rotors are close to
  invisible to radar and could detect no rotor modulation from a
  plastic-bladed drone at 0.3 to 0.4 km. Carbon blades are stronger. The
  fleet's blade material is not known.
- Every radar that has shown it sampled the echo thousands of times a second
  or stared at the drone for seconds, with the pulse-by-pulse signal kept:
  10,000 pulses a second at 0.3 to 1.5 km; within 170 m at 24 and 94 GHz;
  and, the longest range found at S-band, a hovering six-rotor with 53 cm
  carbon propellers at 9 km, in a fixed 1.8 degree beam, from 2 seconds of
  signal. No published detection of a small drone's rotors with NEXRAD or a
  TDWR was found.

Why these radars cannot do it:

- **They sample too slowly.** KHDC can represent +/-548 Hz of Doppler and
  TMSY +/-833 Hz. The blade spread is 3.0 and 3.7 times wider, so it folds
  over the whole interval and reaches the processor looking like noise.
- **They do not look long enough.** The beam passes a gate in about 50 ms.
- **The public files hold no pulses.** Level II is three numbers per gate
  (reflectivity, velocity, spectrum width; KHDC adds dual polarisation). The
  pulse data (Level I) is not collected routinely, only for cases the Radar
  Operations Center selects. None is known to be public for a TDWR.
- **Both processors edit out isolated strong echoes before publishing.**
  The TDWR interpolates over point targets in its published data. The
  WSR-88D compares each gate with its neighbours and, where it finds point
  clutter, discards the gate and interpolates. The thresholds were not
  found. A drone bright enough to stand out may be removed at the source,
  and the synthetic targets above, added after that step, overstate
  sensitivity to bright targets.
- **The one trace left is not unique.** Folded blade power can only raise
  spectrum width. Blade power 10, 20 and 30 dB below the body adds 3.8, 1.2
  and 0.4 m/s on KHDC and 3.1, 1.0 and 0.3 m/s on TMSY. Receiver noise at a
  signal-to-noise ratio of 10, 20 and 30 dB does exactly the same. WSR-88D
  width has a standard error near 1.4 m/s at its 3.5 dB threshold and is
  stored in 0.5 m/s steps, and fair-weather echo with birds has a median
  width near 3 m/s.

The direct test (`drone-radar blades`, `results/blade_signature.json`): among
the echoes the detector scores under each flight path, are they spectrally
wider while the flight is airborne than in the hour around it?

| Radar | Sweeps with | Airborne | Control hour | Likelihood ratio (95% CI) | Paired p (two-sided) |
|-------|-------------|---------:|-------------:|--------------------------:|---------------------:|
| KHDC | any scored echo | 46.5% (1,020/2,193) | 49.6% (3,681/7,416) | 0.94 (0.87 to 1.01) | 0.56 |
| KHDC | width of 2 m/s or more | 39.5% (866) | 42.5% (3,150) | 0.93 (0.85 to 1.01) | 0.65 |
| KHDC | width of 4 m/s or more | 28.5% (626) | 33.8% (2,510) | 0.84 (0.76 to 0.93) | 0.11 |
| KHDC | width of 6 m/s or more | 19.1% (419) | 24.3% (1,800) | 0.79 (0.70 to 0.88) | 0.047 |
| KHDC | faint (under 5 dBZ) and 4 m/s or more | 21.2% (466) | 24.6% (1,828) | 0.86 (0.77 to 0.96) | 0.47 |
| TMSY | any scored echo | 96.3% (1,737/1,803) | 96.4% (4,752/4,931) | 1.00 (0.99 to 1.01) | 0.015 |
| TMSY | width of 2 m/s or more | 84.3% (1,520) | 84.3% (4,156) | 1.00 (0.96 to 1.04) | 0.16 |
| TMSY | width of 4 m/s or more | 5.1% (92) | 6.1% (302) | 0.83 (0.65 to 1.08) | 0.19 |
| TMSY | width of 6 m/s or more | 0 | 0 | | |
| TMSY | faint (under 5 dBZ) and 4 m/s or more | 4.3% (77) | 5.4% (266) | 0.79 (0.60 to 1.07) | 0.31 |

Mean width of those echoes, per flight: KHDC 3.17 m/s airborne against 3.19
(332 flights, p 0.84); TMSY 2.00 against 2.02 (466 flights, p 0.28).

No row shows wider echo while a drone is airborne. On KHDC wide echo is
less common during flights. One row is nominally significant the other way
round: on TMSY the per-flight share of sweeps with any scored echo is 1.6
points higher while airborne (p 0.015). The pooled rates are equal, an echo
is present on 96% of sweeps either way, it is one of twelve tests, and it
says nothing about width.

What would be needed: the pulse-by-pulse signal from a radar within a few
kilometres that samples several thousand times a second or holds its beam
still, which is what purpose-built drone-detection radars do.

### Should both radars be kept?

**Yes. Keep both.** Not because two radars find more drones than one. They
find none, and they do not confirm each other. Keep both because each does
something the other cannot, and dropping either makes the remaining result
less trustworthy.

| | KHDC (WSR-88D, 67 to 73 km away) | TMSY (TDWR, 25 to 39 km away) |
|---|---|---|
| Detects logged flights | No: AUC 0.519 (0.492 to 0.543) | No: AUC 0.530 (0.499 to 0.561) |
| Alerts at a logged flight | 3 of 402 | 3 of 262 |
| Flights it can score while airborne | 650 | 532 |
| Gates in the envelope, 400 ft / 1,097 ft | 760 / 1,497 | 1,738 / 2,166 |
| Where its lowest beam sits over the flights | Centre at 659 to 742 m, above both ceilings; only its lower edge reaches down | Centre at 195 to 324 m, inside the 1,097 ft ceiling |
| Average time between scored sweeps | 2.8 minutes | 4.7 minutes |
| Wet volumes flagged | 438 of 626 | 188 of 626 |
| Dual polarisation | Yes | No |
| Pulse data obtainable | Only by arrangement | Not known to exist publicly |
| Raw volumes on disk | 48 GB | 7.4 GB |

- **KHDC keeps TMSY honest about rain.** Run alone, TMSY shows its best
  result of any run: 12.7% (77/605) against 8.8% (185/2,103), likelihood
  ratio 1.44 (1.01 to 1.98), AUC 0.545 (0.508 to 0.580). With KHDC's rain
  flags applied that shrinks to 1.27 (0.88 to 1.75). In the periods only
  KHDC flags as wet, TMSY alone raises 4.83 alerts an hour (33 in 6.8 hours)
  against 0.72 otherwise (301 in 417.3 hours). Without KHDC, the report
  would have claimed a detection that is more likely weather. The reverse
  effect is small: TMSY's flags cover 1.3% of KHDC's sweeps, 0.94 alerts an
  hour against 0.66.
- **TMSY is the only beam low enough.** NOPD's policy ceiling is 400 ft
  (122 m). Over the 30 flights measured in the first experiment, TMSY's beam
  centre is 73 to 202 m above that and KHDC's is 537 to 620 m above it. KHDC
  alone gives AUC 0.515 (0.491 to 0.541) and a likelihood ratio of 1.16
  (0.88 to 1.54).
- **They cover different air.** The higher ceiling adds 737 gates on KHDC
  and 428 on TMSY. If drones do fly high near tall buildings, KHDC is the
  radar better placed to see it.
- **Only KHDC leaves a way forward.** Dual polarisation and any chance of
  pulse data exist only there.
- **Keeping both costs almost nothing.** The 56 GB of raw volumes can be
  deleted once scanned; the scan cache for both radars is 482 MB.

Two things not to do. Do not read agreement between the radars as
confirmation: it happens at the chance rate. And do not judge either radar
from a one-radar run: each one's result changes when the other's rain flags
are taken away.

### Inference

- **The unexplained echoes are mostly wind-borne scatter: insects, birds or
  light drizzle below the rain threshold.** This rests on the bunching by
  date, season and time of day, the crowded skies, the weak strengths and
  the lack of movement. No bird, insect or weather observation was used to
  check it.
- **KHDC's morning and night peaks fit migrating or roosting birds and
  insects**, which are densest then, but so might temperature inversions
  that bend the beam toward the ground.
- **Wide echo is rarer during flights on KHDC probably because flights are
  launched in calmer air**, not because of anything the drone does.
- **A hovering drone is the case most likely to be hidden.** Its body has no
  radial speed and is filtered with the ground clutter, so only blade power
  would survive, and at S-band that may be nothing. Tested since: echo
  slower than 1 m/s shows nothing either (next section).

### Not verified

- That NOPD flies above 400 ft at all. The ceiling is an assumption.
- That the Hancock Whitney Center's 697 ft is its roof and not a spire, and
  the heights of other buildings. No building data was used.
- What any unexplained alert is. No Remote ID receiver, aircraft transponder
  record, helicopter log, bird or insect data was used. Any of them would
  turn some unlabelled alerts into labelled ones.
- The thresholds of either radar's point-target filter, and that the
  WSR-88D's filter, described in a 2006 report, still runs unchanged.
- The fleet's rotor size, speed and blade material. The tip speed is a
  DJI Phantom's.
- TMSY's largest unambiguous velocity. Its files report none; 22.2 m/s is
  its shortest published pulse interval at the nominal wavelength.
- Dual polarisation. KHDC's differential reflectivity and correlation
  coefficient are not in the scan cache and were not tested in this
  section. They are tested in the next one and add nothing.
- The rain-flag tally under "KHDC keeps TMSY honest" and the recount from
  raw files. Both were one-off scripts, not pipeline steps. The one-radar
  runs are in `results/one_radar/`.
- The blade test was chosen after the detection results were known and
  after a first look at nine variants per radar, none of which showed wider
  echo during flights.
- Sources read in full for this section: Rahman and Robertson 2018; Torvik,
  Olsen and Griffiths 2016; Cai, Krasnov and Yarovoy 2019 (measurement
  section); Cho 2010 (point-target and width sections); Torres and Zrnic
  2006 (strong-point section); Fang, Doviak and Melnikov 2004 (error
  sections); the ROC's technical-information sheet and Level I page. The
  statement that no NEXRAD or TDWR rotor detection has been published rests
  on a literature search, which cannot prove absence.

### Sources

- Hancock Whitney Center height:
  <https://en.wikipedia.org/wiki/List_of_tallest_buildings_in_New_Orleans>,
  <https://en.wikipedia.org/wiki/Hancock_Whitney_Center>,
  <https://www.skyscrapercenter.com/building/hancock-whitney-center/1405>
- Rahman and Robertson, "Radar micro-Doppler signatures of drones and birds
  at K-band and W-band", 2018:
  <https://pmc.ncbi.nlm.nih.gov/articles/PMC6255807/>
- Torvik, Olsen and Griffiths, "Classification of Birds and UAVs Based on
  Radar Polarimetry", 2016:
  <https://discovery.ucl.ac.uk/1533719/1/Griffiths-H_classification%20of%20birds%20and%20UAVs_aam.pdf>
- Cai, Krasnov and Yarovoy, "Simulation of Radar Micro-Doppler Patterns for
  Multi-Propeller Drones", 2019:
  <https://okrasnov.github.io/pdf/YCai-etal-2019-RADAR.pdf>
- Cho, "Signal Processing Algorithms for the Terminal Doppler Weather Radar:
  Build 2", MIT Lincoln Laboratory ATC-363, 2010:
  <https://www.ll.mit.edu/sites/default/files/publication/doc/2018-12/Cho_2010_ATC-363_WW-20740.pdf>
- Torres and Zrnic, "Signal Design and Processing Techniques for WSR-88D
  Ambiguity Resolution, Part 10", NSSL, 2006:
  <https://www.nssl.noaa.gov/publications/rv-ambiguity/Report_10.pdf>
- Fang, Doviak and Melnikov, "Spectrum Width Measured by WSR-88D: Error
  Sources and Statistics of Various Weather Phenomena", 2004:
  <https://downloads.psl.noaa.gov/BLO/Air-Sea/JAGTurb/fang_WSR881520-0426%25282004%2529021%253C0888%253Aswmbwe%253E2%252E0%252Eco%253B2.pdf>
- Radar Operations Center, "NEXRAD Technical Information":
  <https://roc.noaa.gov/public-documents/wsr88d/NEXRAD-Technical-Information.pdf>
- Radar Operations Center, Level I data:
  <https://www.roc.noaa.gov/level-one-data-types.php>

## Slow drones, surveillance sweeps and other radar sources

Added 2026-12-03 local time. Runs (UTC): slow 2026-12-04T04:08:55Z, polar
2026-12-04T05:04:43Z (rerun after the review fixes; see
[The point-target filter](#the-point-target-filter)). Both use the 1,097 ft
ceiling and the same flights, paths and control periods as the section
above.

The section above left three things untried: drones that barely move along
the beam, the half of KHDC's data the detector never read, and raw pulse
data. This section tries the first two, finds out what can be had of the
third, and surveys every other radar source that is free or cheap.

**Answers.**

- **Slow and hovering drones do not show.** With the speed floor removed,
  neither radar separates flights from the hour around them (held-out AUC
  0.499 on KHDC, 0.483 on TMSY for echo slower than 1 m/s). Nor do the gates
  with reflectivity and no velocity, where a hover would sit: a channel
  built on them (added 2026-12-04) finds no more clusters under a path while
  the drone is airborne than around it, and alerts 14 times an hour on KHDC.
- **KHDC's clean reflectivity and its dual-polarisation data add nothing**
  (held-out AUC 0.500 with either).
- **One thing in KHDC's files does move with the flights, weakly: the record
  of where the radar's point-target filter fired.** It newly fires under a
  flight path on 9.7% of airborne sweeps against 5.7% of control sweeps, and
  the rise is at the flight's own path, not at other paths at the same time.
  It is the first measure in this project to pass a control of that kind. It
  is not established: the result is borderline (p 0.04), it was found by
  splitting a planned test after seeing it, and it is far too weak to detect
  a single flight. See [The point-target filter](#the-point-target-filter).
- **The radars are sensitive enough. Their own software removes the drone.**
  A drone-sized target in the beam should read about +13 dBZ on KHDC and
  +18 dBZ on TMSY, strong enough for the synthetic-target tests to find it
  on most sweeps. Both radars
  replace isolated strong point echoes with their neighbours before the data
  is published. KHDC's files say where that was done. TMSY's do not.
- **Raw pulse data exists but is not public.** KHDC's status messages say it
  was recording pulse data locally all year. The recorder overwrites itself
  and only cases the Radar Operations Center picks are archived.
- **No other free radar feed is shown to carry a drone this small.** The one
  worth a request is the FAA's own airport radar, whose recordings are kept
  for 45 days and can be asked for under FOIA.

### Slow and hovering drones

The detector scores only echo with a radial speed of at least 1 m/s. A
hovering drone has none, and a drone flying across the beam has little
whatever its ground speed. `drone-radar slow` repeats the path-level test in
two other bands: `slow`, below 1 m/s (as stored, 0 and 0.5 m/s), and `any`,
from 0 to 20 m/s. Echo slower than 1 m/s is about 15% of the echo gates under
a path on KHDC and 11% on TMSY.

Three counts are compared per sweep: any echo in the band; an echo at least
6 dB above its gate's median over the past hour (raised); and an echo in a
gate that held a velocity on at most a quarter of the past hour's sweeps
(new). The gate model is then fitted on the training days and tested on the
held-out days, as in the main test.

| Slower than 1 m/s | KHDC | TMSY |
|---|---|---|
| Any echo, airborne / control sweeps | 22.9% (503 of 2,193) / 25.1% (1,858 of 7,416) | 48.6% (876 of 1,803) / 50.2% (2,477 of 4,931) |
| Ratio (95% interval) | 0.92 (0.82 to 1.02) | 0.97 (0.88 to 1.06) |
| Raised echo, ratio | 0.83 (0.69 to 0.98) | 0.96 (0.80 to 1.16) |
| New echo, ratio | 0.80 (0.65 to 0.96) | 1.14 (0.68 to 1.81) |
| Held-out AUC (95% interval) | 0.499 (0.479 to 0.518) | 0.483 (0.454 to 0.514) |
| Held-out model hit rate, airborne / control | 3.0% / 4.1%, ratio 0.75 (0.45 to 1.22) | 6.8% / 6.3%, ratio 1.07 (0.73 to 1.51) |
| Held-out AUC with a synthetic slow target of -10 / 0 / 5 / 10 dBZ | 0.82 / 0.88 / 0.93 / 0.97 | 0.62 / 0.86 / 0.95 / 0.99 |

| 0 to 20 m/s | KHDC | TMSY |
|---|---|---|
| Held-out AUC (95% interval) | 0.524 (0.496 to 0.548) | 0.530 (0.499 to 0.560) |
| Held-out model hit rate, ratio | 1.31 (0.95 to 1.75) | 1.10 (0.78 to 1.47) |
| The detector's own band, for comparison | AUC 0.519, ratio 1.36 | AUC 0.530, ratio 1.27 |

- No count is higher while a drone is airborne on either radar. On KHDC,
  raised and new slow echoes are rarer during flights, the same direction as
  the wide echo in the blade test.
- Removing the speed floor does not help the model.
- The synthetic targets show the test is not blind: a slow target of 0 dBZ
  would have been found on both radars had it reached the files. The
  targets are added after the radar's own filters, so this says what the
  test could see, not what survives those filters.

A first run of this step counted echoes at exactly 1.0 m/s in the slow band,
because the limit was compared at 32-bit precision. That run gave one
nominally significant count on TMSY (any slow echo, per-flight difference
+3.2 points, p 0.011). With the band corrected it is +1.6 points, p 0.16. A
unit test now pins the band.

### Reflectivity-only gates: the hover channel

Added on 2026-12-04, after everything else in this report. Runs (UTC):
analyze 2026-12-04T21:51:39Z, replay 2026-12-04T21:51:29Z. The design was
fixed before either ran and nothing was changed afterwards except the
monitor's default, noted at the end.

The slow-echo test above still needs a velocity in the gate. But the radars
censor the velocity of an echo that sits in the clutter notch, so a drone
holding position would most likely reach the files as a gate that carries
reflectivity and no velocity. On KHDC that is about three quarters of the
path gates on Doppler sweeps (see
[Other counts](#full-log-retest-and-live-monitor)); on TMSY about one in
seven. None of them had been scored by anything.

The hover channel scores them, in three places:

- `drone-radar analyze` gains a third criterion, `hover`: a gate inside the
  path mask, reflectivity in the -5 to 30 dBZ band, an isolated point-like
  echo, and no velocity, on Doppler sweeps only. Ground clutter meets the
  same description, so the criterion means something only against the
  controls, through the same paired tests as the strict and loose criteria.
- The replay and the live monitor add a second cluster tracker fed by
  `grids.hover_gates`: the same gates, plus the requirement that the echo is
  new, at least 6 dB (`HOVER_RISE_DB`) above the gate's median over the past
  hour. That is what separates a hover from clutter in the live setting,
  together with the tracker's quiet-period rule. An alert from this channel
  is headed `SUSPECTED HOVERING DRONE` and carries `channel = hover` in the
  alert log. Nothing is calibrated: its likelihood ratio is 1, so its
  confidence is the base rate alone, and `drone-radar replay` is the only
  measure of its alert rate. `--no-hover` turns the channel off.

Two limits carry over from the slow-echo test. Nothing says that a hover's
echo survives the clutter filter at all, and the logged flights are the only
labels. One is new: a hover hit has no velocity, so the tracker's speed
bound, and the apparent ground speed, come only from how the hits moved
between sweeps.

**Backtest (`analyze`, the 30 sampled flights).** The strict and loose
results are unchanged. The hover criterion:

| Sweeps with a hover hit under the path | KHDC | TMSY |
|---|---|---|
| Airborne | 48.6% (104 of 214) | 2.1% (5 of 242) |
| Hour before/after | 48.3% (289 of 598) | 2.9% (19 of 653) |
| No-flight day | 42.8% (213 of 498) | 4.0% (19 of 478) |
| Paired difference vs before/after, p (one-sided) | -2.2 points, 0.70 | 0.0 points, 0.50 |
| Paired difference vs no-flight day, p (one-sided) | +6.9 points, 0.13 | -1.1 points, 0.74 |

On KHDC almost half of all sweeps have a point-like reflectivity-only echo
in the path mask whether or not a drone is up: that is the clutter the
backtest criterion, having no baseline, cannot set aside. On TMSY such
echoes are rare and no more common while airborne.

**Replay (`replay`, all 769 logged flights, with the 6 dB rise and the
tracker).** The model's own counts are unchanged from the section above.

| Hover channel | KHDC | TMSY |
|---|---|---|
| Alerts per armed hour (model, for comparison) | 13.65 (0.79) | 0.96 (0.63) |
| Alerts, all days | 6,933 in 508 h | 395 in 413 h |
| Flights with a hover alert at their path while airborne | 29 of 650 scored | 2 of 532 |
| Flights with a hover alert at their path in a control hour | 137 of 636 | 5 of 534 |
| Airborne sweeps with a hover cluster at the path | 1.7% (64 of 3,712) | 0.15% (3 of 2,013) |
| Control sweeps with a hover cluster at the path | 2.4% (258 of 10,697) | 0.11% (5 of 4,690) |
| Held-out flights alerted airborne / control | 9 of 275 / 63 of 288 | 1 of 210 / 1 of 225 |

- **The channel separates nothing.** On KHDC a hover cluster sits at a
  flight's path on a smaller share of sweeps while the drone is airborne
  than in the hours around it; on TMSY the shares are 3 sweeps against 5.
  Across both radars 31 flights had a hover alert at their path while
  airborne and 139 in a control hour.
- **On KHDC it is unusable live.** 13.7 alerts an hour against the 1 per
  hour budget the model's threshold was set to. The 6 dB rise and the
  quiet-period rule leave most of the reflectivity-only clutter standing:
  KHDC's velocity censoring over the city comes and goes from sweep to
  sweep, so a gate's median over the hour is often "empty" and almost any
  echo in it counts as new.
- **The one change made after the run:** the monitor now raises hover
  alerts only with `--hover`. The code and the replay counts are kept, so
  the channel can be read against a future log without rebuilding it.

### KHDC's surveillance sweeps

A WSR-88D scans each low tilt twice. The detector reads the second pass,
which carries velocity. The first pass, the surveillance cut, carries
reflectivity that is free of range folding, the dual-polarisation moments,
and a field the detector never had: the clutter filter power removed (CFP).
`drone-radar polar` reads the surveillance cuts of the two lowest tilts from
the raw volumes (5,209 volumes, 15,165 sweeps, none unreadable) onto the same
sector grids, and repeats the path-level test on 576 flights.

CFP records what the radar's filters did to each gate. The interface
document defines its codes: 0, no filter; 1, the point-clutter filter
replaced the gate; 2, only the polarisation moments were filtered; 8 and up,
the power in dB that the ground-clutter filter removed. Py-ART masks codes 0
and 1 together, so the reader here keeps the stored value.

Three nested models were fitted and tested on held-out days:

| Features | Held-out AUC (95% interval) | Hit rate ratio (95% interval) |
|---|---|---|
| Reflectivity: strength, rise over the gate's median, newness, neighbours | 0.500 (0.473 to 0.525) | 1.04 (0.74 to 1.41) |
| Plus differential reflectivity and correlation coefficient | 0.500 (0.472 to 0.527) | 1.08 (0.76 to 1.47) |
| Plus the clutter-filter record | 0.512 (0.486 to 0.538) | 1.07 (0.72 to 1.54) |

- Reflectivity without range folding does no better than the Doppler cut
  (0.519).
- The polarisation moments add nothing. Echo under a path has a mean
  correlation coefficient of 0.70 while airborne and 0.67 in the control
  hour, and a mean differential reflectivity of 2.0 and 1.8 dB: in both
  periods it is the low-correlation, positive-ZDR echo of insects and birds.

### The point-target filter

Seven counts were compared per sweep. Two columns are given for each: the
pooled rates, and a comparison that is fair to flights of different lengths
and to the time of day.

- **Weighted difference.** Each flight's rate while airborne minus its rate
  in the control hour, weighted by the sweeps behind it (a flight with `d`
  airborne and `c` control sweeps weighs `d*c/(d+c)`), in percentage points.
  Its p-value flips the sign of whole dates, because flights on one date
  share weather and often sweeps.
- **Other paths.** The same statistic with every flight given the path of a
  flight that flew at least 2 km away, flight times unchanged, 30 times
  over. Anything that follows the time of day rises under every path. A
  drone is under one.
- **Own minus other.** For each flight, its rise at its own path minus its
  mean rise at the other paths, weighted as above and flipped by date. A
  flight that no draw of other paths could measure is left out. (The first
  run subtracted each draw's weighted count instead, so the draws' own sweep
  numbers leaked in, and counted a flight no draw measured as zero; it gave
  +1.8 points, p 0.052, for the point filter. The rerun with the corrected
  statistic, and with echoes as faint as -10 dBZ counted as echo, changed
  only this column.)

| Count per sweep | Airborne / control | Weighted difference, own path (p) | Other paths, mean (range) | Own minus other (p) |
|---|---|---|---|---|
| Any echo | 84.3% / 85.1% | +0.0 (0.50) | -0.3 (-1.8 to +1.4) | +0.4 (0.36) |
| Raised echo | 59.0% / 63.4% | -3.6 (0.98) | -0.4 (-2.1 to +1.9) | -3.0 (0.96) |
| New echo | 33.2% / 31.4% | +0.2 (0.47) | +0.9 (-1.0 to +3.5) | -0.8 (0.67) |
| Point filter fired | 46.8% / 43.5% | +2.3 (0.10) | +0.3 (-2.1 to +2.5) | +2.1 (0.11) |
| A filter fired where it rarely does | 19.0% / 14.6% | +3.0 (0.024) | +1.8 (-0.6 to +4.4) | +1.3 (0.19) |
| of which the point filter | 9.7% (213 of 2,198) / 5.7% (420 of 7,365) | +2.3 (0.017) | +0.4 (-1.1 to +2.0) | +2.0 (0.043) |
| of which the ground-clutter filter | 12.0% / 10.2% | +1.7 (0.092) | +1.8 (+0.2 to +3.8) | +0.0 (0.50) |

"Where it rarely does" means a gate in which no filter acted on at least
three quarters of the past hour's sweeps.

- **The ground-clutter filter's rise is a time-of-day effect.** It is as
  large under other flights' paths as under the flight's own.
- **The point filter's rise is not.** No draw of other paths reaches the
  own-path value (0 of 30), and flight by flight the own path is 2.0 points
  above the other paths (p 0.043). In one-off splits made with the first
  run's statistic, it had the same sign in the training and held-out halves
  (+2.9 and +1.5 points) and in the earlier and later halves of the dates
  (+3.4 and +0.5).
- **It is larger where the beam is lower.** In a one-off split, also made
  with the first run's statistic, gates whose
  beam bottom is at or below 400 ft gave +3.0 points (own minus other +3.0,
  p 0.066, 219 flights); gates between 400 and 1,097 ft gave +1.2 (own minus
  other +0.9, p 0.15, 505 flights). In the low gates nearly all of the rise
  is in the training half (+4.6 points against +0.4 held out).
- **Raised echo is rarer under the flight's own path while it is airborne**
  (-3.6 points; other paths -0.4), though unevenly: -5.8 in the training
  half and -0.4 in the held-out half, and only in the gates above 400 ft
  (-4.4 there, +0.5 below).

**How much weight this carries.**

- The planned count was "a filter fired where it rarely does". Splitting it
  by filter came after seeing it rise, and the weighted statistic was chosen
  after the equal-weight one (which gives +1.2 points for the point filter,
  p 0.06).
- About 40 comparisons were run in this section. One at p 0.02 is expected
  by chance alone.
- The own-minus-other test, the strictest, sits at p 0.043; with the first
  run's statistic it sat at p 0.052. The statistic was corrected after a
  code review, not chosen for its result, but the move across 0.05 should
  not be read as a change in the evidence.
- The effect is about two extra sweeps in a hundred. The point filter fires
  under a path on nearly half of all sweeps anyway, on birds, aircraft and
  towers. It cannot say that a given flight was seen.

What makes it worth following is that it is the trace the physics predicts
and no other was found: a small strong target that the radar removes and
then notes having removed.

### Why a visible target is missing from the files

A point target of radar cross-section `s` fills a pulse volume `V` with an
equivalent reflectivity `Ze = s * wavelength^4 / (pi^5 * 0.93 * V)`, where
`V = pi * (range * beamwidth)^2 * gate / (8 ln 2)`.

| | KHDC at 70 km | TMSY at 25 km |
|---|---|---|
| Pulse volume | 1.9e8 m3 | 4.9e6 m3 |
| 0.01 m2 target at beam centre | about +13 dBZ | about +18 dBZ |
| 0.03 m2 target at beam centre | about +18 dBZ | about +22 dBZ |
| Weakest echo the radar can report at that range | about -7 dBZ | about -17 dBZ |
| Synthetic moving target: share of held-out airborne sweeps flagged at 10 / 15 dBZ | 75% / 93% | 50% / 65% |
| Synthetic slow target: share flagged at 5 / 10 dBZ | 76% / 93% | 79% / 96% |

- Over the city KHDC's beam centre is 660 to 740 m up, so a drone at 120 m
  sits near the lower half-power edge and loses about 6 dB, and is close to
  the radar horizon. TMSY's beam, 195 to 324 m at its centre, covers drone
  heights.
- Echoes of the predicted strength are not in either radar's files. Either
  the airframe reflects far less than a small quadcopter is measured to, or
  the radars remove it.
- Both radars do remove such echoes. The WSR-88D's point-clutter filter
  compares each gate with gates around it and, where one stands out,
  discards its power and interpolates from the neighbours. TDWR's
  point-target filter interpolates over them in the base data and leaves no
  flag, per the 2010 Lincoln Laboratory report on its processor. The
  WSR-88D's threshold is an adaptable parameter between 0 and
  30 dB; its setting at KHDC was not found.
- The ground-clutter filter removes echo near zero velocity where the radar
  judges a gate to be clutter, which is what a hovering airframe looks like.

### Raw pulse data

- KHDC was recording pulse (Level I) data locally throughout. Bit 5 of
  halfword 14 of the radar status message is set in all five volumes
  sampled between 2026-01-11 and 2026-11-28, and the interface document
  defines that bit as local time-series recording.
- Per the Radar Operations Center's 2023 paper, the recorder is a 2 TB
  rolling buffer at the radar. Nothing is sent out in real time. The Center
  picks cases, retrieves them, and deposits them at NCEI, where they are
  public. A search of that archive's index found 48 sites and no KHDC.
- No request route for outside researchers was found. A collection would
  have to be arranged with the Center before the buffer is overwritten.
- No public archive of TDWR pulse data was found.

### Other radar sources

A survey of everything that covers New Orleans and is free or cheap:

| Source | Obtainable | Archive for the logged flights | Could it see a 2 kg drone below 334 m? |
|---|---|---|---|
| FAA airport radar recordings (New Orleans approach control), by FOIA | By request, with fees | Last 45 days only | Unknown. The only route to raw radar plots; the radar's sensitivity is ample, its clutter rejection and tracker are the obstacles |
| FAA SWIM terminal track feed (STDDS TAIS) | Free, self-service sign-up | None, live only | Unlikely. Tracks without a flight plan are published; tracks without a transponder are unconfirmed |
| Own marine FMCW radar at a launch site | Buy, about $500 to $2,000 | None | Yes, to about 250 to 400 m in a published test with a DJI Phantom |
| Passive radar with a software-defined radio and TV transmitters | Build, about $450 to $700 | None | Unproven at this cost. Professional systems report 1.6 to 5 km; hobby builds show aircraft only |
| 60 GHz radar module | Buy, about $150 to $300 | None | Yes, to about 80 m |
| Other NEXRAD sites | Free | Yes | No. Beam centres over the city are 3.4 km up or more |
| Private X-band network (Chauvin) | Commercial | Unknown | No. Beam about 1 km up; no public base data |
| ADS-B archives | Free | Yes | No. Drones are barred from broadcasting; useful only to label aircraft |
| Satellite radar, port and Coast Guard radar, TV-station radar | - | - | No, or not public |

- FAA terminal facilities must record tracking messages and target reports
  and keep them 45 days, and FOIA requests for radar data are answered in
  the data's native format. 332 of the 769 flights analysed here took off
  on or after 2026-10-19, 45 days before this was written, so a request
  made now could cover nearly half of them, and each day of delay loses
  flights. A draft request and the list of flight times are in
  `docs/faa-records-request.md` and `docs/faa-records-request-windows.csv`.
- The feed and the hardware options can only be tested on flights yet to
  come.

### Inference

- **The radars see the drones and delete them.** This rests on the
  reflectivity a drone should produce, the documented point filters, the
  synthetic-target results, and the point-filter count. The drones'
  cross-section was not measured, and the count is not established.
- **Raised and slow echoes are rarer under a path during a flight because
  the point filter smooths the gates around the target.** The heights
  argue against it: the point-filter rise is largest in the gates below
  400 ft and the raised-echo deficit is in the gates above. An alternative
  is that flights are launched in calmer air. Neither was tested.
- **Pulse data, or moment data with the point filter off, would settle it.**
  Neither is public for KHDC.

### Not verified

- The drones' radar cross-section. 0.01 to 0.03 m2 is the range measured
  for small quadcopters, not for a Skydio X10.
- That CFP code 1 is written for every gate the point filter replaces, and
  the filter's threshold at KHDC.
- The point-filter result. It needs a test fixed in advance on flights
  logged after 2026-11-28: the weighted difference in "point filter fired
  where no filter usually acts", own path minus other paths, one-sided,
  flipping dates. At the size seen here that takes roughly 800 to 1,300 new
  flights.
- The split by beam height, the training and held-out halves, the earlier
  and later halves, and the status-bit check were one-off scripts, not
  pipeline steps. The split used 20 draws of other paths, not 30, and the
  first run's own-minus-other statistic; none was rerun after it was
  corrected.
- Whether New Orleans approach control is one of the facilities in the SWIM
  feed, which radar it uses, and whether its recordings hold returns with no
  transponder. Hardware prices and the licence needed to run a marine radar
  on land.
- The survey of other sources and the sensitivity table were compiled by
  research sub-agents. Re-read for this report: the FAA order's retention
  and FOIA paragraphs, the interface document's CFP and status-bit
  definitions, the point-target passage of the TDWR report, and the
  arithmetic of the table. The rest was not re-read.
- No public study detecting a small drone in operational NEXRAD or TDWR
  data was found. A search cannot prove there is none.

### Sources

- WSR-88D interface control document for the RDA/RPG, 2620002AA (CFP codes,
  status message):
  <https://www.roc.noaa.gov/public-documents/icds/2620002AA.pdf>
- Krause and others, "Acquisition and Archiving of WSR-88D Level 1 Data",
  2023:
  <https://ams.confex.com/ams/40RADAR/webprogram/Manuscript/Paper425995/KrauseEtAl_2023_AcquisitionAndArchivingOfWSR-88DLevel1Data.pdf>
- NCEI, NEXRAD Level I event data:
  <https://www.ncei.noaa.gov/metadata/geoportal/rest/metadata/item/gov.noaa.ncdc:C01597/html>
- Cho, MIT Lincoln Laboratory ATC-363, 2010 (TDWR point-target filter):
  <https://www.ll.mit.edu/sites/default/files/publication/doc/2018-12/Cho_2010_ATC-363_WW-20740.pdf>
- Torres and Zrnic, NSSL reports 10 and 14 (WSR-88D point-clutter and
  ground-clutter filters):
  <https://www.nssl.noaa.gov/publications/rv-ambiguity/Report_10.pdf>,
  <https://www.nssl.noaa.gov/publications/rv-ambiguity/Report_14.pdf>
- Radar Operations Center, "NEXRAD Technical Information" (sensitivity):
  <https://roc.noaa.gov/public-documents/wsr88d/NEXRAD-Technical-Information.pdf>
- FAA Order JO 7210.3, paragraphs 12-2-1 and 12-2-2 (recording and 45-day
  retention) and 4-8-2 (FOIA for radar data):
  <https://www.faa.gov/air_traffic/publications/atpubs/foa_html/chap12_section_2.html>,
  <https://www.faa.gov/air_traffic/publications/atpubs/foa_html/chap4_section_8.html>
- FAA SWIM terminal data (STDDS):
  <https://www.faa.gov/air_traffic/technology/swim/stdds>
- Rudys and others, "Investigation of UAV Detection by Different Solid-State
  Marine Radars", 2022: <https://www.mdpi.com/2079-9292/11/16/2502>
- Martelli and others, DVB-T passive radar against small drones, 2020:
  <https://iris.uniroma1.it/retrieve/e3835325-a050-15e8-e053-a505fe0a3de9/Martelli_Post-print_DVB-T-based_2020.pdf>
- Orzel and others, drone observations with a polarimetric weather radar,
  2017:
  <https://ams.confex.com/ams/38RADAR/webprogram/Handout/Paper321077/AMS_2017_KOrzel_Final.pdf>
- 14 CFR 107.53 (no ADS-B Out on small drones):
  <https://www.law.cornell.edu/cfr/text/14/107.53>

## First test on newly posted flights

Added 2026-12-09 local time. Flight layer read 2026-12-09T22:28:03Z by replay
run 20261209T222447Z, which finished 2026-12-09T22:38:17Z.

By 2026-12-09 the city's ArcGIS flight layer listed 842 flights, 68 more
than the copy the sections above used. The 62 with a takeoff on or after
2026-12-02 are the first flights logged after the model was built
(2026-12-03T17:57:59Z), so none of their days is a training day: every one
of them is a held-out test. The Socrata log had not changed (742 rows, the
latest takeoff 2026-11-05). Every detection route was scored against them.

**Answer: none of them detects the flights.**

| Detector | Flights with a detection at the path while airborne | Detections at the path in the control period |
|---|---:|---:|
| FAA terminal tracks with no transponder (SWIM) | 0 of 50 | 1 record in 1,303 minutes |
| Live monitor on the server | 0 of 45 it could alert on | 3 flights |
| Replay, model, KHDC | 0 of 54 scored | 0 of 57 |
| Replay, model, TMSY | 0 of 43 scored (1 in the 13 minutes after landing) | 1 of 45 |
| Replay, hover channel, KHDC | 5 of 54 scored | 12 of 57 |
| Replay, hover channel, TMSY | 0 of 43 scored | 0 of 45 |

"At the path" is within 750 m of the logged path. The control period is the
hour before takeoff and the hour after landing, leaving out the 13 minutes
after landing, as in the sections above.

### FAA terminal tracks

`swim-trial/swim.sh match`, on the recording from 2026-12-04T16:01:22Z to
2026-12-09T22:20:42Z (126.2 hours with the recorder receiving). 50 logged
flights fall in it, all usable. Of 13,205 records with no transponder, none
was within 750 m of a path while the drone was airborne (597 minutes), and
one was in the control periods (1,303 minutes). No flight had more while
airborne than in its control period.

### Live monitor

The monitor's alert log (`alerts.csv`, pulled from the server) against the
62 paths. The server took over at 2026-12-04T17:38Z, so 50 flights fall in
its time; the monitor's own log shows it able to alert for most of the
airborne time of 45 of them and suspended for rain for most of 3. The 12
earlier flights were in the laptop's time, for which no status log was kept.

- No alert within 750 m of any path while airborne. The nearest was 906 m,
  on the flight of 2026-12-06T15:53Z, one of 15 alerts across the city in a
  burst just before rain.
- One flight (takeoff 2026-12-07T23:21Z) had an alert within 750 m in the
  13 minutes after landing, at 2026-12-07T23:46:23Z. It was one of six
  alerts across the city in the same sweep, near sunset.
- Three flights had an alert at the path in the control period.

The monitor raised 660 alerts from 2026-12-03 to 2026-12-09 (650 on TMSY,
10 on KHDC), and withdrew 45 more for rain. That is about 4 an hour, where
the replay in [Full-log retest and live monitor](#full-log-retest-and-live-monitor)
led to an expectation of 0.7 an hour per radar. 402 of them fell between
2026-12-05T18:00Z and 2026-12-06T18:00Z, spread across the city, in the day
before rain arrived. The withdrawal only reaches back 30 minutes.

### Replay of the model and the hover channel

The live server runs without `--hover`, so the hover channel was tested
only by replay. One run on an AWS analysis machine fetched the full flight
log into a separate data directory (`data/dec`), kept the 62 new flights,
downloaded and scanned their radar (876 volumes, 3.89 GB; 4 could not be
scanned), and ran `drone-radar replay` with the model file committed in
`results/monitor_model.json`. Nothing was retrained.

- **Model.** KHDC raised 10 alerts in 39.4 armed hours and TMSY 129 in
  28.5. No sweep had an active cluster at a path while the drone was
  airborne, on either radar.
- **Hover channel, TMSY.** No alerts at all in 28.5 armed hours.
- **Hover channel, KHDC.** 654 alerts in 39.4 armed hours, 16.6 an hour. A
  hover cluster sat at a path on 9 of 245 sweeps while the drone was
  airborne (3.7%) and on 22 of 1,074 control sweeps (2.0%). Fisher's exact
  test on those counts gives p = 0.16 (two-sided), and sweeps a few minutes
  apart are not independent, so the true evidence is weaker still. Four of
  the six flights with a cluster at their path while airborne flew on the
  same night, 2026-12-09 from 01:24Z to 03:41Z. The strongest single case
  is the flight of 2026-12-09T02:42Z: a cluster at the path on 3 of 9
  airborne sweeps and 0 of 5 control sweeps.

### Inference

- **This is the held-out test the earlier sections could only simulate,
  and it is null on every route.** The point-filter trace in
  [The point-target filter](#the-point-target-filter) was not retested:
  `polar` was not run on these flights, and 62 flights are far fewer than
  the 800 to 1,300 that test needs.
- **The hover channel should stay off on the live server.** At 16.6 alerts
  an hour on KHDC it would send about 400 emails a day, and its excess
  under the paths is not distinguishable from chance.
- **The rise in live alerts before the rain of 2026-12-06 is most likely
  clear-air echo (birds, insects or refraction ahead of the front).** None
  of those alerts fell on a logged flight. That does not make them noise:
  an echo with no logged flight may be an aircraft the log does not list.

### Not verified

- The live-monitor scoring and the Fisher test were one-off scripts, not
  pipeline steps. The live scoring counts an alert at the path by its
  reported position alone, without the replay's cluster rule.
- Which part of each flight the monitor could alert for is read from its
  status lines, written every two minutes, not from each volume.
- The monitor on the server stopped and restarted at 2026-12-09T22:21:50Z
  with no command from this work. The cause was not looked into.
- The 2026-12-09T02:42Z hover case was not looked at in the radar data.

## Files

- `results/new_flights_2026-12/`: the first test on newly posted flights.
  `monitor_replay.json` and `monitor_replay_flights.csv` are the replay of
  the 62 flights; `swim_match.json` is the FAA-track comparison;
  `live_monitor_flights.csv` has one row per flight with the live
  monitor's alerts at its path.
- `results/monitor_model.json`: the trained models, thresholds, bounds and
  every full-log test result; the monitor loads it.
- `results/model_flights.csv`: per-flight sweep and hit counts from the
  full-log test.
- `results/model_sensitivity.json`: the synthetic-target sensitivity check.
- `results/monitor_replay.json`, `results/monitor_replay_flights.csv`: the
  monitor's alert rule replayed over all cached radar (`drone-radar replay`):
  alerts raised, and the flights with an alert at their path. The hover
  channel's counts sit under `hover` and in the `hover_` columns.
- `results/flight_envelope.json`: speed and reach measured from the logged
  paths, with the sources for each bound.
- `results/unlogged.json`, `results/unlogged_alerts.csv`: the evaluation that
  allows for aircraft the log does not list (`drone-radar unlogged`), and
  every replayed alert with what could explain it and how it moved.
- `results/blade_signature.json`: the spectrum-width check for rotor blades
  (`drone-radar blades`).
- `results/slow_echo.json`: the path test with the speed floor removed, for
  slow and hovering drones (`drone-radar slow`).
- `results/surveillance_cut.json`: the path test on KHDC's surveillance
  sweeps, with the dual-polarisation moments, the clutter-filter record and
  the other-paths control (`drone-radar polar`).
- `docs/faa-records-request.md`, `docs/faa-records-request-windows.csv`: a
  draft FOIA request for the FAA's airport radar recordings, not sent, and
  the logged flight times it covers.
- `results/ceiling_400ft/`: the same two outputs for the 400 ft ceiling.
- `results/one_radar/KHDC/`, `results/one_radar/TMSY/`: model, replay and the
  same two outputs with one radar run alone (`--radars`).
- The `unlogged.json` files in those two folders were not rerun: their
  other-days test (`versus_other_days`) moves alerts by 24-hour periods, as
  the first run of the main one did.

- `results/flights.csv`: one row per sampled flight, with geometry, expected
  dBZ, sweep counts, hit counts and rates per radar and period.
- `results/sweeps.csv`: one row per scored sweep.
- `results/summary.json`: thresholds, pooled rates, every test.
- `results/verification.json`: Step 1 check output.
- `results/plots/`: the figures above.
