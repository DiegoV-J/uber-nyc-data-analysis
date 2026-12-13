"""
data_cleaning.py
================
Statistical cleaning, data contracts and the data-quality audit.

Two complementary mechanisms are used, deliberately:

1. **SQL rejection rules (at scale).** Every physical/commercial impossibility
   is expressed as a ``CASE`` predicate evaluated *once* over the whole lake
   inside DuckDB. Rejections are attributed to the *first* rule a record
   violates, which yields an exact, order-dependent waterfall in a single
   table scan instead of N full scans.
2. **A Pandera contract (on a sample).** The surviving schema is validated
   against a typed, range-checked ``DataFrameSchema`` on a reproducible sample,
   which keeps contract drift visible without paying a pandas-cost over 55 M
   rows.

Rejection policy
----------------
The TLC data is *real*, which means it contains real refunds, real GPS drift
and real meter faults. The rules below are calibrated against the observed
2025 distributions (see ``data/processed/data_quality_audit.json``):

* ``negative fare`` -- 4.2% of Yellow records in January are refunds,
  chargebacks and voided trips. They are removed from revenue analysis.
* ``zero-distance trips`` -- 2.6% of Yellow records. A zero-mile trip has an
  *undefined* speed, so applying a ``speed < 0.5 mph`` rule to it would delete
  legitimate short rides. Speed bounds are therefore applied only where
  ``trip_miles > 0``, and a separate targeted rule removes the genuinely
  broken case (zero miles with more than 30 minutes elapsed).
* ``zones 264/265`` -- ``264 = Unknown`` and ``265 = Outside NYC`` are
  administrative sentinels, not neighbourhoods. They are **retained** and
  **flagged**, then excluded from every zone ranking.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from src.config import (
    CANONICAL_COLUMNS,
    DEFAULT_MONTHS,
    DEFAULT_YEAR,
    QUALITY_AUDIT_PATH,
    QUALITY_RULES,
    RANDOM_SEED,
)
from src.ingestion import CANONICAL_VIEW
from src.logging_utils import get_logger, new_run_id

log = get_logger(__name__)

CLEAN_VIEW = "clean_trips"

#: Ordered rejection rules. Order matters: the first match is the attributed
#: reason, so the waterfall sums exactly to ``rows_in - rows_out``.
BASE_REJECTION_RULES: tuple[tuple[str, str], ...] = (
    ("missing_timestamp", "pickup_datetime IS NULL OR dropoff_datetime IS NULL"),
    ("timestamp_outside_window", None),  # injected at runtime when a window is known
    (
        "invalid_pickup_zone",
        f"pu_location_id IS NULL OR pu_location_id < {QUALITY_RULES.min_zone_id} "
        f"OR pu_location_id > {QUALITY_RULES.max_zone_id}",
    ),
    (
        "invalid_dropoff_zone",
        f"do_location_id IS NULL OR do_location_id < {QUALITY_RULES.min_zone_id} "
        f"OR do_location_id > {QUALITY_RULES.max_zone_id}",
    ),
    (
        "negative_fare",
        "base_passenger_fare < 0 OR total_amount < 0 OR driver_pay < 0 "
        "OR COALESCE(tips, 0) < 0",
    ),
    ("fare_above_ceiling", f"base_passenger_fare > {QUALITY_RULES.max_fare}"),
    ("nonpositive_duration", "trip_time_mins IS NULL OR trip_time_mins <= 0"),
    (
        "duration_below_1_min",
        f"trip_time_mins < {QUALITY_RULES.min_duration_mins}",
    ),
    (
        "duration_above_180_min",
        f"trip_time_mins > {QUALITY_RULES.max_duration_mins}",
    ),
    ("negative_distance", "trip_miles < 0"),
    (
        "distance_above_150_miles",
        f"trip_miles > {QUALITY_RULES.max_trip_miles}",
    ),
    (
        "speed_above_80_mph",
        "trip_miles > 0 AND trip_time_mins > 0 AND "
        f"(trip_miles / (trip_time_mins / 60.0)) > {QUALITY_RULES.max_speed_mph}",
    ),
    (
        "speed_below_0.5_mph",
        "trip_miles > 0 AND "
        f"trip_time_mins >= {QUALITY_RULES.min_duration_mins} AND "
        f"(trip_miles / (trip_time_mins / 60.0)) < {QUALITY_RULES.min_speed_mph}",
    ),
    ("zero_distance_long_trip", "trip_miles = 0 AND trip_time_mins > 30"),
)

#: Backwards-compatible view of the rules without the runtime window.
REJECTION_RULES: tuple[tuple[str, str], ...] = tuple(
    (name, predicate) for name, predicate in BASE_REJECTION_RULES if predicate is not None
)


def rejection_rules(
    window: tuple[str, str] | None = None,
) -> tuple[tuple[str, str], ...]:
    """Return the rule list, injecting the analysis-window predicate if given.

    The window guard exists because real TLC files occasionally carry a single
    stray timestamp years outside the publication month (one 2009 record was
    found in the July 2025 file). A lone outlier would otherwise stretch the
    measured observation window from 121 days to 17 years and silently distort
    every per-hour normalisation downstream.
    """
    if window is None:
        return REJECTION_RULES
    start, end = window
    predicate = (
        f"pickup_datetime < DATE '{start}' OR pickup_datetime >= DATE '{end}'"
    )
    out: list[tuple[str, str]] = []
    for name, pred in BASE_REJECTION_RULES:
        out.append((name, predicate if pred is None else pred))
    return tuple(out)

#: Every retained row carries this flag so rankings can exclude sentinels.
_UNKNOWN_ZONE_EXPR = "pu_location_id IN (264, 265) OR do_location_id IN (264, 265)"


def rejection_case_sql(rules: tuple[tuple[str, str], ...] | None = None) -> str:
    """Render the first-match rejection ``CASE`` over the canonical columns."""
    active = rules if rules is not None else REJECTION_RULES
    branches = "\n        ".join(
        f"WHEN {predicate} THEN '{name}'" for name, predicate in active
    )
    return f"CASE\n        {branches}\n        ELSE NULL\n    END"


# ---------------------------------------------------------------------------
# Pandera contract
# ---------------------------------------------------------------------------


def _pandera_module():
    """Import pandera's pandas backend across versions."""
    try:
        import pandera.pandas as pa  # pandera >= 0.20
    except ImportError:  # pragma: no cover
        import pandera as pa
    return pa


