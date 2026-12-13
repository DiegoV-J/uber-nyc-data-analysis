"""Ingestion layer: canonical projection, file discovery, schema contract."""

from __future__ import annotations

import duckdb
import pytest

from src.config import CANONICAL_COLUMNS, RAW_DIR
from src.ingestion import (
    CANONICAL_VIEW,
    NycTlcIngestor,
    build_canonical_sql,
    canonical_columns,
    discover_raw_files,
)


class TestCanonicalContract:
    def test_contract_contains_expected_financial_fields(self) -> None:
        cols = set(canonical_columns())
        for required in (
            "base_passenger_fare",
            "tips",
            "driver_pay",
            "trip_time_mins",
            "trip_miles",
            "pu_location_id",
            "do_location_id",
        ):
            assert required in cols, f"{required} missing from the canonical contract"

    def test_every_projection_covers_the_contract(self) -> None:
        from src.ingestion import _HVFHV_PROJECTION, _YELLOW_PROJECTION

        required = set(CANONICAL_COLUMNS) - {"source_file"}
        assert required - set(_YELLOW_PROJECTION) == set()
        assert required - set(_HVFHV_PROJECTION) == set()

    def test_yellow_has_no_request_timestamp(self) -> None:
        """Yellow street-hail has no request time, so deadhead must be NULL, not 0."""
        from src.ingestion import _YELLOW_PROJECTION

        assert _YELLOW_PROJECTION["request_datetime"] == "NULL"

    def test_yellow_driver_pay_excludes_tolls_and_mta_tax(self) -> None:
        """Driver pay must not double-count pass-through charges."""
        from src.ingestion import _YELLOW_PROJECTION

        expr = _YELLOW_PROJECTION["driver_pay"]
        assert "fare_amount" in expr
        assert "tip_amount" in expr
        assert "tolls_amount" not in expr
        assert "mta_tax" not in expr


class TestSqlGeneration:
    def test_union_all_by_name_used_for_mixed_schemas(self) -> None:
        pytest.importorskip("pyarrow")
        files = [
            f
            for f in discover_raw_files(RAW_DIR)
            if f.period in {"2025-01"}
        ] if any(RAW_DIR.glob("*.parquet")) else []
        if not files:
            pytest.skip("raw lake not downloaded")
        sql = build_canonical_sql(files)
        assert "UNION ALL BY NAME" in sql
        assert "filename = true" in sql
        for col in CANONICAL_COLUMNS:
            assert f"AS {col}" in sql, f"{col} not projected"

    def test_missing_service_raises(self) -> None:
        from src.ingestion import RawFile

        bogus = RawFile(path=RAW_DIR / "nope.parquet", service="ferry", year=2025, month=1)
        with pytest.raises(ValueError):
            build_canonical_sql([bogus])


class TestIngestor:
    def test_profile_counts_match_input(self, con: duckdb.DuckDBPyConnection, mixed_df) -> None:
        # ``con`` already exposes the canonical columns as the ``raw_trips``
        # table, so the ingestor is pointed at that table name directly instead
        # of registering an identically-named view (which DuckDB rejects).
        ingestor = NycTlcIngestor(files=[], connection=con)
        profile = ingestor.profile(CANONICAL_VIEW)
        assert profile.total_rows == len(mixed_df)
        assert set(profile.services) <= {"yellow", "hvfhv"}
        assert profile.columns == tuple(mixed_df.columns)

    def test_head_returns_rows(self, con: duckdb.DuckDBPyConnection) -> None:
        ingestor = NycTlcIngestor(files=[], connection=con)
        assert len(ingestor.head(3, CANONICAL_VIEW)) == 3


class TestRealLake:
    """These only run when the real Parquet lake is present."""

    @staticmethod
    @pytest.fixture(scope="class")
    def files():
        if not list(RAW_DIR.glob("yellow_tripdata_*.parquet")):
            pytest.skip("real raw lake not downloaded")
        return discover_raw_files(RAW_DIR)

    def test_both_services_present(self, files) -> None:
        services = {f.service for f in files}
        assert {"yellow", "hvfhv"} <= services

    def test_periods_are_multi_seasonal(self, files) -> None:
        months = {f.month for f in files}
        assert len(months) >= 2, f"expected multi-seasonal coverage, got {months}"

    @pytest.mark.parametrize("min_mb", [1.0])
    def test_files_are_not_truncated(self, files, min_mb) -> None:
        for f in files:
            assert f.size_mb > min_mb, f"{f.path.name} looks truncated ({f.size_mb} MB)"
