"""
config.py
=========
Single source of truth for paths, constants and business rules of the
NYC TLC Real-Data Analytics Platform.

Every monetary threshold, physical bound and regulatory constant used by the
pipeline lives here so that it can be audited, overridden through environment
variables and cited in the executive report.

Design notes
------------
* No I/O is performed at import time except creating the directory skeleton,
  which is idempotent and cheap.
* All thresholds are expressed in the unit of the *canonical* schema
  (miles, minutes, USD) so that downstream modules never have to guess.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. Filesystem layout
# ---------------------------------------------------------------------------

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent

DATA_DIR: Path = PROJECT_ROOT / "data"
RAW_DIR: Path = DATA_DIR / "raw"
PROCESSED_DIR: Path = DATA_DIR / "processed"
LOOKUP_DIR: Path = DATA_DIR / "lookup_tables"
WAREHOUSE_DIR: Path = DATA_DIR / "warehouse"
INTERIM_DIR: Path = DATA_DIR / "interim"
LOG_DIR: Path = PROJECT_ROOT / "logs"
REPORTS_DIR: Path = PROJECT_ROOT / "reports"
REPORT_ASSETS_DIR: Path = REPORTS_DIR / "assets"
LATEX_DIR: Path = REPORTS_DIR / "latex_templates"
BI_DIR: Path = PROJECT_ROOT / "bi_analytics"
EXCEL_DIR: Path = PROJECT_ROOT / "excel-models"

for _d in (
    RAW_DIR,
    PROCESSED_DIR,
    LOOKUP_DIR,
    WAREHOUSE_DIR,
    INTERIM_DIR,
    LOG_DIR,
    REPORT_ASSETS_DIR,
    LATEX_DIR,
):
    _d.mkdir(parents=True, exist_ok=True)

#: Aggregated marts consumed by Excel, BI tools and the LaTeX engine.
MARTS_DIR: Path = PROCESSED_DIR / "marts"
MARTS_DIR.mkdir(parents=True, exist_ok=True)

DUCKDB_PATH: Path = WAREHOUSE_DIR / "nyc_tlc_dw.duckdb"
MANIFEST_PATH: Path = RAW_DIR / "download_manifest.json"
QUALITY_AUDIT_PATH: Path = PROCESSED_DIR / "data_quality_audit.json"
KPI_SNAPSHOT_PATH: Path = PROCESSED_DIR / "kpi_snapshot.json"

# ---------------------------------------------------------------------------
# 2. Official NYC TLC endpoints (verified live: HTTP 200)
# ---------------------------------------------------------------------------

TLC_CLOUDFRONT: str = "https://d37ci6vzurychx.cloudfront.net"
TLC_TRIP_DATA: str = f"{TLC_CLOUDFRONT}/trip-data"
TLC_MISC: str = f"{TLC_CLOUDFRONT}/misc"

TAXI_ZONE_LOOKUP_URL: str = f"{TLC_MISC}/taxi_zone_lookup.csv"
TAXI_ZONES_SHP_URL: str = f"{TLC_MISC}/taxi_zones.zip"
#: Derived artefact produced by ``src.geospatial`` from the official shapefile.
TAXI_ZONES_GEOJSON: Path = LOOKUP_DIR / "taxi_zones.geojson"
TAXI_ZONE_LOOKUP_CSV: Path = LOOKUP_DIR / "taxi_zone_lookup.csv"

OPEN_METEO_ARCHIVE_URL: str = "https://archive-api.open-meteo.com/v1/archive"

#: Central Park, Manhattan -- the canonical micro-climate reference for NYC.
CENTRAL_PARK_LAT: float = 40.7829
CENTRAL_PARK_LON: float = -73.9654

# ---------------------------------------------------------------------------
# 3. Download scope
# ---------------------------------------------------------------------------

#: Default multi-seasonal representative sample of the latest *complete* year.
#: One month per meteorological season -> captures summer surge, winter storms,
#: spring baseline and autumn ramp with 4 real months instead of 12.
DEFAULT_YEAR: int = int(os.getenv("NYC_TLC_YEAR", "2025"))
DEFAULT_MONTHS: tuple[int, ...] = (1, 4, 7, 10)

#: ``full`` downloads all 12 months of DEFAULT_YEAR, ``sample`` the 4 above.
DEFAULT_SCOPE: str = os.getenv("NYC_TLC_SCOPE", "sample")

SERVICE_YELLOW: str = "yellow"
SERVICE_HVFHV: str = "hvfhv"

#: HVFHV licence numbers published by the TLC in the ``hvfhs_license_num`` field.
HVFHV_LICENSE_MAP: dict[str, str] = {
    "HV0002": "Juno",
    "HV0003": "Uber",
    "HV0004": "Via",
    "HV0005": "Lyft",
}

# ---------------------------------------------------------------------------
# 4. Canonical schema
# ---------------------------------------------------------------------------

#: Columns of the unified trip fact table, in physical order.
CANONICAL_COLUMNS: tuple[str, ...] = (
    "service_type",          # 'yellow' | 'hvfhv'
    "hvfhv_license_num",     # null for yellow
    "platform",              # Uber / Lyft / Via / Juno / 'Yellow Medallion'
    "request_datetime",
    "on_scene_datetime",
    "pickup_datetime",
    "dropoff_datetime",
    "pu_location_id",
    "do_location_id",
    "trip_miles",
    "trip_time_mins",
    "base_passenger_fare",
    "tolls",
    "bcf",
    "sales_tax",
    "congestion_surcharge",
    "airport_fee",
    "tips",
    "driver_pay",
    "cbd_congestion_fee",
    "total_amount",
    "shared_request_flag",
    "shared_match_flag",
    "wav_request_flag",
    "wav_match_flag",
    "access_a_ride_flag",
    "passenger_count",
    "payment_type",
    "source_file",
)

# ---------------------------------------------------------------------------
# 5. Data-quality contracts and statistical bounds
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QualityRules:
    """Hard physical / commercial bounds used to reject impossible records.

    Each attribute is documented with the reason it exists so that the
    generated ``data_quality_audit.json`` is self-explanatory.
    """

    #: 0.5 mph is slower than a walking pace and indicates a stuck meter.
    min_speed_mph: float = float(os.getenv("QC_MIN_SPEED_MPH", "0.5"))
    #: 80 mph exceeds any plausible average speed inside the five boroughs.
    max_speed_mph: float = float(os.getenv("QC_MAX_SPEED_MPH", "80"))
    #: Sub-minute trips are cancelled / mis-dispatched rides.
    min_duration_mins: float = float(os.getenv("QC_MIN_DURATION_MINS", "1"))
    #: Above three hours the record is almost always a forgotten meter.
    max_duration_mins: float = float(os.getenv("QC_MAX_DURATION_MINS", "180"))
    #: Longest plausible single NYC trip in miles (JFK -> far Bronx ~ 35 mi).
    max_trip_miles: float = float(os.getenv("QC_MAX_TRIP_MILES", "150"))
    #: A fare can never be negative; zero-fare rides are kept but flagged.
    min_fare: float = 0.0
    #: Sanity ceiling: no NYC street-hail trip bills above USD 2,000.
    max_fare: float = 2_000.0
    #: TLC zone ids run 1..263; 264 = Unknown, 265 = Outside NYC.
    min_zone_id: int = 1
    max_zone_id: int = 265
    #: Administrative sentinel zones that must never enter a zone ranking.
    unknown_zone_ids: tuple[int, ...] = (264, 265)

    #: Geographic bounding box of the five boroughs (inclusive, WGS84).
    #: Slightly padded relative to the official NYC outline to tolerate GPS
    #: jitter without admitting Philadelphia or Boston.
    bbox_lat_min: float = 40.4774
    bbox_lat_max: float = 40.9176
    bbox_lon_min: float = -74.2591
    bbox_lon_max: float = -73.7002


QUALITY_RULES = QualityRules()

# ---------------------------------------------------------------------------
# 6. Regulatory and financial constants
# ---------------------------------------------------------------------------

#: NYC TLC Minimum Driver Pay Rule for HVFHV (high-volume for-hire vehicles).
#: Effective since 2024-01-01 and still in force for the 2025 analysis window.
#: Rates are escalated annually with the CPI; override via environment
#: variables when the TLC publishes a new rule.
TLC_MIN_PAY_PER_MINUTE: float = float(os.getenv("TLC_MIN_PAY_PER_MIN", "0.70"))
TLC_MIN_PAY_PER_MILE: float = float(os.getenv("TLC_MIN_PAY_PER_MILE", "1.13"))
#: Assumed utilisation rate applied by the TLC formula (passenger-on-board
#: share of a driver's working time) used to gross up per-trip pay.
TLC_UTILISATION_RATE: float = float(os.getenv("TLC_UTILISATION", "0.62"))


@dataclass(frozen=True)
class VehicleEconomics:
    """Per-mile and per-hour operating assumptions for the driver economics model.

    All figures are 2025 NYC metro market values, documented in the README and
    the financial-model spec sheet.
    """

    fuel_or_energy_per_mile: float   # gasoline or electricity
    maintenance_per_mile: float
    insurance_per_mile: float        # commercial TLC-required coverage
    depreciation_per_mile: float
    fixed_weekly: float              # lease / financing + licensing + phone
    label_es: str = ""
    label_en: str = ""

    @property
    def variable_cost_per_mile(self) -> float:
        return (
            self.fuel_or_energy_per_mile
            + self.maintenance_per_mile
            + self.insurance_per_mile
            + self.depreciation_per_mile
        )


#: ICE = Toyota Camry class, 24 mpg @ USD 4.15/gal (NYC 2025 average).
VEHICLE_ICE = VehicleEconomics(
    fuel_or_energy_per_mile=round(4.15 / 24.0, 4),   # ~0.1729 USD/mi
    maintenance_per_mile=0.085,
    insurance_per_mile=0.115,
    depreciation_per_mile=0.140,
    fixed_weekly=145.0,
    label_en="ICE sedan (owner-operator)",
    label_es="Sedán combustión (propietario)",
)

#: EV = Tesla Model 3 / Kia Niro class, 0.30 kWh/mi @ USD 0.34/kWh DC fast.
VEHICLE_EV = VehicleEconomics(
    fuel_or_energy_per_mile=round(0.30 * 0.34, 4),  # ~0.1020 USD/mi
    maintenance_per_mile=0.041,
    insurance_per_mile=0.132,
    depreciation_per_mile=0.178,
    fixed_weekly=110.0,
    label_en="EV (owner-operator)",
    label_es="Vehículo eléctrico (propietario)",
)

#: TLC-plated lease: driver rents the car, so depreciation is priced into rent.
VEHICLE_LEASE = VehicleEconomics(
    fuel_or_energy_per_mile=round(4.15 / 24.0, 4),
    maintenance_per_mile=0.000,   # included in the weekly lease
    insurance_per_mile=0.000,     # included in the weekly lease
    depreciation_per_mile=0.000,  # included in the weekly lease
    fixed_weekly=395.0,
    label_en="TLC lease (rented vehicle)",
    label_es="Arrendamiento TLC (vehículo rentado)",
)

VEHICLE_TYPES: dict[str, VehicleEconomics] = {
    "ICE": VEHICLE_ICE,
    "EV": VEHICLE_EV,
    "LEASE": VEHICLE_LEASE,
}

# ---------------------------------------------------------------------------
# 7. Analytical parameters
# ---------------------------------------------------------------------------

#: Deadhead horizon used by the Markov transition matrix and risk tables.
DEADHEAD_HORIZON_MINUTES: int = 10

#: Weights of the composite zone score (must sum to 1.0).
COMPOSITE_SCORE_WEIGHTS: dict[str, float] = {
    "earnings_rate": 0.55,
    "tip_ratio": 0.20,
    "demand_density": 0.25,
}

#: Service zones defined by the TLC in ``taxi_zone_lookup.csv``.
AIRPORT_LOCATION_IDS: tuple[int, ...] = (1, 132, 138)   # EWR, JFK, LaGuardia

MANHATTAN_BOROUGH: str = "Manhattan"

#: Reproducibility: every stochastic step is seeded with this value.
RANDOM_SEED: int = int(os.getenv("NYC_TLC_SEED", "42"))

#: DuckDB memory ceiling; keeps the out-of-core engine from swapping.
DUCKDB_MEMORY_LIMIT: str = os.getenv("DUCKDB_MEMORY_LIMIT", "4GB")
DUCKDB_THREADS: int = int(os.getenv("DUCKDB_THREADS", "0")) or (os.cpu_count() or 4)

#: Version string written into every generated artefact (reports, manifests, PDFs).
PIPELINE_VERSION: str = "2.0.0"
