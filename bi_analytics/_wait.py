"""Readiness gate for the BI build.

Why this module exists
----------------------
The BI artefacts are *derived* from data that another process produces.  If
the build starts while the warehouse is half loaded, DuckDB answers with a
partial schema and every downstream tool silently inherits the wrong contract.
Rather than sprinkle sleeps through the builders, the whole entry point first
goes through :func:`wait_for_fresh_marts`, which only returns once the data
contract is provably final:

1. ``data/processed/marts/zone_scores.csv`` exists and already carries the
   ``is_nyc_zone`` column introduced by the v2 zone-scoring rule.
2. Every mart listed in ``marts_manifest.json`` exists on disk (the manifest is
   written last by the pipeline, so its presence is a commit marker).
3. All files have been quiet for a few seconds, so we never read a partially
   flushed CSV.
4. ``data/warehouse/nyc_tlc_dw.duckdb`` exists and exposes ``fact_zone_hour``.

The polling cadence deliberately mirrors the operational runbook: check, then
``time.sleep(60)`` and retry, up to 25 attempts (25 minutes) by default.  A
timeout raises :class:`MartReadinessError` with a diagnostic snapshot instead
of letting the build fail later with a confusing DuckDB error.
"""

from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

# ---------------------------------------------------------------------------
# Contract constants
# ---------------------------------------------------------------------------

#: Repository root derived from this file (``<repo>/bi_analytics/_wait.py``).
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
MARTS_DIR: Path = PROJECT_ROOT / "data" / "processed" / "marts"
MANIFEST_PATH: Path = MARTS_DIR / "marts_manifest.json"
KPI_SNAPSHOT_PATH: Path = PROJECT_ROOT / "data" / "processed" / "kpi_snapshot.json"
WAREHOUSE_PATH: Path = PROJECT_ROOT / "data" / "warehouse" / "nyc_tlc_dw.duckdb"
GEOJSON_PATH: Path = PROJECT_ROOT / "data" / "lookup_tables" / "taxi_zones.geojson"

#: Mart whose schema gates the whole build (v2 scoring contract).
GATE_MART: str = "zone_scores.csv"
GATE_COLUMN: str = "is_nyc_zone"

#: Marts the BI toolkit hard-depends on, with the columns it cannot live
#: without.  The manifest remains authoritative for the full column list; this
#: mapping only pins the handful of fields used by charts, DAX and M.
REQUIRED_MARTS: Mapping[str, tuple[str, ...]] = {
    "zone_scores.csv": (
        "pu_location_id",
        "zone",
        "borough",
        "total_trips",
        "driver_pay_total",
        "tips_total",
        "trip_minutes_total",
        "trip_miles_total",
        "avg_fare",
        "avg_driver_pay",
        "avg_revenue_per_min",
        "avg_speed_mph",
        "earnings_per_working_hour",
        "composite_score",
        "zone_rank",
        "is_nyc_zone",
        "eligible_for_ranking",
        "expected_deadhead_mins",
        "p90_approach_mins",
        "p_no_trip_within_10min",
        "pickups_per_hour",
    ),
    "platform_economics.csv": (
        "platform",
        "service_type",
        "trips",
        "driver_pay",
        "platform_gross",
        "take_rate",
        "implied_hourly_usd",
    ),
    "heatmap_dow_hour.csv": (
        "pickup_dow",
        "day_name",
        "pickup_hour",
        "trips",
        "avg_revenue_per_min",
        "implied_hourly_usd",
        "avg_speed_mph",
    ),
    "take_rate_sensitivity.csv": (
        "take_rate",
        "utilisation",
        "gross_booking_per_hour_usd",
        "net_hourly_usd",
        "net_weekly_40h_usd",
    ),
    "daily_demand.csv": (
        "date_key",
        "trips",
        "driver_pay",
        "avg_revenue_per_min",
        "avg_precipitation_mm",
        "any_precipitation",
        "is_weekend",
    ),
    "borough_summary.csv": ("borough", "trips", "driver_pay", "avg_revenue_per_min"),
    "kpi_table.csv": ("metric", "label_en", "label_es", "value", "unit"),
    "pareto_zones.csv": (
        "revenue_rank",
        "pu_location_id",
        "zone",
        "driver_pay",
        "cumulative_share",
    ),
    "unit_economics.csv": ("vehicle_code", "net_hourly_usd", "weekly_hours"),
    "weather_impact.csv": (
        "weather_regime",
        "trips",
        "share_of_trips",
        "avg_precipitation_mm",
    ),
}

