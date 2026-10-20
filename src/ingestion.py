"""
ingestion.py
============
DuckDB-native ingestion of the real NYC TLC Parquet lake.

The TLC publishes *two different physical schemas* for street-hail (Yellow) and
high-volume for-hire (Uber/Lyft/Via/Juno) trips. This module projects both onto
a single **canonical trip schema** (see :data:`src.config.CANONICAL_COLUMNS`)
using push-down SQL, so the union of millions of real trips is never materialised
in Python memory.

Performance model
-----------------
* Files are read with ``read_parquet(..., filename=true)`` -- projection and
  predicate push-down happen inside DuckDB's vectorised engine.
* The canonical projection is registered as a DuckDB **VIEW**, so downstream
  stages chain additional SQL instead of copying data around.
* ``memory_limit`` and ``threads`` are pinned from configuration so the engine
  degrades to out-of-core spilling rather than swapping the host.

Driver-pay definitions (critical for a correct take-rate)
---------------------------------------------------------
Yellow medallion::

    driver_pay = fare_amount + extra + tip_amount

``mta_tax``, ``improvement_surcharge``, ``congestion_surcharge``,
``cbd_congestion_fee`` and ``Airport_fee`` are remitted to the MTA, the TLC
fund and the Port Authority; ``tolls_amount`` is a pass-through to the bridge
operator. None of them is driver compensation.

HVFHV: ``driver_pay`` is published directly by the TLC and already includes
tips and toll reimbursement.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

import duckdb
import pandas as pd

from src.config import (
    CANONICAL_COLUMNS,
    DUCKDB_MEMORY_LIMIT,
    DUCKDB_THREADS,
    HVFHV_LICENSE_MAP,
    INTERIM_DIR,
    RAW_DIR,
    SERVICE_HVFHV,
    SERVICE_YELLOW,
)
from src.logging_utils import get_logger

log = get_logger(__name__)

CANONICAL_VIEW = "raw_trips"

#: ``yellow_tripdata_2025-01.parquet`` -> ``(2025, 1)``
_PERIOD_RE = re.compile(r"(?P<year>\d{4})-(?P<month>\d{2})")


# ---------------------------------------------------------------------------
# Raw file discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RawFile:
    """One month of one TLC service as found on disk."""

    path: Path
    service: str
    year: int
    month: int

    @property
    def period(self) -> str:
        return f"{self.year}-{self.month:02d}"

    @property
    def size_mb(self) -> float:
        return round(self.path.stat().st_size / 1048576, 2)


def discover_raw_files(raw_dir: Path = RAW_DIR) -> list[RawFile]:
    """Scan ``data/raw`` for TLC trip Parquet files, newest month last."""
    raw_dir = Path(raw_dir)
    patterns = {
        SERVICE_YELLOW: "yellow_tripdata_*.parquet",
        SERVICE_HVFHV: "fhvhv_tripdata_*.parquet",
    }
    found: list[RawFile] = []
    for service, pattern in patterns.items():
        for path in sorted(raw_dir.glob(pattern)):
            match = _PERIOD_RE.search(path.stem)
            if not match:
                continue
            found.append(
                RawFile(
                    path=path.resolve(),
                    service=service,
                    year=int(match.group("year")),
                    month=int(match.group("month")),
                )
            )
    found.sort(key=lambda f: (f.year, f.month, f.service))
    if not found:
        raise FileNotFoundError(
            f"No TLC Parquet files in {raw_dir}. Run "
            "`python -m src.real_data_downloader --scope sample` first."
        )
    log.info(
        "raw files discovered",
        extra={
            "files": len(found),
            "yellow": sum(f.service == SERVICE_YELLOW for f in found),
            "hvfhv": sum(f.service == SERVICE_HVFHV for f in found),
            "total_mb": round(sum(f.size_mb for f in found), 1),
        },
    )
    return found


# ---------------------------------------------------------------------------
# Canonical projection SQL
# ---------------------------------------------------------------------------

_YELLOW_PROJECTION: dict[str, str] = {
    "service_type": "'yellow'",
    "hvfhv_license_num": "NULL",
    "platform": "'Yellow Medallion'",
    "request_datetime": "NULL",  # yellow street-hail has no request timestamp
    "on_scene_datetime": "NULL",
    "pickup_datetime": "CAST(tpep_pickup_datetime AS TIMESTAMP)",
    "dropoff_datetime": "CAST(tpep_dropoff_datetime AS TIMESTAMP)",
    "pu_location_id": "CAST(PULocationID AS SMALLINT)",
    "do_location_id": "CAST(DOLocationID AS SMALLINT)",
    "trip_miles": "CAST(trip_distance AS DOUBLE)",
    "trip_time_mins": (
        "CAST(date_diff('second', tpep_pickup_datetime, tpep_dropoff_datetime) / 60.0 AS DOUBLE)"
    ),
    "base_passenger_fare": "CAST(fare_amount AS DOUBLE)",
    "tolls": "CAST(tolls_amount AS DOUBLE)",
    "bcf": "0.0",
    "sales_tax": "0.0",
    "congestion_surcharge": "CAST(congestion_surcharge AS DOUBLE)",
    "airport_fee": "CAST(Airport_fee AS DOUBLE)",
    "tips": "CAST(tip_amount AS DOUBLE)",
    "driver_pay": "CAST(fare_amount + extra + tip_amount AS DOUBLE)",
    "cbd_congestion_fee": "CAST(cbd_congestion_fee AS DOUBLE)",
    "total_amount": "CAST(total_amount AS DOUBLE)",
    "shared_request_flag": "NULL",
    "shared_match_flag": "NULL",
    "wav_request_flag": "NULL",
    "wav_match_flag": "NULL",
    "access_a_ride_flag": "NULL",
    "passenger_count": "CAST(passenger_count AS TINYINT)",
    "payment_type": "CAST(payment_type AS TINYINT)",
}

_HVFHV_PROJECTION: dict[str, str] = {
    "service_type": "'hvfhv'",
    "hvfhv_license_num": "CAST(hvfhs_license_num AS VARCHAR)",
    "platform": (
        "CASE hvfhs_license_num "
        + " ".join(
            f"WHEN '{code}' THEN '{name}'" for code, name in HVFHV_LICENSE_MAP.items()
        )
        + " ELSE hvfhs_license_num END"
    ),
    "request_datetime": "CAST(request_datetime AS TIMESTAMP)",
    "on_scene_datetime": "CAST(on_scene_datetime AS TIMESTAMP)",
    "pickup_datetime": "CAST(pickup_datetime AS TIMESTAMP)",
    "dropoff_datetime": "CAST(dropoff_datetime AS TIMESTAMP)",
    "pu_location_id": "CAST(PULocationID AS SMALLINT)",
    "do_location_id": "CAST(DOLocationID AS SMALLINT)",
    "trip_miles": "CAST(trip_miles AS DOUBLE)",
    "trip_time_mins": "CAST(trip_time / 60.0 AS DOUBLE)",
    "base_passenger_fare": "CAST(base_passenger_fare AS DOUBLE)",
    "tolls": "CAST(tolls AS DOUBLE)",
    "bcf": "CAST(bcf AS DOUBLE)",
    "sales_tax": "CAST(sales_tax AS DOUBLE)",
    "congestion_surcharge": "CAST(congestion_surcharge AS DOUBLE)",
    "airport_fee": "CAST(airport_fee AS DOUBLE)",
    "tips": "CAST(tips AS DOUBLE)",
    "driver_pay": "CAST(driver_pay AS DOUBLE)",
    "cbd_congestion_fee": "CAST(cbd_congestion_fee AS DOUBLE)",
    "total_amount": (
        "CAST(base_passenger_fare + COALESCE(tolls,0) + COALESCE(bcf,0) "
        "+ COALESCE(sales_tax,0) + COALESCE(congestion_surcharge,0) "
        "+ COALESCE(airport_fee,0) + COALESCE(tips,0) + COALESCE(cbd_congestion_fee,0) "
        "AS DOUBLE)"
    ),
    "shared_request_flag": "CAST(shared_request_flag AS VARCHAR)",
    "shared_match_flag": "CAST(shared_match_flag AS VARCHAR)",
    "wav_request_flag": "CAST(wav_request_flag AS VARCHAR)",
    "wav_match_flag": "CAST(wav_match_flag AS VARCHAR)",
    "access_a_ride_flag": "CAST(access_a_ride_flag AS VARCHAR)",
    "passenger_count": "NULL",
    "payment_type": "NULL",
}

_PROJECTIONS = {SERVICE_YELLOW: _YELLOW_PROJECTION, SERVICE_HVFHV: _HVFHV_PROJECTION}


def _sql_literal_list(paths: Iterable[Path]) -> str:
    return "[" + ", ".join(f"'{Path(p).as_posix()}'" for p in paths) + "]"


def build_canonical_sql(files: Sequence[RawFile]) -> str:
    """Compose the ``UNION ALL`` that projects both schemas onto the contract."""
    by_service: dict[str, list[RawFile]] = {}
    for f in files:
        by_service.setdefault(f.service, []).append(f)

    selects: list[str] = []
    for service, group in by_service.items():
        if service not in _PROJECTIONS:
            log.warning("unsupported service, skipped", extra={"service": service})
            continue
        projection = _PROJECTIONS[service]
        required = set(CANONICAL_COLUMNS) - {"source_file"}
        missing = required - set(projection)
        if missing:
            raise ValueError(f"{service} projection missing canonical columns: {sorted(missing)}")
        cols = ",\n        ".join(
            f"{projection[c]} AS {c}" for c in CANONICAL_COLUMNS if c != "source_file"
        )
        selects.append(
            f"""SELECT
        {cols},
        regexp_extract(filename, '[^/\\\\]+$') AS source_file
    FROM read_parquet({_sql_literal_list(f.path for f in group)},
                       union_by_name = true, filename = true)"""
        )

    if not selects:
        raise ValueError("No ingestible services found in the raw lake")
    return "\n    UNION ALL BY NAME\n    ".join(selects)


# ---------------------------------------------------------------------------
# Connection factory
# ---------------------------------------------------------------------------


def connect(
    database: Path | str = ":memory:",
    *,
    memory_limit: str = DUCKDB_MEMORY_LIMIT,
    threads: int = DUCKDB_THREADS,
    read_only: bool = False,
) -> duckdb.DuckDBPyConnection:
    """Open a DuckDB connection tuned for analytics on this host."""
    con = duckdb.connect(str(database), read_only=read_only)
    con.execute(f"SET memory_limit = '{memory_limit}'")
    con.execute(f"SET threads = {max(int(threads), 1)}")
    con.execute("SET preserve_insertion_order = false")
    spill = INTERIM_DIR / "duckdb_spill"
    spill.mkdir(parents=True, exist_ok=True)
    con.execute(f"SET temp_directory = '{spill.as_posix()}'")
    log.debug(
        "duckdb connected",
        extra={"db": str(database), "memory": memory_limit, "threads": threads},
    )
    return con


# ---------------------------------------------------------------------------
# Ingestor
# ---------------------------------------------------------------------------


@dataclass
class IngestionProfile:
    """Per-file row counts and the column schema actually observed."""

    total_rows: int
    services: dict[str, int]
    periods: dict[str, int]
    columns: tuple[str, ...]
    elapsed_seconds: float


class NycTlcIngestor:
    """Registers the canonical trip view over the raw Parquet lake."""

    def __init__(
        self,
        files: Sequence[RawFile] | None = None,
        *,
        raw_dir: Path = RAW_DIR,
        connection: duckdb.DuckDBPyConnection | None = None,
    ) -> None:
        self.files = list(files) if files else discover_raw_files(raw_dir)
        self._owns_connection = connection is None
        self.con = connection or connect()

    # -- lifecycle --------------------------------------------------------
    def close(self) -> None:
        if self._owns_connection:
            self.con.close()

    def __enter__(self) -> "NycTlcIngestor":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- view registration -------------------------------------------------
    def register_canonical_view(self, view_name: str = CANONICAL_VIEW) -> str:
        sql = build_canonical_sql(self.files)
        self.con.execute(f"CREATE OR REPLACE VIEW {view_name} AS\n    {sql}")
        log.info("canonical view registered", extra={"view": view_name, "files": len(self.files)})
        return view_name

    # -- profiling ---------------------------------------------------------
    def profile(self, view_name: str = CANONICAL_VIEW) -> IngestionProfile:
        """Row counts per service and per month, straight from the engine."""
        import time

        t0 = time.perf_counter()
        total = int(self.con.execute(f"SELECT count(*) FROM {view_name}").fetchone()[0])

        by_service = {
            str(k): int(v)
            for k, v in self.con.execute(
                f"SELECT service_type, count(*) FROM {view_name} GROUP BY 1 ORDER BY 1"
            ).fetchall()
        }
        by_period = {
            str(k): int(v)
            for k, v in self.con.execute(
                f"""
                SELECT strftime(pickup_datetime, '%Y-%m') AS period, count(*)
                FROM {view_name}
                GROUP BY 1 ORDER BY 1
                """
            ).fetchall()
        }
        columns = tuple(
            row[0] for row in self.con.execute(f"DESCRIBE {view_name}").fetchall()
        )
        elapsed = time.perf_counter() - t0
        profile = IngestionProfile(
            total_rows=total,
            services=by_service,
            periods=by_period,
            columns=columns,
            elapsed_seconds=round(elapsed, 2),
        )
        log.info(
            "ingestion profiled",
            extra={
                "rows": f"{total:,}",
                "months": len(by_period),
                "seconds": profile.elapsed_seconds,
            },
        )
        return profile

    # -- convenience reads -------------------------------------------------
    def head(self, n: int = 5, view_name: str = CANONICAL_VIEW) -> pd.DataFrame:
        return self.con.execute(f"SELECT * FROM {view_name} LIMIT {int(n)}").fetch_df()

    def to_pandas(self, sql: str) -> pd.DataFrame:
        return self.con.execute(sql).fetch_df()

    def register_dataframe(self, df: pd.DataFrame, name: str) -> str:
        """Expose an in-memory frame to DuckDB under ``name``."""
        self.con.register(name, df)
        return name


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def ingestion_summary(profile: IngestionProfile) -> dict[str, object]:
    """JSON-serialisable ingestion block for the data-quality audit."""
    return {
        "total_rows": profile.total_rows,
        "rows_by_service": profile.services,
        "rows_by_period": profile.periods,
        "column_count": len(profile.columns),
        "columns": list(profile.columns),
        "profile_seconds": profile.elapsed_seconds,
    }


def canonical_columns() -> tuple[str, ...]:
    """The canonical contract, exposed for tests and BI generators."""
    return CANONICAL_COLUMNS


if __name__ == "__main__":  # pragma: no cover - manual utility
    with NycTlcIngestor() as ingestor:
        ingestor.register_canonical_view()
        prof = ingestor.profile()
        print(prof)
        print(ingestor.head(5).to_string())
