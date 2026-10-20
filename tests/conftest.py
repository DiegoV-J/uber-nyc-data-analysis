"""
Shared pytest fixtures.

Design constraints
------------------
* **No network.** Every fixture is generated in memory or read from files that
  the pipeline already produced.
* **Fast.** The canonical unit fixture is ~800 rows, so the full suite runs in
  a few seconds instead of re-scanning the real 2.1 GB lake.
* **Representative.** The fixture uses the same canonical columns and dtypes
  that DuckDB emits, so the production SQL is exercised unchanged.
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import CANONICAL_COLUMNS, MARTS_DIR, QUALITY_AUDIT_PATH  # noqa: E402
from src.generate_synthetic_data import canonical_fixture  # noqa: E402


# ---------------------------------------------------------------------------
# Canonical tables
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def canonical_df() -> pd.DataFrame:
    """A small canonical trip table spanning both services."""
    df = canonical_fixture(rows=300)
    missing = set(CANONICAL_COLUMNS) - set(df.columns)
    assert not missing, f"fixture missing canonical columns: {sorted(missing)}"
    return df[list(CANONICAL_COLUMNS)].copy()


def _bad_rows(reference: pd.DataFrame) -> pd.DataFrame:
    """One hand-built row per rejection rule plus two valid controls."""
    template = reference.iloc[0].to_dict()

    def row(**overrides):
        base = dict(template)
        base.update(overrides)
        return base

    good_ts = pd.Timestamp("2025-03-04 09:15:00")
    rows = [
        # --- valid controls -------------------------------------------------
        row(pickup_datetime=good_ts, dropoff_datetime=good_ts + pd.Timedelta(minutes=12),
            trip_time_mins=12.0, trip_miles=3.1, base_passenger_fare=14.0,
            total_amount=18.0, driver_pay=16.0, tips=2.0),
        row(pickup_datetime=good_ts, dropoff_datetime=good_ts + pd.Timedelta(minutes=25),
            trip_time_mins=25.0, trip_miles=8.4, base_passenger_fare=28.0,
            total_amount=34.0, driver_pay=31.0, tips=3.0),
        # --- inadmissible ---------------------------------------------------
        row(pickup_datetime=pd.NaT, dropoff_datetime=good_ts),                    # missing_timestamp
        row(pu_location_id=0),                                                    # invalid_pickup_zone
        row(do_location_id=999),                                                  # invalid_dropoff_zone
        row(base_passenger_fare=-5.0),                                            # negative_fare
        row(base_passenger_fare=5_000.0),                                         # fare_above_ceiling
        row(trip_time_mins=0.0),                                                  # nonpositive_duration
        row(trip_time_mins=0.4),                                                  # duration_below_1_min
        row(trip_time_mins=240.0),                                                # duration_above_180_min
        row(trip_miles=-1.0),                                                     # negative_distance
        row(trip_miles=200.0),                                                    # distance_above_150_miles
        row(trip_miles=60.0, trip_time_mins=20.0),                                # speed_above_80_mph
        row(trip_miles=0.4, trip_time_mins=60.0),                                 # speed_below_0.5_mph
        row(trip_miles=0.0, trip_time_mins=45.0),                                 # zero_distance_long_trip
        # --- retained edge cases --------------------------------------------
        row(pu_location_id=264, trip_time_mins=15.0, trip_miles=2.0),             # unknown zone: kept, flagged
        row(trip_miles=0.0, trip_time_mins=4.0),                                  # zero distance short: kept
    ]
    return pd.DataFrame(rows)[reference.columns]


@pytest.fixture(scope="session")
def mixed_df(canonical_df: pd.DataFrame) -> pd.DataFrame:
    """Canonical rows + one row per rejection rule (for the waterfall test)."""
    bad = _bad_rows(canonical_df)
    return pd.concat([canonical_df, bad], ignore_index=True)


@pytest.fixture()
def con(mixed_df: pd.DataFrame) -> duckdb.DuckDBPyConnection:
    """In-memory DuckDB with a ``raw_trips`` table exposing the canonical schema."""
    connection = duckdb.connect()
    connection.execute("SET memory_limit='1GB'")
    connection.register("mixed_frame", mixed_df)
    connection.execute("CREATE TABLE raw_trips AS SELECT * FROM mixed_frame")
    yield connection
    connection.close()


@pytest.fixture(scope="session")
def zone_lookup() -> pd.DataFrame:
    """The real 265-row TLC zone lookup (downloaded once by the pipeline)."""
    from src.geospatial import load_zone_lookup

    return load_zone_lookup()


# ---------------------------------------------------------------------------
# Artefacts produced by a real pipeline run (skipped when absent)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def mart(name: str) -> pd.DataFrame:  # noqa: ARG001 - name supplied by the test
    """Factory fixture: ``mart("zone_scores")`` -> DataFrame or skip."""

    def _load(mart_name: str) -> pd.DataFrame:
        path = MARTS_DIR / f"{mart_name}.csv"
        if not path.exists():
            pytest.skip(f"{path.name} not built yet; run `python run_pipeline.py run-pipeline`")
        return pd.read_csv(path)

    return _load


@pytest.fixture(scope="session")
def kpi_snapshot() -> dict:
    import json

    from src.config import KPI_SNAPSHOT_PATH

    if not KPI_SNAPSHOT_PATH.exists():
        pytest.skip("kpi_snapshot.json not built yet; run the pipeline first")
    return json.loads(KPI_SNAPSHOT_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def quality_audit() -> dict:
    import json

    if not QUALITY_AUDIT_PATH.exists():
        pytest.skip("data_quality_audit.json not built yet; run the pipeline first")
    return json.loads(QUALITY_AUDIT_PATH.read_text(encoding="utf-8"))