#: Warehouse table that proves the load finished (it is built after the facts).
GATE_TABLE: str = "fact_zone_hour"

#: Tables the Superset generated datasets rely on.
EXPECTED_WAREHOUSE_TABLES: tuple[str, ...] = (
    "dim_zone",
    "dim_hour",
    "dim_date",
    "dim_platform",
    "dim_weather",
    "fact_trips",
    "fact_zone_hour",
    "fact_zone_dow_hour",
    "fact_platform_daily",
    "fact_zone_score",
)


# ---------------------------------------------------------------------------
# Snapshot + error types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MartReadiness:
    """Evidence collected by :func:`wait_for_fresh_marts`.

    The object is intentionally plain data so that callers can log it, assert on
    it in tests, or serialise it into a build report.
    """

    manifest: Mapping[str, Any]
    manifest_generated_at: str
    mart_columns: Mapping[str, tuple[str, ...]]
    warehouse_tables: tuple[str, ...]
    warehouse_schema: Mapping[str, tuple[str, ...]]
    kpi_snapshot: Mapping[str, Any]
    geojson_path: Path
    geojson_features: int
    attempts: int
    waited_s: float
    marts_dir: Path = field(default=MARTS_DIR)


class MartReadinessError(RuntimeError):
    """Raised when the data contract never converged inside the timeout."""

    def __init__(self, message: str, diagnostics: Sequence[str]) -> None:
        detail = "\n".join(f"  - {line}" for line in diagnostics)
        super().__init__(f"{message}\n{detail}")
        self.diagnostics: tuple[str, ...] = tuple(diagnostics)


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable without touching the clock)
# ---------------------------------------------------------------------------


def read_csv_header(path: Path) -> tuple[str, ...]:
    """Return the header of ``path`` without loading the file.

    A CSV written in the middle of a build can be empty or truncated; both raise
    :class:`ValueError` here so the caller can simply retry.
    """
    if not path.exists():
        return ()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        try:
            return tuple(next(csv.reader(handle)))
        except StopIteration:
            return ()


def warehouse_tables(path: Path) -> tuple[str, ...]:
    """List the base tables in the DuckDB file, tolerating a busy writer.

    The pipeline holds the write lock while loading facts, so a read-only
    connect can fail transiently.  That is expected and not an error: an empty
    tuple simply means "not ready yet".
    """
    if not path.exists():
        return ()
    import duckdb  # imported lazily: the build can report "waiting" without it

    try:
        with duckdb.connect(str(path), read_only=True) as con:
            rows = con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_type = 'BASE TABLE' ORDER BY table_name"
            ).fetchall()
    except (duckdb.Error, OSError):
        return ()
    return tuple(str(row[0]) for row in rows)


def warehouse_columns(path: Path) -> dict[str, tuple[str, ...]]:
    """Map every warehouse table to its ordered physical column list."""
    if not path.exists():
        return {}
    import duckdb

    try:
        with duckdb.connect(str(path), read_only=True) as con:
            rows = con.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "ORDER BY table_name, ordinal_position"
            ).fetchall()
    except (duckdb.Error, OSError):
        return {}
    schema: dict[str, list[str]] = {}
    for table, column in rows:
        schema.setdefault(str(table), []).append(str(column))
    return {table: tuple(cols) for table, cols in schema.items()}


def count_geojson_features(path: Path) -> int:
    """Number of polygons in the taxi-zone GeoJSON (0 when unreadable)."""
    if not path.exists():
        return 0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    features = payload.get("features")
    return len(features) if isinstance(features, list) else 0


