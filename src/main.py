"""
main.py
=======
End-to-end orchestrator for the NYC TLC real-data analytics platform.

Pipeline
--------
::

    1. acquire   real TLC Parquet + official zones + Open-Meteo weather
    2. ingest    canonical DuckDB view over both TLC schemas
    3. clean     rejection waterfall + Pandera contract + audit JSON
    4. features  temporal / financial / spatial / weather, deadhead, Markov
    5. kpis      aggregated marts for Excel, BI and LaTeX
    6. persist   Parquet snapshots + DuckDB star-schema warehouse
    7. report    executive summary to stdout

Usage
-----
::

    python -m src.main                       # full run on downloaded data
    python -m src.main --skip-download       # reuse what is on disk
    python -m src.main --fast --sample 200000  # CI smoke run
    python -m src.main --no-warehouse        # skip the .duckdb build
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from src.config import (
    DEFAULT_MONTHS,
    DEFAULT_SCOPE,
    DEFAULT_YEAR,
    DUCKDB_PATH,
    KPI_SNAPSHOT_PATH,
    QUALITY_AUDIT_PATH,
    RAW_DIR,
    REPORTS_DIR,
)
from src.data_cleaning import CLEAN_VIEW, DataCleaner, summarise_waterfall, write_audit
from src.feature_engineering import (
    FEATURES_VIEW,
    run_feature_engineering,
)
from src.geospatial import ensure_geo_assets
from src.ingestion import NycTlcIngestor, connect, discover_raw_files, ingestion_summary
from src.kpis import run_kpis
from src.logging_utils import get_logger, log_path, new_run_id, stage
from src.real_data_downloader import download_real_data, resolve_months
from src.weather_enrichment import WEATHER_HOURLY_PATH, build_weather_hourly, compute_weather_impact

log = get_logger(__name__)


@dataclass
class PipelineConfig:
    """Everything that changes between runs."""

    scope: str = DEFAULT_SCOPE
    year: int = DEFAULT_YEAR
    months: tuple[int, ...] = DEFAULT_MONTHS
    skip_download: bool = False
    force_download: bool = False
    materialize: bool = True
    build_warehouse: bool = True
    validate_contract: bool = True
    fast: bool = False
    sample_rows: int | None = None

    def resolved_months(self) -> tuple[int, ...]:
        return tuple(self.months) if self.months else resolve_months(self.scope, self.year)


@dataclass
class PipelineResult:
    """Handles and numbers produced by a full run."""

    run_id: str
    config: PipelineConfig
    rows_ingested: int = 0
    rows_clean: int = 0
    retention_rate: float = 0.0
    features: Any = None
    snapshot: dict[str, Any] = field(default_factory=dict)
    marts: dict[str, pd.DataFrame] = field(default_factory=dict)
    warehouse_tables: dict[str, int] = field(default_factory=dict)
    elapsed_seconds: float = 0.0
    audit_path: Path | None = None
    kpi_path: Path | None = None


# ---------------------------------------------------------------------------
# Stage helpers
# ---------------------------------------------------------------------------


def _register_weather(con: Any, cfg: PipelineConfig) -> dict[str, float]:
    """Fetch (or reuse) weather and expose it to DuckDB as a table."""
    from datetime import timedelta

    months = cfg.resolved_months()
    start = date(cfg.year, min(months), 1)
    last = max(months)
    end = (
        date(cfg.year, 12, 31)
        if last == 12
        else date(cfg.year, last + 1, 1) - timedelta(days=1)
    )

    if not WEATHER_HOURLY_PATH.exists() or cfg.force_download:
        build_weather_hourly(start, end)
    else:
        log.info("weather mart reused", extra={"path": str(WEATHER_HOURLY_PATH)})

    con.execute(
        f"""
        CREATE OR REPLACE TABLE weather_hourly AS
        SELECT * FROM read_parquet('{WEATHER_HOURLY_PATH.as_posix()}')
        """
    )
    hours = int(con.execute("SELECT count(*) FROM weather_hourly").fetchone()[0])
    log.info("weather registered", extra={"hours": hours})
    return {"hours": float(hours)}


def _analysis_window(files: Sequence[Any]) -> tuple[str, str]:
    """Derive the accepted pickup window from the downloaded publication months.

    A two-day pad on each side keeps genuine near-midnight boundary trips from
    being discarded, while still rejecting the stray multi-year outliers that
    real TLC files occasionally contain.
    """
    from datetime import date, timedelta

    periods = sorted({(f.year, f.month) for f in files})
    first_year, first_month = periods[0]
    last_year, last_month = periods[-1]
    start = date(first_year, first_month, 1) - timedelta(days=2)
    end = (
        date(last_year, 12, 31) + timedelta(days=2)
        if last_month == 12
        else date(last_year, last_month + 1, 1) + timedelta(days=2)
    )
    log.info("analysis window guard", extra={"start": start.isoformat(), "end": end.isoformat()})
    return start.isoformat(), end.isoformat()


def _executive_summary(result: PipelineResult) -> None:
    """Print the decision-grade summary to stdout."""
    s = result.snapshot
    zones = result.features.zone_scores if result.features else pd.DataFrame()
    top = zones[zones["eligible_for_ranking"]].head(7) if not zones.empty else pd.DataFrame()

    pad = "=" * 78
    lines = [
        "",
        pad,
        "  NYC TLC MOBILITY INTELLIGENCE  --  REAL-DATA EXECUTIVE SUMMARY",
        pad,
        f"  Analysis window        : {s.get('analysis_window_start', '?')} -> {s.get('analysis_window_end', '?')}",
        f"  Trips analysed         : {s.get('total_trips', 0):>15,}",
        f"  Records retained       : {result.retention_rate * 100:>14.2f} %  ({result.rows_clean:,} of {result.rows_ingested:,})",
        f"  Passenger spend        : USD {s.get('total_passenger_spend_usd', 0):>12,.0f}",
        f"  Driver pay             : USD {s.get('total_driver_pay_usd', 0):>12,.0f}",
        f"  Tips                   : USD {s.get('total_tips_usd', 0):>12,.0f}",
        f"  Avg fare / trip        : USD {s.get('avg_fare_usd', 0):>12,.2f}",
        f"  Avg duration           : {s.get('avg_duration_mins', 0):>14.2f} min",
        f"  Avg speed              : {s.get('avg_speed_mph', 0):>14.2f} mph",
        f"  HVFHV take-rate        : {s.get('hvfhv_take_rate', 0) * 100:>14.2f} %",
        f"  Driver pay / work hour : USD {s.get('earnings_per_working_hour_usd', 0):>12,.2f}",
        f"  Approach-time share    : {s.get('deadhead_share_of_working_time', 0) * 100:>14.2f} %   (deadhead lower bound)",
        f"  TLC min-pay coverage   : {s.get('tlc_min_pay_compliance_rate', 0) * 100:>14.2f} %   (per-trip floor indicator)",
        "",
    ]
    if not top.empty:
        lines.append("  TOP ZONES BY COMPOSITE SCORE (real data)")
        lines.append(
            f"  {'#':>2}  {'Zone':<34}{'Borough':<14}{'Trips':>10}{'$/work.h':>10}"
        )
        for _, r in top.iterrows():
            lines.append(
                f"  {int(r['rank_eligible']):>2}  {str(r['zone'])[:33]:<34}"
                f"{str(r['borough'])[:13]:<14}{int(r['total_trips']):>10,}"
                f"{r['earnings_per_working_hour']:>10.2f}"
            )
        lines.append("")
    lines.append(pad)
    print("\n".join(lines))


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------


def run_pipeline(config: PipelineConfig | None = None) -> PipelineResult:
    """Execute the full pipeline and return every handle and metric."""
    cfg = config or PipelineConfig()
    t0 = time.perf_counter()
    result = PipelineResult(run_id=new_run_id(), config=cfg)

    log.info(
        "pipeline start",
        extra={
            "run_id": result.run_id,
            "scope": cfg.scope,
            "year": cfg.year,
            "months": list(cfg.resolved_months()),
        },
    )

    # ---- 1. acquire ------------------------------------------------------
    with stage(log, "STAGE 1/7  DATA ACQUISITION (real NYC TLC + Open-Meteo)"):
        if cfg.skip_download:
            log.info("download skipped by flag")
        else:
            download_real_data(
                scope=cfg.scope,
                year=cfg.year,
                months=cfg.months or None,
                force=cfg.force_download,
            )
        files = discover_raw_files(RAW_DIR)
        total_mb = round(sum(f.size_mb for f in files), 1)
        log.info("raw lake ready", extra={"files": len(files), "mb": total_mb})

    # ---- 2. ingest -------------------------------------------------------
    con = connect()
    try:
        with stage(log, "STAGE 2/7  INGESTION (DuckDB canonical projection)"):
            ingestor = NycTlcIngestor(files=files, connection=con)
            ingestor.register_canonical_view()
            profile = ingestor.profile()
            result.rows_ingested = profile.total_rows
            if cfg.sample_rows:
                log.info("fast mode: recycling a sample", extra={"rows": cfg.sample_rows})

        # ---- 3. weather --------------------------------------------------
        with stage(log, "STAGE 3/7  WEATHER ENRICHMENT (Open-Meteo ERA5)"):
            weather_kpis = _register_weather(con, cfg)

        # ---- 4. clean ----------------------------------------------------
        with stage(log, "STAGE 4/7  CLEANING + DATA CONTRACT + AUDIT"):
            window = _analysis_window(files)
            cleaner = DataCleaner(con, analysis_window=window)
            clean_result = cleaner.run(validate=cfg.validate_contract)
            result.rows_clean = clean_result.rows_out
            result.retention_rate = clean_result.retention_rate
            result.audit_path = write_audit(
                clean_result,
                ingestion_summary(profile),
                rules=cleaner.rules,
                extra={"weather": weather_kpis, "window_guard": list(window)},
            )

        # ---- 5. features -------------------------------------------------
        with stage(log, "STAGE 5/7  FEATURE ENGINEERING + SPATIAL MODELS"):
            assets = ensure_geo_assets()
            features = run_feature_engineering(
                con,
                assets.zone_lookup,
                centroids=assets.centroids,
                materialize=cfg.materialize,
            )
            result.features = features

        # ---- 6. kpis -----------------------------------------------------
        with stage(log, "STAGE 6/7  KPI MART GENERATION"):
            snapshot, marts = run_kpis(con)
            result.snapshot = snapshot
            result.marts = marts
            try:
                weather_impact = compute_weather_impact(marts["city_hourly_demand"])
                result.marts["weather_impact"] = weather_impact
            except Exception as exc:  # noqa: BLE001 - weather mart is best-effort
                log.warning("weather impact skipped", extra={"err": str(exc)[:200]})

        # ---- 7. persist --------------------------------------------------
        with stage(log, "STAGE 7/7  PERSISTENCE (Parquet + DuckDB warehouse)"):
            if cfg.build_warehouse:
                from src.db_loader import DatabaseLoader

                loader = DatabaseLoader(con)
                report = loader.persist_all(
                    build_warehouse=True, export_parquet=cfg.materialize
                )
                result.warehouse_tables = report.tables or {}

    finally:
        con.close()

    result.elapsed_seconds = round(time.perf_counter() - t0, 1)
    result.kpi_path = KPI_SNAPSHOT_PATH
    _executive_summary(result)

    log.info(
        "pipeline complete",
        extra={
            "seconds": result.elapsed_seconds,
            "rows_clean": f"{result.rows_clean:,}",
            "retention_pct": round(100 * result.retention_rate, 2),
            "log": str(log_path(log)),
        },
    )
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="NYC TLC real-data analytics pipeline (DuckDB + Polars).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--scope", choices=["sample", "sample-fast", "full"], default=DEFAULT_SCOPE)
    p.add_argument("--year", type=int, default=DEFAULT_YEAR)
    p.add_argument("--months", nargs="+", type=int, default=None)
    p.add_argument("--skip-download", action="store_true", help="Reuse the local raw lake")
    p.add_argument("--force-download", action="store_true", help="Re-download verified files")
    p.add_argument("--no-materialize", action="store_true", help="Skip Parquet snapshots")
    p.add_argument("--no-warehouse", action="store_true", help="Skip the .duckdb build")
    p.add_argument("--no-contract", action="store_true", help="Skip the Pandera sample check")
    p.add_argument("--fast", action="store_true", help="Alias for a light CI run")
    p.add_argument("--sample", type=int, default=None, dest="sample_rows")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    cfg = PipelineConfig(
        scope=args.scope,
        year=args.year,
        months=tuple(args.months) if args.months else DEFAULT_MONTHS,
        skip_download=args.skip_download,
        force_download=args.force_download,
        materialize=not args.no_materialize,
        build_warehouse=not args.no_warehouse,
        validate_contract=not args.no_contract,
        fast=args.fast,
        sample_rows=args.sample_rows,
    )
    result = run_pipeline(cfg)
    return 0 if result.rows_clean > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