def build_trip_contract():
    """Typed, range-checked Pandera schema for the canonical trip table."""
    pa = _pandera_module()
    rules = QUALITY_RULES
    return pa.DataFrameSchema(
        {
            "service_type": pa.Column(str, pa.Check.isin(["yellow", "hvfhv"])),
            "platform": pa.Column(str, nullable=True),
            "pickup_datetime": pa.Column("datetime64[ns]", nullable=False),
            "dropoff_datetime": pa.Column("datetime64[ns]", nullable=False),
            "pu_location_id": pa.Column(
                "int64", pa.Check.in_range(rules.min_zone_id, rules.max_zone_id)
            ),
            "do_location_id": pa.Column(
                "int64", pa.Check.in_range(rules.min_zone_id, rules.max_zone_id)
            ),
            "trip_miles": pa.Column(
                float, [pa.Check.ge(0), pa.Check.le(rules.max_trip_miles)]
            ),
            "trip_time_mins": pa.Column(
                float,
                [
                    pa.Check.ge(rules.min_duration_mins),
                    pa.Check.le(rules.max_duration_mins),
                ],
            ),
            "base_passenger_fare": pa.Column(
                float, [pa.Check.ge(0), pa.Check.le(rules.max_fare)]
            ),
            "driver_pay": pa.Column(float, pa.Check.ge(0)),
            "tips": pa.Column(float, pa.Check.ge(0), nullable=True),
            "total_amount": pa.Column(float, pa.Check.ge(0)),
        },
        strict=False,
        coerce=False,
        name="nyc_tlc_canonical_contract",
    )


# ---------------------------------------------------------------------------
# Result containers
# ---------------------------------------------------------------------------