def check_once() -> tuple[MartReadiness | None, list[str]]:
    """Run one readiness probe.

    Returns ``(snapshot, [])`` when the contract is final, otherwise
    ``(None, problems)`` with human-readable reasons.
    """
    problems: list[str] = []

    if not MANIFEST_PATH.exists():
        problems.append(f"missing manifest {MANIFEST_PATH}")
        manifest: dict[str, Any] = {}
    else:
        try:
            manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            problems.append(f"unreadable manifest ({exc.__class__.__name__})")
            manifest = {}

    marts = manifest.get("marts", {}) if isinstance(manifest, dict) else {}
    if not isinstance(marts, dict) or not marts:
        problems.append("manifest lists no marts")
        marts = {}

    mart_columns: dict[str, tuple[str, ...]] = {}
    for entry in marts.values():
        if not isinstance(entry, dict):
            continue
        file_name = str(entry.get("file", ""))
        if not file_name:
            continue
        file_path = MARTS_DIR / file_name
        if not file_path.exists():
            problems.append(f"manifest mart not on disk: {file_name}")
            continue
        columns = read_csv_header(file_path)
        if not columns:
            problems.append(f"empty mart: {file_name}")
            continue
        mart_columns[file_name] = columns
        declared = tuple(str(c) for c in entry.get("columns", ()))
        if declared and declared != columns:
            problems.append(f"manifest columns disagree with header for {file_name}")

    gate_path = MARTS_DIR / GATE_MART
    gate_columns = read_csv_header(gate_path)
    if not gate_columns:
        problems.append(f"{GATE_MART} missing or empty")
    elif GATE_COLUMN not in gate_columns:
        problems.append(f"{GATE_MART} lacks the {GATE_COLUMN} column (old schema)")
    else:
        mart_columns[GATE_MART] = gate_columns

    # Some marts (weather_impact, zone_deadhead_risk) are written by the
    # feature stage but are not listed in the manifest.  The BI layer consumes
    # them directly, so every CSV on disk is part of the contract.
    for csv_path in sorted(MARTS_DIR.glob("*.csv")):
        if csv_path.name in mart_columns:
            continue
        columns = read_csv_header(csv_path)
        if not columns:
            problems.append(f"empty mart: {csv_path.name}")
            continue
        mart_columns[csv_path.name] = columns

    for file_name, required in REQUIRED_MARTS.items():
        columns = mart_columns.get(file_name, ())
        if not columns:
            problems.append(f"required mart missing: {file_name}")
            continue
        missing = [col for col in required if col not in columns]
        if missing:
            problems.append(f"{file_name} lacks columns: {', '.join(missing)}")

    # Freshness: a file touched in the last few seconds may still be flushing.
    now = time.time()
    for file_name in list(mart_columns) + ["marts_manifest.json"]:
        path = MARTS_DIR / file_name
        try:
            age = now - path.stat().st_mtime
        except OSError:
            continue
        if age < 5.0:
            problems.append(f"{file_name} was modified {age:.1f}s ago (still writing)")

    tables = warehouse_tables(WAREHOUSE_PATH)
    if not tables:
        problems.append(f"warehouse {WAREHOUSE_PATH.name} missing or locked")
    elif GATE_TABLE not in tables:
        problems.append(f"warehouse lacks table {GATE_TABLE} (only: {', '.join(tables)})")

    schema = warehouse_columns(WAREHOUSE_PATH) if tables else {}
    for table in EXPECTED_WAREHOUSE_TABLES:
        if tables and table not in tables:
            problems.append(f"warehouse lacks expected table {table}")

    kpi_snapshot: dict[str, Any] = {}
    if KPI_SNAPSHOT_PATH.exists():
        try:
            kpi_snapshot = json.loads(KPI_SNAPSHOT_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            problems.append(f"unreadable kpi_snapshot.json ({exc.__class__.__name__})")
    else:
        problems.append("missing kpi_snapshot.json")

    features = count_geojson_features(GEOJSON_PATH)
    if features < 200:
        problems.append(f"taxi_zones.geojson has {features} features (expected 260+)")

    if problems:
        return None, problems

    return (
        MartReadiness(
            manifest=manifest,
            manifest_generated_at=str(manifest.get("generated_at", "")),
            mart_columns={name: cols for name, cols in sorted(mart_columns.items())},
            warehouse_tables=tables,
            warehouse_schema=dict(sorted(schema.items())),
            kpi_snapshot=kpi_snapshot,
            geojson_path=GEOJSON_PATH,
            geojson_features=features,
            attempts=0,
            waited_s=0.0,
        ),
        [],
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def wait_for_fresh_marts(
    timeout_s: float = 1500.0,
    *,
    poll_s: float = 60.0,
    max_attempts: int = 25,
    echo: bool = True,
) -> MartReadiness:
    """Block until the marts and warehouse are final, then return the contract.

    Parameters
    ----------
    timeout_s:
        Soft wall-clock budget.  The attempt cap is the hard limit: with the
        defaults (25 attempts x 60 s) the two agree at 25 minutes.
    poll_s:
        Sleep between probes, as mandated by the pipeline runbook (60 s).
    max_attempts:
        Upper bound on probes, so a hung pipeline cannot block CI forever.
    echo:
        Print progress lines; the build script keeps this on, tests can mute it.

    Raises
    ------
    MartReadinessError
        When no attempt produced a final contract.  The message lists the exact
        remaining problems so the operator knows what to fix.
    """
    started = time.monotonic()
    attempt = 0
    last_problems: list[str] = ["no probe executed"]
    deadline = started + max(0.0, timeout_s)

    while attempt < max_attempts:
        attempt += 1
        snapshot, problems = check_once()
        elapsed = time.monotonic() - started
        if snapshot is not None:
            snapshot = MartReadiness(
                manifest=snapshot.manifest,
                manifest_generated_at=snapshot.manifest_generated_at,
                mart_columns=snapshot.mart_columns,
                warehouse_tables=snapshot.warehouse_tables,
                warehouse_schema=snapshot.warehouse_schema,
                kpi_snapshot=snapshot.kpi_snapshot,
                geojson_path=snapshot.geojson_path,
                geojson_features=snapshot.geojson_features,
                attempts=attempt,
                waited_s=round(elapsed, 1),
            )
            if echo:
                print(
                    f"[wait] marts ready after {elapsed:.0f}s ({attempt} probe(s)): "
                    f"{len(snapshot.mart_columns)} marts, "
                    f"{len(snapshot.warehouse_tables)} warehouse tables, "
                    f"{snapshot.geojson_features} zone polygons"
                )
            return snapshot

        last_problems = problems
        if echo:
            preview = "; ".join(problems[:4])
            if len(problems) > 4:
                preview += f"; (+{len(problems) - 4} more)"
            print(f"[wait] probe {attempt}/{max_attempts} not ready: {preview}")

        remaining = deadline - time.monotonic()
        if attempt >= max_attempts or remaining <= 0:
            break
        time.sleep(min(poll_s, max(0.0, remaining)))

    elapsed = time.monotonic() - started
    raise MartReadinessError(
        "The data contract never converged: marts/warehouse are not final after "
        f"{attempt} probe(s) in {elapsed:.0f}s. Run `python run_pipeline.py "
        "run-pipeline` (or wait for the running pipeline) and retry.",
        last_problems,
    )


__all__ = [
    "EXPECTED_WAREHOUSE_TABLES",
    "GATE_COLUMN",
    "GATE_MART",
    "GATE_TABLE",
    "MANIFEST_PATH",
    "MARTS_DIR",
    "MartReadiness",
    "MartReadinessError",
    "REQUIRED_MARTS",
    "WAREHOUSE_PATH",
    "check_once",
    "count_geojson_features",
    "read_csv_header",
    "wait_for_fresh_marts",
    "warehouse_columns",
    "warehouse_tables",
]
