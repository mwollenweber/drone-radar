"""Fixed inputs and analysis thresholds.

The sections up to and including "Statistics" are pre-registered: every
threshold in them was written down before any radar data was looked at, and
none may be changed in response to what the analysis shows.

The sections after that are not pre-registered. "Live monitor" was fixed
before its backtest but after the first experiment's results were known.
"Trained model" and "Flight envelope" were written after the fixed-rule
monitor failed its backtest, and some of their values were chosen with radar
results in view (see the note on ``SCORE_QUANTILES``). The distance bound and
the known launch sites are measured from every logged flight, including those
on held-out test days.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

FEET_TO_M = 0.3048

# --- Data sources (the only approved network endpoints) ---------------------
SOCRATA_RESOURCE_URL = "https://data.nola.gov/resource/ay9z-ynxz.csv"
SOCRATA_COLUMNS = (
    "flight_id",
    "serial",
    "latitude",
    "longitude",
    "takeoff_datetime",
    "landing_datetime",
    "total_flight_time",
    "deployment_purpose",
)
# Step 1 found that the Socrata "floating" timestamps equal the ArcGIS UTC
# epoch times truncated to the minute in every month of 2026, so they are UTC,
# not US Central. `drone-radar verify` re-checks this on every run.
SOCRATA_TZ = "UTC"

ARCGIS_ITEM_ID = "918de1931f864bf3a0c10dd6b00499e9"
ARCGIS_LAYER_URL = (
    "https://services7.arcgis.com/mnhQTdIYDA7UoY2l/arcgis/rest/services/"
    "bbe82a3b-5931-40c7-b848-f921b8da0373-production/FeatureServer/0"
)
# Attribute fields only. The layer also carries a pilot e-mail field that the
# analysis has no use for, so it is never requested.
ARCGIS_INDEX_FIELDS = ("ObjectId", "flight_id", "takeoff", "landing", "Shape__Length")

NEXRAD_BUCKET = "unidata-nexrad-level2"


# --- Radars ------------------------------------------------------------------
@dataclass(frozen=True)
class RadarSite:
    """Static description of one radar.

    Attributes:
        site_id: Four-letter identifier used in the S3 key layout.
        latitude: Antenna latitude, degrees north.
        longitude: Antenna longitude, degrees east.
        antenna_msl_m: Feedhorn height above mean sea level, metres.
        beamwidth_deg: Full 3 dB beamwidth, degrees.
        gate_m: Range gate spacing, metres.
        wavelength_m: Nominal wavelength, metres (not read from the files).
        lowest_tilt_deg: Nominal lowest elevation angle, degrees.
    """

    site_id: str
    latitude: float
    longitude: float
    antenna_msl_m: float
    beamwidth_deg: float
    gate_m: float
    wavelength_m: float
    lowest_tilt_deg: float


KHDC = RadarSite("KHDC", 30.519, -90.407, 157 * FEET_TO_M, 0.95, 250.0, 0.100, 0.3)
TMSY = RadarSite("TMSY", 29.9385, -90.3811, 99 * FEET_TO_M, 0.55, 150.0, 0.0533, 0.3)
# Every radar the project knows. RADARS is the selection (`--radars`); rain is
# still watched on all of these, since training holds detection on rain seen
# by any radar.
ALL_RADARS: dict[str, RadarSite] = {"KHDC": KHDC, "TMSY": TMSY}
RADARS: dict[str, RadarSite] = dict(ALL_RADARS)

# --- Flight sampling ----------------------------------------------------------
MIN_FLIGHT_SECONDS = 600.0
SAMPLE_SIZE = 30
SAMPLE_SEED = 20261202

# --- Windows and controls -----------------------------------------------------
CONTROL_MINUTES = 60
VOLUME_LOOKBACK_MINUTES = 15  # also fetch the volume already in progress at window start
N_CONTROL_DAYS = 3
MAX_CONTROL_DAY_OFFSET = 21

# --- Gate mapping -------------------------------------------------------------
N_LOWEST_TILTS = 2
PATH_DENSIFY_M = 50.0
BUFFER_GATES = 1  # one gate in range and one radial in azimuth
WINDOW_MARGIN = 2  # extra cells kept around the buffered mask for neighbour tests

# --- Precipitation screen -----------------------------------------------------
CITY_LAT = 29.95
CITY_LON = -90.07
CITY_RADIUS_M = 25_000.0
PRECIP_BEAM_HEIGHT_M = 2000.0  # use the sweep whose beam centre is nearest this height
PRECIP_DBZ = 20.0
PRECIP_RHOHV = 0.95  # applied only when the sweep carries correlation coefficient
PRECIP_AREA_FRACTION = 0.01

# --- Detection (pre-registered) -----------------------------------------------
HIT_DBZ_MIN = -5.0
HIT_DBZ_MAX = 30.0
HIT_MIN_ABS_VELOCITY = 1.0  # m/s, "non-zero" means clear of the clutter-filter notch
MAX_DRONE_SPEED = 20.0  # m/s, assumed top speed of the airframe
VELOCITY_TOLERANCE = 1.0  # m/s
POINT_NEIGHBOUR_DB = 6.0
POINT_MAX_NEIGHBOURS = 3

# Secondary, threshold-free statistic: the mean over Doppler sweeps of the
# strongest echo in the path mask with |v| >= HIT_MIN_ABS_VELOCITY. It was
# added after one smoke-test volume per radar showed that HIT_DBZ_MIN sits
# near the TMSY noise floor, and before any flight-versus-control comparison
# had been computed. HIT_DBZ_MIN itself was left as first written.

# --- Prior estimate under test -------------------------------------------------
PRIOR_RCS_M2 = 0.01
PRIOR_DBZ_RANGE = (9.0, 14.0)
ASSUMED_ALTITUDES_M = (60.0, 120.0)  # the flight log carries no altitude
DIELECTRIC_K2 = 0.93

# --- Statistics ----------------------------------------------------------------
PERMUTATION_RESAMPLES = 99_999
PERMUTATION_SEED = 20261202

# --- Live monitor (fixed before the backtest was run; not tuned afterwards, ------
# --- except CLUSTER_WINDOW_MIN, as noted below) ---------------------------------
# "Over New Orleans" means inside NOPD's own police district polygons.
CITY_BOUNDARY_URL = "https://data.nola.gov/resource/evki-aju8.geojson"
# A known NOPD drone location is a spot the public log shows repeated launches from.
KNOWN_SITE_GRID_DEG = 0.001  # about 100 m
KNOWN_SITE_MIN_LAUNCHES = 3
KNOWN_SITE_NEAR_M = 1000.0
# A suspected flight is a new, persistent cluster of point echoes: hits on at
# least CLUSTER_MIN_SWEEPS Doppler sweeps within CLUSTER_WINDOW_MIN minutes and
# CLUSTER_RADIUS_M of each other, at a spot that was quiet (no more than
# CLUSTER_MAX_QUIET_HITS sweeps with a hit) over the CLUSTER_QUIET_MIN minutes
# before that.
#
# CLUSTER_WINDOW_MIN is the one value here changed after the backtest. It was
# 12 until 2026-12-02. TMSY's low sweeps come 359.9 s apart, so three of them
# span 719.8 s: 0.2 s inside a 12 minute window. On 7.6% of TMSY's low sweeps
# over the full log a gap ran long, the window held only two low sweeps and no
# alert was possible. 13 minutes holds three across the usual long gap (about
# 390 s) and leaves 0.3% of low sweeps short. The change was made for that
# timing reason and the model was then rebuilt; it was not chosen by comparing
# detection results.
CLUSTER_WINDOW_MIN = 13.0
CLUSTER_MIN_SWEEPS = 3
CLUSTER_RADIUS_M = 500.0
CLUSTER_QUIET_MIN = 30.0
CLUSTER_MAX_QUIET_HITS = 1
CLUSTER_MIN_QUIET_SWEEPS = 3
ALERT_REFRACTORY_MIN = 30.0
# A gap longer than this between sweeps that can hold a hit starts the tracker
# over, in the replay that calibrates the threshold and in the live monitor
# alike. Gaps this long are also left out of the armed hours.
TRACKER_RESET_GAP_S = 900.0
ALERT_MAX_AGE_MIN = 30.0
# History read on a fresh start. An alert needs BASELINE_MIN_SWEEPS earlier
# sweeps for the per-gate baseline, then CLUSTER_MIN_QUIET_SWEEPS scored sweeps
# that have aged past the cluster window. At one low sweep per 10 minute volume
# that takes 80 minutes; 120 leaves the tracker armed for the whole of
# ALERT_MAX_AGE_MIN. (This was 60 until review showed a fresh start could not
# alert for most of its first hour. It is an operating setting, not a detection
# threshold.)
MONITOR_PRIME_MIN = 120.0
MONITOR_RETAIN_MIN = 180.0
MONITOR_INTERVAL_S = 120.0
# A volume that cannot be downloaded is retried on later polls this many times
# in all, then skipped so that it cannot hold up the volumes behind it.
MONITOR_MAX_ATTEMPTS = 5
# The monitor re-reads the public flight log when its own copy is older than
# this, so that launch sites and base rates follow the log.
FLIGHT_LOG_MAX_AGE_H = 24.0
# Below this apparent ground speed the hits are reported as not having moved:
# one 150 m gate over a 13 minute window is about 0.2 m/s.
TRACK_MIN_SPEED = 0.5
ALERT_LOG_FILE = "alerts.csv"
# Backtest: a cluster counts as "at the flight" within this distance of its path.
BACKTEST_MATCH_M = 750.0
BACKTEST_BOOTSTRAP = 2000
# Confidence prior: share of the log's span with a logged flight launched nearby.
PRIOR_RADIUS_M = 1000.0
PRIOR_FLOOR = 1e-5

# --- Trained model (second iteration, after the fixed-rule monitor failed) ------
# Canonical sector grid per radar, so a gate can be compared with its own past.
RAY_SPACING_DEG = {"KHDC": 0.5, "TMSY": 1.0}
RAY_OFFSET_DEG = {"KHDC": 0.25, "TMSY": 0.0}
FIRST_GATE_M = {"KHDC": 2125.0, "TMSY": 0.0}
# Per-gate baseline: the previous sweeps of the same tilt.
BASELINE_MINUTES = 60.0
BASELINE_MAX_SWEEPS = 12
BASELINE_MIN_SWEEPS = 4
EMPTY_GATE_DBZ = -10.0  # stands in for "no echo" when a gate's baseline is empty
# Train on flights from 60% of flight days, test on the rest (split by local date).
TRAIN_FRACTION = 0.6
SPLIT_SEED = 20261202
MODEL_L2 = 1.0
PATH_FALSE_ALARM = 0.05  # per-sweep false-alarm rate used for the path-level test
# Monitor threshold: the lowest score threshold whose city-wide alert rate on
# training days is within this budget, per radar.
TARGET_ALERTS_PER_HOUR = 1.0
# Candidate thresholds are quantiles of the city-wide gate scores on training
# days. (A fixed grid of score values was tried first; the fitted scores sit so
# close to 0.5 that it stepped from 26 alerts per hour straight to none.)
SCORE_QUANTILES = (0.99, 0.995, 0.998, 0.999, 0.9995, 0.9998, 0.9999, 0.99995, 0.99999)
SCORE_SAMPLE_FRACTION = 0.1
AUC_BOOTSTRAP = 500
# Likelihood ratios are shrunk toward 1 by this many pseudo-hits, shared between
# the two periods in proportion to how many sweeps each has.
LR_PRIOR_HITS = 2.0
# Strengths of the synthetic target used to measure the pipeline's sensitivity.
SENSITIVITY_DBZ = (-10.0, -5.0, 0.0, 5.0, 10.0, 15.0)
# Precipitation: detection is suspended this long either side of a wet volume.
# Live, "before" cannot be known in advance: when a wet volume arrives the
# monitor discards the sweeps from this long before it and withdraws any alert
# raised in them.
PRECIP_HOLD_MIN = 30.0

# --- Flight envelope: what a logged NOPD flight can look like -------------------
# Height. The flight logs carry no altitude. NOPD Operations Manual Chapter 43.5
# (revised 2026-07-01), paragraph 50(d): "The sUAS shall not be operated above an
# altitude of 400 feet Above Ground Level (AGL), except in those situations
# allowed by FAA regulations." 14 CFR 107.51(b) sets the same ceiling, with an
# exception: within a 400 foot radius of a structure a drone may fly up to 400
# feet above the structure's top.
#
# Until 2026-12-03 the ceiling here was 400 ft and the exception was not
# modelled. It is now taken at its most generous: 400 ft above the tallest
# building in New Orleans, applied over the whole city. That building is the
# Hancock Whitney Center, 701 Poydras Street, 697 ft (212 m). The rule itself
# only allows the extra height within 400 ft of each structure, so this bound
# is higher than the law permits almost everywhere; it was chosen so that no
# lawful flight is left out. `BASE_ALTITUDE_FT` keeps the plain ceiling for
# comparison.
BASE_ALTITUDE_FT = 400.0
TALLEST_BUILDING_FT = 697.0
MAX_ALTITUDE_FT = TALLEST_BUILDING_FT + BASE_ALTITUDE_FT
MAX_ALTITUDE_M = MAX_ALTITUDE_FT * FEET_TO_M
# Beam heights are above mean sea level and the ceiling is above ground. There
# is no terrain model: the ground over the city is taken as sea level.
GROUND_MSL_M = 0.0
MAX_ALTITUDE_MSL_M = GROUND_MSL_M + MAX_ALTITUDE_M
# Speed. The logs carry no speed and the policy sets none. 14 CFR 107.51(a)
# allows 87 knots (44.7 m/s); the airframe's published top speed is 20 m/s, and
# steps along logged paths stop at about 20 m (`drone-radar envelope`), so
# MAX_DRONE_SPEED above (20 m/s) is used as the bound.
FAA_MAX_SPEED_M_S = 87 * 0.514444
# Distance. The farthest any logged flight went from its own launch point is
# 3,249 m (`drone-radar envelope`), rounded up here. That maximum, like the
# list of known launch sites, comes from all logged flights, test days included.
MAX_SITE_DISTANCE_M = 3250.0
LOWEST_TILTS = {"KHDC": (0.3, 0.5), "TMSY": (0.3, 1.0)}

# --- Unlogged flights (added 2026-12-03, with every result above already known) --
# The log names NOPD's flights only, so sweeps with no logged flight are
# unlabelled, not empty. Shares of unlabelled sweeps assumed to hold a real
# object when restating the AUC and likelihood ratio.
UNLABELLED_SHARES = (0.0, 0.1, 0.25, 0.5, 0.75)
# One radar confirms another's hit within this distance, on its sweep nearest
# in time and no more than this far off. Chance is measured at these shifts.
CROSS_RADAR_MATCH_M = 750.0
CROSS_RADAR_MAX_GAP_S = 180.0
CROSS_RADAR_SHIFTS_MIN = (20, 30, 40, 50, 60)
# Chance for "an alert at a flight's path" is measured by moving each alert
# these many days earlier and later and testing it against that day's flights.
PLACEBO_DAY_SHIFTS = tuple(range(1, 29))
# A sweep with more gates than this over the score threshold is called a
# crowded sky: the echo is spread over the watched area, so no single gate can
# be put down to one aircraft. Chosen on 2026-12-03 with the replay in view (a
# typical sweep has 2 to 7 such gates); it sorts alerts for description and
# changes no detection.
CROWDED_SKY_HITS = 10
# An echo that is one object on a steady course must move the way its Doppler
# velocity says: the two may differ by this much (one gate over a cluster
# window is under 0.5 m/s).
KINEMATIC_TOLERANCE_M_S = 2.0

# --- Rotor blades (added 2026-12-03, with every result above already known) ---
# Spectrum widths that count as wide, m/s. Fair-weather echo has a median near
# 2 m/s and echo with birds near 3 (Fang, Doviak and Melnikov 2004).
WIDE_SPECTRUM_M_S = (2.0, 4.0, 6.0)
# A wide, moving echo below this reflectivity is too faint to be a drone's body
# on the beam axis; it is what blade power alone would look like.
FAINT_ECHO_DBZ = 5.0
FAINT_WIDE_M_S = 4.0
# Blade tip speed of a small quadcopter: 13 cm blades at about 100 revolutions
# a second (Rahman and Robertson 2018). The fleet's own figures are not known.
ROTOR_TIP_SPEED_M_S = 82.0
# Blade echo relative to the body, dB: the range reported between 2.4 and 94 GHz.
BLADE_TO_BODY_DB = (-10.0, -20.0, -30.0)
# Largest unambiguous velocity, m/s. KHDC: largest in its files
# (results/verification.json). TMSY: its files report none; this is its shortest
# published pulse interval, 600 microseconds, at the nominal wavelength.
NYQUIST_M_S = {"KHDC": 27.4, "TMSY": 22.2}

# --- slow and hovering drones (droneradar.slow) --------------------------------
# Chosen on 2026-12-03 before the slow-echo test was first run. An echo counts
# as raised when it is this far above its gate's median over the past hour
# (the same margin as POINT_NEIGHBOUR_DB), and as new when its gate held a
# velocity on at most a quarter of the past hour's sweeps.
RAISED_ECHO_DB = 6.0
NEW_ECHO_SHARE = 0.75
SLOW_INJECT_DBZ = (-10.0, 0.0, 5.0, 10.0)

# --- hover channel: reflectivity-only gates --------------------------------------
# Added 2026-12-04, after every result in REPORT.md was known. A hovering drone
# has no radial velocity, and both radars censor the velocity of a gate whose
# echo sits in the clutter notch, so a hover would reach the files as a gate
# that carries reflectivity and no velocity. Those gates were never scored: the
# detector, the model and the slow-echo test all need a velocity. The hover
# channel scores them. A gate is a hover candidate when its echo is in the
# detection band, point-like (POINT_NEIGHBOUR_DB, POINT_MAX_NEIGHBOURS), has no
# velocity, and is new: at least HOVER_RISE_DB above the gate's median over the
# past hour. Ground clutter is reflectivity-only too, but it is always there, so
# it does not rise. The backtest (droneradar.detect) has no baseline and relies
# on its controls instead. Nothing here is calibrated: the live monitor's hover
# alerts carry likelihood ratio 1, and the tracker's cluster rule is the only
# false-alarm control. Replayed on 2026-12-04 (REPORT.md): the channel finds
# nothing and alerts about 14 times an hour on KHDC, so the monitor runs it
# only when asked (`--hover`). HOVER_RISE_DB was not tuned afterwards.
HOVER_RISE_DB = RAISED_ECHO_DB

# --- surveillance cuts (droneradar.polar) ---------------------------------------
# Radars whose low tilts carry dual-polarisation surveillance sweeps.
DUAL_POL_RADARS = ("KHDC",)
# The wrong-place control: how many times every flight is given a path from
# elsewhere, how far away that path must be, and the resamples of its test.
# Added on 2026-12-03 after the first surveillance-sweep counts were seen.
ELSEWHERE_DRAWS = 30
ELSEWHERE_MIN_M = 2000.0
ELSEWHERE_RESAMPLES = 20_000

# --- Paths ---------------------------------------------------------------------
DEFAULT_DATA_DIR = Path("data")
DEFAULT_RESULTS_DIR = Path("results")
# Set by the CLI (--volume-dir) so that a second data directory can reuse the
# radar volumes already cached by the first.
VOLUME_DIR: Path | None = None

# --- FAA SWIM terminal-track trial (added 2026-12-03, exploratory) ----------------
# The FAA publishes what each approach-control radar system is tracking through
# its free SWIM Cloud Distribution Service: the TAIS service of the STDDS
# product. The trial records the New Orleans facility's records over the city
# and asks whether any that carry no transponder follow logged flights.

# STARS facility whose records are kept (New Orleans approach control).
SWIM_FACILITY = "MSY"
# South, west, north, east, in degrees. The flight layer's extent on 2026-12-03
# was 29.91 to 30.08 N, 90.15 to 89.86 W; the box adds a margin and stops short
# of the airport itself (90.26 W), whose surface traffic is not wanted.
SWIM_BBOX = (29.85, -90.25, 30.15, -89.80)
# ZLIB level for the connection, 0 (off) to 9. Off by default: the broker
# address the portal gives is its TLS port, and a broker that does not offer
# compression there refuses the connection.
SWIM_COMPRESSION_LEVEL = 0
# Raw messages of each kind kept for inspection, because the feed's handling of
# returns with no transponder is not documented anywhere that could be read.
SWIM_SAMPLE_COUNT = 20
# Messages waiting to be parsed before new ones are dropped.
SWIM_QUEUE_DEPTH = 20_000
# Stop after this much has been received. The whole STDDS product is about
# 3 MB/s nationwide, and the FAA asks heavy users (200 GB a day) to register.
SWIM_MAX_GB = 50.0
# Seconds between writes of the progress file and of buffered records.
SWIM_STATUS_S = 60.0
# Tries at the first connection, and seconds between them. A first try has timed out where the
# next one connected at once. A refused sign-in is never tried again.
SWIM_CONNECT_ATTEMPTS = 20
SWIM_CONNECT_WAIT_S = 15.0
SWIM_FLUSH_S = 10.0
# Path vertices closer together than this are skipped when measuring distance.
SWIM_PATH_STEP_M = 25.0