@dataclass
class RuleStats:
    """One row of the rejection waterfall."""

    reason: str
    rows: int
    share: float
    description: str = ""


@dataclass
class CleanResult:
    """Everything a caller (or the audit JSON) needs to know about cleaning."""

    rows_in: int
    rows_out: int
    retention_rate: float
    waterfall: list[RuleStats] = field(default_factory=list)
    null_profile: dict[str, float] = field(default_factory=dict)
    date_range: tuple[str, str] = ("", "")
    contract_status: str = "unknown"
    contract_errors: list[str] = field(default_factory=list)
    zero_distance_trips: int = 0
    unknown_zone_trips: int = 0
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["waterfall"] = [asdict(w) for w in self.waterfall]
        return payload


_DESCRIPTIONS: dict[str, str] = {
    "missing_timestamp": "Pickup or dropoff timestamp is null.",
    "invalid_pickup_zone": "Pickup LocationID outside the 1..265 TLC domain.",
    "invalid_dropoff_zone": "Dropoff LocationID outside the 1..265 TLC domain.",
    "negative_fare": "Negative fare, total or driver pay (refund / chargeback / voided trip).",
    "fare_above_ceiling": "Base fare above USD 2,000 (data-entry or unit error).",
    "nonpositive_duration": "Trip duration zero, negative or null.",
    "duration_below_1_min": "Trip shorter than 1 minute (cancelled / mis-dispatched).",
    "duration_above_180_min": "Trip longer than 180 minutes (forgotten meter).",
    "negative_distance": "Negative trip distance.",
    "distance_above_150_miles": "Trip distance above 150 miles (outside plausible NYC range).",
    "speed_above_80_mph": "Average speed above 80 mph (GPS or timer fault).",
    "speed_below_0.5_mph": "Average speed below 0.5 mph on a positive-distance trip.",
    "zero_distance_long_trip": "Zero distance with more than 30 minutes elapsed (stuck meter).",
    "timestamp_outside_window": (
        "Pickup timestamp outside the published analysis window (stray record)."
    ),
    "RETAINED": "Passed every rule.",
}


# ---------------------------------------------------------------------------
# Cleaner
# ---------------------------------------------------------------------------


