"""Fixed inputs and pre-registered analysis thresholds.

Every threshold in this module was written down before any radar data was
looked at. The experiment allows a null result, so none of these values may be
changed in response to what the analysis shows.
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
RADARS: dict[str, RadarSite] = {"KHDC": KHDC, "TMSY": TMSY}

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

# --- Paths ---------------------------------------------------------------------
DEFAULT_DATA_DIR = Path("data")
DEFAULT_RESULTS_DIR = Path("results")
