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
# exception within 400 feet of a structure that is not modelled here.
MAX_ALTITUDE_M = 400 * FEET_TO_M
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

# --- Paths ---------------------------------------------------------------------
DEFAULT_DATA_DIR = Path("data")
DEFAULT_RESULTS_DIR = Path("results")
# Set by the CLI (--volume-dir) so that a second data directory can reuse the
# radar volumes already cached by the first.
VOLUME_DIR: Path | None = None