class DataCleaner:
    """Applies the rejection waterfall and publishes ``clean_trips``."""

    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        source_view: str = CANONICAL_VIEW,
        *,
        clean_view: str = CLEAN_VIEW,
        analysis_window: tuple[str, str] | None = None,
    ) -> None:
        self.con = con
        self.source_view = source_view
        self.clean_view = clean_view
        self.analysis_window = analysis_window
        self.rules = rejection_rules(analysis_window)

    # -- base projection ---------------------------------------------------
    def _base_sql(self) -> str:
        """Canonical columns plus the derived physical quantities rules need."""
        cols = ",\n            ".join(f"t.{c}" for c in CANONICAL_COLUMNS)
        return f"""
        SELECT
            {cols},
            CASE
                WHEN t.trip_miles > 0 AND t.trip_time_mins > 0
                THEN CAST(t.trip_miles / (t.trip_time_mins / 60.0) AS DOUBLE)
            END AS speed_mph,
            ({_UNKNOWN_ZONE_EXPR.replace("pu_location_id", "t.pu_location_id").replace("do_location_id", "t.do_location_id")}) AS is_unknown_zone
        FROM {self.source_view} t
        """

    # -- waterfall ---------------------------------------------------------
    def profile_rules(self) -> tuple[int, list[RuleStats]]:
        """Single-scan, first-match rejection waterfall."""
        case_sql = rejection_case_sql(self.rules)
        sql = f"""
        WITH base AS ({self._base_sql()}),
        flagged AS (SELECT *, {case_sql} AS rejection_reason FROM base)
        SELECT COALESCE(rejection_reason, 'RETAINED') AS reason, count(*) AS n
        FROM flagged GROUP BY 1 ORDER BY n DESC
        """
        rows = self.con.execute(sql).fetchall()
        total = sum(int(r[1]) for r in rows)
        stats = [
            RuleStats(
                reason=str(reason),
                rows=int(n),
                share=round(int(n) / total, 6) if total else 0.0,
                description=_DESCRIPTIONS.get(str(reason), ""),
            )
            for reason, n in rows
        ]
        stats.sort(key=lambda s: (s.reason != "RETAINED", -s.rows))
        retained = next((s.rows for s in stats if s.reason == "RETAINED"), 0)
        log.info(
            "rejection waterfall computed",
            extra={"rows": f"{total:,}", "retained": f"{retained:,}", "rules_hit": len(stats) - 1},
        )
        return total, stats

    # -- clean view --------------------------------------------------------
    def build_clean_view(self) -> str:
        """Materialise ``clean_trips`` as a lazy view over the survivors."""
        case_sql = rejection_case_sql(self.rules)
        self.con.execute(
            f"""
            CREATE OR REPLACE VIEW {self.clean_view} AS
            WITH base AS ({self._base_sql()}),
            flagged AS (SELECT *, {case_sql} AS rejection_reason FROM base)
            SELECT * EXCLUDE (rejection_reason)
            FROM flagged WHERE rejection_reason IS NULL
            """
        )
        log.info("clean view published", extra={"view": self.clean_view})
        return self.clean_view

    # -- diagnostics -------------------------------------------------------
    def null_profile(self) -> dict[str, float]:
        """Share of nulls per canonical column on the clean view."""
        cols = ",\n            ".join(
            f"ROUND(AVG(CASE WHEN {c} IS NULL THEN 1 ELSE 0 END), 6) AS {c}"
            for c in CANONICAL_COLUMNS
        )
        row = self.con.execute(
            f"SELECT {cols} FROM {self.clean_view}"
        ).fetchdf().iloc[0]
        return {str(k): float(v) for k, v in row.items()}

    def date_range(self) -> tuple[str, str]:
        row = self.con.execute(
            f"SELECT min(pickup_datetime), max(dropoff_datetime) FROM {self.clean_view}"
        ).fetchone()
        return (
            str(pd.Timestamp(row[0])),
            str(pd.Timestamp(row[1])),
        )

    def validate_contract(self, sample_rows: int = 50_000) -> tuple[str, list[str]]:
        """Validate the Pandera contract on a reproducible sample.

        The sample is normalised to the contract's canonical dtypes first
        (DuckDB returns ``SMALLINT`` for zone ids and microsecond timestamps,
        while pandas idioms and the contract use ``int64``/``ns``). Normalising
        the sample keeps the check about *values and ranges*, which is what the
        contract is for, instead of about storage width.
        """
        try:
            schema = build_trip_contract()
            sample = self.con.execute(
                f"SELECT * FROM {self.clean_view} USING SAMPLE {sample_rows} ROWS "
                f"(reservoir, {RANDOM_SEED})"
            ).fetch_df()
            if sample.empty:
                return "skipped_empty_sample", []

            for col in ("pu_location_id", "do_location_id"):
                if col in sample.columns:
                    sample[col] = sample[col].astype("int64")
            for col in ("pickup_datetime", "dropoff_datetime"):
                if col in sample.columns:
                    sample[col] = pd.to_datetime(sample[col]).astype("datetime64[ns]")
            for col in ("trip_miles", "trip_time_mins", "base_passenger_fare", "driver_pay",
                        "tips", "total_amount"):
                if col in sample.columns:
                    sample[col] = pd.to_numeric(sample[col], errors="coerce").astype("float64")

            validated = schema.validate(sample, lazy=True)
            log.info("pandera contract validated", extra={"sample_rows": len(validated)})
            return "passed", []
        except Exception as exc:  # noqa: BLE001 - contract failure is data, not a crash
            message = str(exc)
            log.warning("pandera contract failed", extra={"err": message[:400]})
            return "failed", message.splitlines()[:25]

    # -- orchestration -----------------------------------------------------
    def run(self, *, validate: bool = True) -> CleanResult:
        import time

        t0 = time.perf_counter()
        rows_in, stats = self.profile_rules()
        self.build_clean_view()
        rows_out = int(
            self.con.execute(f"SELECT count(*) FROM {self.clean_view}").fetchone()[0]
        )
        nulls = self.null_profile()
        date_range = self.date_range()

        zero_distance = int(
            self.con.execute(
                f"SELECT count(*) FROM {self.clean_view} WHERE trip_miles = 0"
            ).fetchone()[0]
        )
        unknown_zone = int(
            self.con.execute(
                f"SELECT count(*) FROM {self.clean_view} WHERE is_unknown_zone"
            ).fetchone()[0]
        )
        contract_status, contract_errors = (
            self.validate_contract() if validate else ("skipped", [])
        )

        result = CleanResult(
            rows_in=rows_in,
            rows_out=rows_out,
            retention_rate=round(rows_out / rows_in, 6) if rows_in else 0.0,
            waterfall=stats,
            null_profile=nulls,
            date_range=date_range,
            contract_status=contract_status,
            contract_errors=contract_errors,
            zero_distance_trips=zero_distance,
            unknown_zone_trips=unknown_zone,
            elapsed_seconds=round(time.perf_counter() - t0, 2),
        )
        log.info(
            "cleaning complete",
            extra={
                "rows_in": f"{rows_in:,}",
                "rows_out": f"{rows_out:,}",
                "retention_pct": round(100 * result.retention_rate, 2),
                "seconds": result.elapsed_seconds,
            },
        )
        return result


