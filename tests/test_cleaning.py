"""Cleaning layer: rejection waterfall, contracts and the audit artefact."""

from __future__ import annotations

import json

import duckdb
import pandas as pd
import pytest

from src.data_cleaning import (
    BASE_REJECTION_RULES,
    CLEAN_VIEW,
    DataCleaner,
    summarise_waterfall,
    write_audit,
    rejection_case_sql,
    rejection_rules,
)


class TestRuleDefinitions:
    def test_first_match_ordering_puts_timestamps_first(self) -> None:
        names = [name for name, pred in BASE_REJECTION_RULES if pred is not None]
        assert names[0] == "missing_timestamp"
        assert "negative_fare" in names

    def test_window_rule_injected_when_provided(self) -> None:
        rules = rejection_rules(("2025-01-01", "2025-11-01"))
        assert any(name == "timestamp_outside_window" for name, _ in rules)
        assert "DATE '2025-01-01'" in rejection_case_sql(rules)

    def test_no_window_rule_without_window(self) -> None:
        names = [name for name, _ in rejection_rules(None)]
        assert "timestamp_outside_window" not in names

    def test_case_sql_has_else_null(self) -> None:
        assert "ELSE NULL" in rejection_case_sql()


class TestWaterfall:
    def test_waterfall_sums_to_input(self, con: duckdb.DuckDBPyConnection, mixed_df) -> None:
        cleaner = DataCleaner(con)
        rows_in, stats = cleaner.profile_rules()
        assert rows_in == len(mixed_df)
        assert sum(s.rows for s in stats) == rows_in

    def test_each_rule_fires_at_least_once(self, con: duckdb.DuckDBPyConnection) -> None:
        """Every hand-built bad row must be caught by its intended rule."""
        cleaner = DataCleaner(con)
        _, stats = cleaner.profile_rules()
        fired = {s.reason for s in stats if s.reason != "RETAINED"}
        expected = {
            "missing_timestamp",
            "invalid_pickup_zone",
            "invalid_dropoff_zone",
            "negative_fare",
            "fare_above_ceiling",
            "nonpositive_duration",
            "duration_below_1_min",
            "duration_above_180_min",
            "negative_distance",
            "distance_above_150_miles",
            "speed_above_80_mph",
            "speed_below_0.5_mph",
            "zero_distance_long_trip",
        }
        assert expected <= fired, f"rules never fired: {sorted(expected - fired)}"

    def test_retention_is_between_zero_and_one(self, con: duckdb.DuckDBPyConnection) -> None:
        result = DataCleaner(con).run(validate=False)
        assert 0.0 < result.retention_rate <= 1.0

    def test_waterfall_shares_sum_to_one(self, con: duckdb.DuckDBPyConnection) -> None:
        result = DataCleaner(con).run(validate=False)
        assert abs(sum(s.share for s in result.waterfall) - 1.0) < 1e-4


class TestRetainedEdgeCases:
    def test_unknown_zone_kept_but_flagged(self, con: duckdb.DuckDBPyConnection) -> None:
        result = DataCleaner(con).run(validate=False)
        assert result.unknown_zone_trips >= 1
        kept = con.execute(
            f"SELECT count(*) FROM {CLEAN_VIEW} WHERE pu_location_id = 264"
        ).fetchone()[0]
        assert kept == 1, "zone 264 must be retained and flagged, not dropped"

    def test_zero_distance_short_trip_kept(self, con: duckdb.DuckDBPyConnection) -> None:
        """A 0-mile trip has undefined speed, so it must not be rejected for it."""
        result = DataCleaner(con).run(validate=False)
        assert result.zero_distance_trips >= 1

    def test_clean_view_has_no_rejection_column(self, con: duckdb.DuckDBPyConnection) -> None:
        DataCleaner(con).run(validate=False)
        cols = [r[0] for r in con.execute(f"DESCRIBE {CLEAN_VIEW}").fetchall()]
        assert "rejection_reason" not in cols

    def test_clean_view_adds_speed_and_flag(self, con: duckdb.DuckDBPyConnection) -> None:
        DataCleaner(con).run(validate=False)
        cols = [r[0] for r in con.execute(f"DESCRIBE {CLEAN_VIEW}").fetchall()]
        assert {"speed_mph", "is_unknown_zone"} <= set(cols)


class TestContract:
    def test_contract_passes_on_clean_rows(self, con: duckdb.DuckDBPyConnection) -> None:
        status, errors = DataCleaner(con).run(validate=False) and DataCleaner(con).validate_contract()
        assert status == "passed", errors

    def test_contract_rejects_negative_fare(self) -> None:
        from src.data_cleaning import build_trip_contract

        schema = build_trip_contract()
        bad = pd.DataFrame(
            {
                "service_type": ["yellow"],
                "platform": ["Yellow Medallion"],
                "pickup_datetime": pd.to_datetime(["2025-01-01 10:00"]),
                "dropoff_datetime": pd.to_datetime(["2025-01-01 10:20"]),
                "pu_location_id": [161],
                "do_location_id": [237],
                "trip_miles": [3.0],
                "trip_time_mins": [20.0],
                "base_passenger_fare": [-10.0],
                "driver_pay": [12.0],
                "tips": [2.0],
                "total_amount": [14.0],
            }
        )
        with pytest.raises(Exception):
            schema.validate(bad, lazy=True)


class TestAuditArtefact:
    def test_audit_json_is_serialisable_and_complete(
        self, con: duckdb.DuckDBPyConnection, tmp_path
    ) -> None:
        cleaner = DataCleaner(con)
        result = cleaner.run(validate=False)
        path = write_audit(
            result,
            {"total_rows": result.rows_in},
            out_path=tmp_path / "audit.json",
            rules=cleaner.rules,
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        for key in ("ingestion", "cleaning", "rules_applied", "quality_rules_config", "notes"):
            assert key in payload
        assert payload["cleaning"]["rows_in"] == result.rows_in
        assert len(payload["rules_applied"]) >= len(cleaner.rules)

    def test_summarise_waterfall_is_readable(self, con: duckdb.DuckDBPyConnection) -> None:
        frame = summarise_waterfall(DataCleaner(con).run(validate=False))
        assert {"reason", "rows", "share_pct"} <= set(frame.columns)
        assert frame["rows"].is_monotonic_decreasing
