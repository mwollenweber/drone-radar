# Do NOPD drone flights show up in public weather radar data?

Analysis run: 2026-12-02T16:09:25Z. All times in this report are UTC, ISO 8601.

## Result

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

## Live monitor

`drone-radar monitor` watches new KHDC and TMSY volumes and prints an alert
for each suspected flight over New Orleans. Added 2026-12-02 after the
experiment above; its parameters were committed (`340ad46`) before its
backtest was run and have not been changed since.

### How it decides

1. Every gate inside the eight NOPD police district polygons (from
   data.nola.gov) on Doppler sweeps of the lowest two tilts is tested with the
   experiment's strict criterion, without the path-alignment test since there
   is no path.
2. A suspected flight is a new, persistent cluster: hits on at least 3 sweeps
   within 12 minutes and 500 m of each other, at a spot with at most 1 hit
   sweep in the 30 minutes before that. One alert per spot per 30 minutes.
3. The alert notes whether the cluster is within 1 km of a known NOPD launch
   site, meaning a 100 m cell the Socrata log shows at least 3 launches from
   (28 such sites).
4. Confidence is the share of the log's span with a logged flight launched
   within 1 km of the spot, multiplied through by the radar's backtest
   likelihood ratio.

### Confirmed: backtest against logged flights

The cluster logic was replayed over the cached volumes for the 27 dry sampled
flights. A cluster counts as "at the flight" within 750 m of the logged path.

| Radar | Flights | Sweeps with a cluster at the path, drone airborne | Same, hour before/after | Likelihood ratio (95% CI) | Permutation p (two-sided) |
|-------|--------:|--------------------------------------------------:|------------------------:|--------------------------:|--------------------------:|
| KHDC | 21 | 2.2% (4 of 180) | 4.4% (15 of 343) | 0.55 (0.15 to 1.62) | 0.31 |
| TMSY | 19 | 3.0% (6 of 198) | 3.8% (14 of 373) | 0.84 (0.16 to 4.12) | 0.71 |

- A cluster appeared at the path during 4 of 21 KHDC flights and 4 of 19 TMSY
  flights, against 7 and 5 flights in the control hour.
- City-wide, the replay raised 52 alerts per hour on KHDC and 77 per hour on
  TMSY.
- A live run at 2026-12-02T16:41Z processed the previous hour of volumes and
  printed 28 alerts. The highest confidence was 0.21%, and 4 were near a known
  launch site.

### Inference

- **The monitor does not detect drones.** Both likelihood ratios are below 1
  with intervals that span 1, so an alert carries no information about whether
  a drone is present. Because the base rate of a logged flight near any one
  spot is a fraction of a percent, every alert comes out "very low".
- **Proximity to a known site is a prior, not evidence.** It raises the base
  rate; it says nothing about what the radar saw.
- The alert volume is what the experiment's 29% to 40% per-sweep false-alarm
  rate predicts once it is applied to every gate over the city.

### Not verified

- Whether any cluster rule would do better. Only this one, fixed in advance,
  was tried.
- Behaviour in rain. The monitor has no precipitation screen.
- How promptly volumes reach the bucket, and so how far behind real time the
  alerts run.
- Flights outside the public log. The backtest can only score against logged
  flights, and the control hour may contain unlogged ones.

## Files

- `results/monitor_backtest.csv`, `results/monitor_calibration.json`: the
  monitor's per-flight replay results and the calibration it loads.

- `results/flights.csv`: one row per sampled flight, with geometry, expected
  dBZ, sweep counts, hit counts and rates per radar and period.
- `results/sweeps.csv`: one row per scored sweep.
- `results/summary.json`: thresholds, pooled rates, every test.
- `results/verification.json`: Step 1 check output.
- `results/plots/`: the figures above.