# ---------------------------------------------------------------------------
# Audit persistence
# ---------------------------------------------------------------------------


def write_audit(
    clean_result: CleanResult,
    ingestion_profile: dict[str, Any],
    *,
    out_path: Path = QUALITY_AUDIT_PATH,
    extra: dict[str, Any] | None = None,
    rules: tuple[tuple[str, str], ...] | None = None,
) -> Path:
    """Persist the machine-readable audit consumed by CI and the LaTeX stamp."""
    active_rules = rules if rules is not None else REJECTION_RULES
    payload: dict[str, Any] = {
        "pipeline_version": "2.0.0",
        "run_id": new_run_id(),
        "analysis_window": {
            "year": DEFAULT_YEAR,
            "months": list(DEFAULT_MONTHS),
            "source": "NYC TLC open data (CloudFront Parquet)",
            "applied_guard": list(clean_result.date_range),
        },
        "ingestion": ingestion_profile,
        "cleaning": clean_result.to_dict(),
        "rules_applied": [
            {"rule": name, "predicate": predicate, "description": _DESCRIPTIONS.get(name, "")}
            for name, predicate in active_rules
        ],
        "quality_rules_config": asdict(QUALITY_RULES),
        "notes": [
            "Rejections are attributed to the first rule violated, so the waterfall is exact.",
            "Speed bounds apply only where trip_miles > 0 because speed is undefined at zero distance.",
            "Zones 264 (Unknown) and 265 (Outside NYC) are retained but flagged and excluded from rankings.",
            "Records whose pickup falls outside the published analysis window are rejected as stray timestamps.",
        ],
    }
    if extra:
        payload.update(extra)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    log.info(
        "quality audit written",
        extra={"path": str(out_path), "retention_pct": round(100 * clean_result.retention_rate, 2)},
    )
    return out_path


def summarise_waterfall(result: CleanResult, top_n: int = 8) -> pd.DataFrame:
    """Human-readable waterfall table used by the README and the report."""
    frame = pd.DataFrame([asdict(s) for s in result.waterfall])
    if frame.empty:
        return frame
    frame = frame.sort_values("rows", ascending=False).head(top_n)
    frame["share_pct"] = (frame["share"] * 100).round(3)
    return frame[["reason", "rows", "share_pct", "description"]]


if __name__ == "__main__":  # pragma: no cover - manual utility
    from src.ingestion import NycTlcIngestor, connect, ingestion_summary

    con = connect()
    ingestor = NycTlcIngestor(connection=con)
    ingestor.register_canonical_view()
    profile = ingestor.profile()
    cleaner = DataCleaner(con)
    result = cleaner.run()
    write_audit(result, ingestion_summary(profile))
    print(summarise_waterfall(result).to_string(index=False))
    print(f"\nretention = {result.retention_rate:.2%}")
