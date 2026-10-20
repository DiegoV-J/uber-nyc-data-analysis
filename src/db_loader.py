"""
db_loader.py
============
Multi-engine persistence for the analytics platform.

Three targets, one API
----------------------
* **DuckDB** (zero-config, default) -- ``data/warehouse/nyc_tlc_dw.duckdb``.
  This is the warehouse every BI connector and test points at, and it is what
  makes the project runnable on any operating system without a licence.
* **PostgreSQL** (optional) -- via SQLAlchemy when ``NYC_TLC_PG_DSN`` is set.
  This is the production target that Apache Superset is configured against.
* **SQL Server / T-SQL** (optional, legacy compatibility) -- the hand-written
  star-schema DDL in ``scripts/`` continues to work; this module can push the
  same tables through ``sqlalchemy`` + ``pyodbc`` when a DSN is supplied.

The DuckDB warehouse is built as a proper **star schema**:

``dim_date``     calendar spine for the analysis window (time intelligence)
``dim_hour``     the 24 hours with their operational time slot
``dim_zone``     263 official TLC zones + borough + centroid + airport flag
``dim_platform`` Yellow / Uber / Lyft / Via / Juno
``dim_weather``  hourly Central Park observations
``fact_trips``   trip-level detail (curated column subset)
``fact_zone_hour``     zone x date x hour aggregate (the BI workhorse)
``fact_zone_dow_hour`` zone x day-of-week x hour aggregate
``fact_platform_daily`` platform x date aggregate
``fact_zone_score``    the ranked composite-score table
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import duckdb
import pandas as pd

from src.config import (
    DUCKDB_PATH,
    MARTS_DIR,
    PROCESSED_DIR,
    WAREHOUSE_DIR,
)
from src.feature_engineering import FEATURES_VIEW
from src.logging_utils import get_logger

log = get_logger(__name__)

#: Curated column subset written to ``fact_trips`` -- keeps the warehouse lean
#: while preserving every field a BI consumer actually needs.
FACT_TRIP_COLUMNS: tuple[str, ...] = (
    "service_type",
    "platform",
    "pickup_datetime",
    "dropoff_datetime",
    "pu_location_id",
    "do_location_id",
    "pickup_zone",
    "pickup_borough",
    "dropoff_borough",
    "trip_miles",
    "trip_time_mins",
    "speed_mph",
    "base_passenger_fare",
    "tips",
    "driver_pay",
    "total_amount",
    "take_rate",
    "approach_minutes",
    "revenue_per_min",
    "revenue_per_mile",
    "tip_ratio",
    "pickup_hour",
    "pickup_dow",
    "pickup_date",
    "time_slot",
    "is_weekend",
    "is_rush_hour",
    "is_airport_pickup",
    "is_manhattan_pickup",
    "precipitation",
    "is_precipitating",
    "is_adverse",
)

#: Tables copied from the feature view into the warehouse fact table.
WAREHOUSE_TABLES: tuple[str, ...] = (
    "dim_date",
    "dim_hour",
    "dim_zone",
    "dim_platform",
    "dim_weather",
    "fact_trips",
    "fact_zone_hour",
    "fact_zone_dow_hour",
    "fact_platform_daily",
    "fact_zone_score",
)


#: Deterministic stratified sample size for the interactive BI fact table.
#: The warehouse keeps *full-population aggregates* (``fact_zone_hour`` and
#: friends) and a sampled detail table, which is the standard BI extract
#: pattern: dashboards hit the aggregates, drill-throughs hit the sample.
BI_FACT_SAMPLE_ROWS: int = 5_000_000

#: Parquet snapshot of the full cleaned feature table.
FEATURES_PARQUET_PATH: Path = PROCESSED_DIR / "trips_features.parquet"
#: Deterministic stratified sample for fast local exploration.
SAMPLE_PARQUET_PATH: Path = PROCESSED_DIR / "trips_sample.parquet"
SAMPLE_ROWS: int = 2_000_000


@dataclass
class LoadReport:
    """Outcome of a persistence run."""

    warehouse_path: Path | None = None
    tables: dict[str, int] | None = None
    parquet_files: list[str] | None = None
    postgres_loaded: bool = False
    sqlserver_loaded: bool = False
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "warehouse_path": str(self.warehouse_path) if self.warehouse_path else None,
            "tables": self.tables or {},
            "parquet_files": self.parquet_files or [],
            "postgres_loaded": self.postgres_loaded,
            "sqlserver_loaded": self.sqlserver_loaded,
            "elapsed_seconds": self.elapsed_seconds,
        }


class DatabaseLoader:
    """Persists the analysed lake to local files and analytical databases."""

    def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
        self.con = con

    # -- local files -------------------------------------------------------
    def save_parquet(self, df: pd.DataFrame | str, path: Path) -> Path:
        """Write a DataFrame -- or the result of a SQL string -- to Parquet."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(df, str):
            self.con.execute(
                f"COPY ({df}) TO '{path.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            )
        else:
            df.to_parquet(path, index=False, compression="zstd")
        log.info("parquet saved", extra={"path": str(path), "mb": round(path.stat().st_size / 1048576, 2)})
        return path

    def save_csv(self, df: pd.DataFrame, path: Path, *, index: bool = False) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(path, index=index)
        log.info("csv saved", extra={"path": str(path), "rows": len(df)})
        return path

    # -- DuckDB warehouse --------------------------------------------------
    def build_warehouse(self, target: Path = DUCKDB_PATH) -> dict[str, int]:
        """Materialise the star schema into a standalone ``.duckdb`` file.

        Both catalogs are named explicitly instead of relying on ``USE``: the
        source is the in-memory catalog (``memory``) and the target is the
        attached ``dw`` database, so a ``USE`` would silently re-point every
        unqualified reference and break the build.
        """
        import time

        t0 = time.perf_counter()
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
            log.info("existing warehouse replaced", extra={"path": str(target)})

        src = str(self.con.execute("SELECT current_database()").fetchone()[0])
        self.con.execute(f"ATTACH '{target.as_posix()}' AS dw")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS dw.main")

        def t(table: str) -> str:
            """Qualified target name."""
            return f"dw.main.{table}"

        def s(table: str) -> str:
            """Qualified source name."""
            return f"{src}.main.{table}"

        # ---- dimensions --------------------------------------------------
        # ``main.dim_zone`` is built during feature engineering; the raw
        # ``zone_lookup_df`` register lives in the TEMP schema and therefore
        # cannot be referenced with a catalog qualifier from another database.
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('dim_zone')} AS
            SELECT CAST(location_id AS SMALLINT) AS location_id,
                   zone,
                   borough,
                   service_zone,
                   CAST(is_airport AS BOOLEAN) AS is_airport,
                   CAST(borough = 'Manhattan' AS BOOLEAN) AS is_manhattan
            FROM {s('dim_zone')}
            """
        )
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('dim_hour')} AS
            SELECT CAST(h AS SMALLINT) AS hour_of_day,
                   CASE WHEN h BETWEEN 0 AND 4 THEN 'Late Night'
                        WHEN h BETWEEN 5 AND 8 THEN 'Early Morning'
                        WHEN h BETWEEN 9 AND 15 THEN 'Midday'
                        WHEN h BETWEEN 16 AND 19 THEN 'Rush Hour'
                        ELSE 'Evening' END AS time_slot,
                   CASE WHEN h BETWEEN 7 AND 9 OR h BETWEEN 16 AND 19 THEN TRUE
                        ELSE FALSE END AS is_peak
            FROM (SELECT range AS h FROM range(0, 24))
            """
        )
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('dim_date')} AS
            SELECT CAST(d AS DATE) AS date_key,
                   CAST(EXTRACT(year  FROM d) AS SMALLINT) AS year,
                   CAST(EXTRACT(month FROM d) AS SMALLINT) AS month,
                   CAST(EXTRACT(isodow FROM d) AS SMALLINT) AS iso_dow,
                   CAST(EXTRACT(dow  FROM d) AS SMALLINT) AS dow_sun0,
                   CAST(strftime(d, '%A') AS VARCHAR) AS day_name,
                   CAST(strftime(d, '%B') AS VARCHAR) AS month_name,
                   CAST(EXTRACT(week FROM d) AS SMALLINT) AS iso_week,
                   CAST(EXTRACT(quarter FROM d) AS SMALLINT) AS quarter,
                   CAST(EXTRACT(isodow FROM d) >= 6 AS BOOLEAN) AS is_weekend
            FROM (SELECT UNNEST(generate_series(
                     CAST((SELECT min(pickup_date) FROM {s('trips_features')}) AS DATE),
                     CAST((SELECT max(pickup_date) FROM {s('trips_features')}) AS DATE),
                     INTERVAL 1 DAY)) AS d)
            """
        )
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('dim_platform')} AS
            SELECT DISTINCT
                   CAST(platform AS VARCHAR) AS platform,
                   CAST(service_type AS VARCHAR) AS service_type
            FROM {s('trips_features')}
            """
        )
        if _table_exists(self.con, s("weather_hourly")):
            self.con.execute(
                f"CREATE OR REPLACE TABLE {t('dim_weather')} AS "
                f"SELECT * FROM {s('weather_hourly')}"
            )

        # ---- facts -------------------------------------------------------
        cols = ", ".join(FACT_TRIP_COLUMNS)
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('fact_trips')} AS
            SELECT {cols} FROM {s('trips_features')}
            USING SAMPLE {BI_FACT_SAMPLE_ROWS} ROWS (reservoir, 42)
            """
        )
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('fact_zone_hour')} AS
            SELECT
                CAST(pu_location_id AS SMALLINT) AS pu_location_id,
                CAST(pickup_date AS DATE)        AS pickup_date,
                CAST(pickup_hour AS SMALLINT)    AS pickup_hour,
                CAST(pickup_dow AS SMALLINT)     AS pickup_dow,
                CAST(count(*) AS BIGINT)                        AS trips,
                CAST(sum(driver_pay) AS DOUBLE)                 AS driver_pay,
                CAST(sum(tips) AS DOUBLE)                       AS tips,
                CAST(sum(base_passenger_fare) AS DOUBLE)        AS base_fare,
                CAST(sum(trip_time_mins) AS DOUBLE)             AS trip_minutes,
                CAST(sum(trip_miles) AS DOUBLE)                 AS trip_miles,
                CAST(avg(speed_mph) AS DOUBLE)                  AS avg_speed_mph,
                -- Ratio of sums, not a mean of ratios: a mean of per-trip take-rates is
                -- dominated by the handful of trips with near-zero gross booking.
                CAST(1 - sum(driver_pay - COALESCE(tolls, 0))
                         / NULLIF(sum(base_passenger_fare
                         + COALESCE(congestion_surcharge, 0)
                         + COALESCE(airport_fee, 0)), 0) AS DOUBLE) AS avg_take_rate,
                CAST(avg(revenue_per_min) AS DOUBLE)            AS avg_revenue_per_min,
                CAST(avg(precipitation) AS DOUBLE)              AS avg_precipitation,
                CAST(max(is_precipitating) AS TINYINT)          AS any_precipitation
            FROM {s('trips_features')}
            WHERE pu_location_id BETWEEN 1 AND 263
            GROUP BY 1, 2, 3, 4
            """
        )
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('fact_zone_dow_hour')} AS
            SELECT
                CAST(pu_location_id AS SMALLINT) AS pu_location_id,
                CAST(pickup_dow AS SMALLINT)     AS pickup_dow,
                CAST(pickup_hour AS SMALLINT)    AS pickup_hour,
                CAST(count(*) AS BIGINT)              AS trips,
                CAST(sum(driver_pay) AS DOUBLE)       AS driver_pay,
                CAST(avg(speed_mph) AS DOUBLE)        AS avg_speed_mph,
                CAST(avg(revenue_per_min) AS DOUBLE)  AS avg_revenue_per_min,
                CAST(avg(trip_time_mins) AS DOUBLE)   AS avg_trip_mins
            FROM {s('trips_features')}
            WHERE pu_location_id BETWEEN 1 AND 263
            GROUP BY 1, 2, 3
            """
        )
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('fact_platform_daily')} AS
            SELECT
                CAST(platform AS VARCHAR)      AS platform,
                CAST(service_type AS VARCHAR)  AS service_type,
                CAST(pickup_date AS DATE)      AS pickup_date,
                CAST(count(*) AS BIGINT)               AS trips,
                CAST(sum(driver_pay) AS DOUBLE)        AS driver_pay,
                CAST(sum(tips) AS DOUBLE)              AS tips,
                CAST(sum(base_passenger_fare) AS DOUBLE) AS base_fare,
                CAST(avg(take_rate) AS DOUBLE)         AS avg_take_rate,
                CAST(avg(revenue_per_min) AS DOUBLE)   AS avg_revenue_per_min,
                CAST(avg(approach_minutes) AS DOUBLE)  AS avg_approach_minutes
            FROM {s('trips_features')}
            GROUP BY 1, 2, 3
            """
        )
        zone_scores_csv = (MARTS_DIR / "zone_scores.csv").as_posix()
        self.con.execute(
            f"""
            CREATE OR REPLACE TABLE {t('fact_zone_score')} AS
            SELECT * FROM read_csv_auto('{zone_scores_csv}')
            """
        )

        counts = {
            name: int(self.con.execute(f"SELECT count(*) FROM {t(name)}").fetchone()[0])
            for name in WAREHOUSE_TABLES
            if _table_exists(self.con, t(name))
        }
        self.con.execute("DETACH dw")
        log.info(
            "warehouse built",
            extra={
                "path": str(target),
                "gb": round(target.stat().st_size / 1073741824, 2),
                "seconds": round(time.perf_counter() - t0, 1),
                "tables": len(counts),
            },
        )
        return counts

    # -- external engines --------------------------------------------------
    def load_to_postgres(
        self,
        tables: Sequence[str] = ("dim_zone", "fact_zone_hour", "fact_platform_daily", "fact_zone_score"),
        dsn: str | None = None,
    ) -> bool:
        """Push curated tables to PostgreSQL for a live Superset deployment."""
        dsn = dsn or os.getenv("NYC_TLC_PG_DSN", "")
        if not dsn:
            log.info("postgres skipped (no NYC_TLC_PG_DSN)")
            return False
        try:
            from sqlalchemy import create_engine
        except ImportError:
            log.warning("sqlalchemy unavailable; postgres load skipped")
            return False

        engine = create_engine(dsn)
        for table in tables:
            df = self.con.execute(f"SELECT * FROM main.{table}").fetch_df()
            df.to_sql(table, engine, if_exists="replace", index=False, chunksize=50_000)
            log.info("postgres table loaded", extra={"table": table, "rows": len(df)})
        return True

    def load_to_sqlserver(self, dsn: str | None = None) -> bool:
        """Optional SQL Server push (legacy compatibility with ``scripts/``)."""
        dsn = dsn or os.getenv("NYC_TLC_MSSQL_DSN", "")
        if not dsn:
            log.info("sql server skipped (no NYC_TLC_MSSQL_DSN)")
            return False
        try:
            from sqlalchemy import create_engine
        except ImportError:
            log.warning("sqlalchemy unavailable; SQL Server load skipped")
            return False
        engine = create_engine(dsn)
        for table in ("Dim_Zone", "Fact_Zone_Hour", "Fact_Platform_Daily"):
            df = self.con.execute(f"SELECT * FROM main.{table.lower()}").fetch_df()
            df.to_sql(table, engine, if_exists="replace", index=False, chunksize=50_000)
            log.info("sqlserver table loaded", extra={"table": table, "rows": len(df)})
        return True

    # -- orchestration -----------------------------------------------------
    def persist_all(
        self,
        *,
        build_warehouse: bool = True,
        export_parquet: bool = True,
        postgres: bool = False,
        sqlserver: bool = False,
    ) -> LoadReport:
        import time

        t0 = time.perf_counter()
        parquet_files: list[str] = []
        tables: dict[str, int] = {}
        warehouse_path: Path | None = None

        if export_parquet:
            path = self.save_parquet(
                f"SELECT * FROM {FEATURES_VIEW}", FEATURES_PARQUET_PATH
            )
            parquet_files.append(str(path))
            # A deterministic stratified extract keeps local exploration instant
            # without shipping the 6 GB full table to every laptop.
            path = self.save_parquet(
                f"SELECT * FROM {FEATURES_VIEW} "
                f"USING SAMPLE {SAMPLE_ROWS} ROWS (reservoir, 42)",
                SAMPLE_PARQUET_PATH,
            )
            parquet_files.append(str(path))

        if build_warehouse:
            tables = self.build_warehouse()
            warehouse_path = DUCKDB_PATH

        pg = self.load_to_postgres() if postgres else False
        ms = self.load_to_sqlserver() if sqlserver else False

        return LoadReport(
            warehouse_path=warehouse_path,
            tables=tables,
            parquet_files=parquet_files,
            postgres_loaded=pg,
            sqlserver_loaded=ms,
            elapsed_seconds=round(time.perf_counter() - t0, 1),
        )


def _table_exists(con: duckdb.DuckDBPyConnection, qualified: str) -> bool:
    """Schema-qualified existence check that works across DuckDB namespaces."""
    try:
        con.execute(f"SELECT 1 FROM {qualified} LIMIT 0")
        return True
    except Exception:  # noqa: BLE001
        return False


def warehouse_summary(path: Path = DUCKDB_PATH) -> dict[str, object]:
    """Row counts of every table in the persisted warehouse (used by tests)."""
    if not Path(path).exists():
        return {"exists": False}
    con = duckdb.connect(str(path), read_only=True)
    try:
        tables = [
            r[0]
            for r in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
            ).fetchall()
        ]
        counts = {t: int(con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]) for t in tables}
    finally:
        con.close()
    return {
        "exists": True,
        "path": str(path),
        "tables": counts,
        "size_mb": round(Path(path).stat().st_size / 1048576, 1),
    }
