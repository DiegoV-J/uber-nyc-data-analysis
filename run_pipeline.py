"""
run_pipeline.py
===============
Cross-platform master orchestrator -- the Windows/POSIX equivalent of the
``Makefile``, and the single entry point for reproducing the whole platform.

Why a second entry point?
    ``make`` is not installed on a default Windows workstation. This script
    exposes exactly the same targets as first-class subcommands so the project
    is reproducible with nothing but Python.

Commands
--------
::

    python run_pipeline.py download-real-data
    python run_pipeline.py run-pipeline
    python run_pipeline.py build-excel
    python run_pipeline.py build-bi
    python run_pipeline.py build-latex-report
    python run_pipeline.py test
    python run_pipeline.py verify
    python run_pipeline.py all

Examples
--------
::

    # Full year of every TLC service, then everything downstream
    python run_pipeline.py all --scope full

    # CI smoke run: four real months, no re-download
    python run_pipeline.py all --scope sample-fast --skip-download

    # Just prove the Definition of Done
    python run_pipeline.py verify
"""

from __future__ import annotations

import argparse
import importlib
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import (  # noqa: E402
    BI_DIR,
    DUCKDB_PATH,
    KPI_SNAPSHOT_PATH,
    MARTS_DIR,
    QUALITY_AUDIT_PATH,
    RAW_DIR,
    REPORTS_DIR,
)
from src.logging_utils import get_logger  # noqa: E402

log = get_logger("run_pipeline")

TEX_PDF_EN = REPORTS_DIR / "NYC_TLC_Executive_Report.pdf"
TEX_PDF_ES = REPORTS_DIR / "NYC_TLC_Informe_Ejecutivo.pdf"
EXCEL_DIR = ROOT / "excel_models"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _run_module(module: str, *args: str) -> int:
    """Execute ``python -m <module>`` as a subprocess, streaming output."""
    cmd = [sys.executable, "-m", module, *args]
    log.info("exec", extra={"cmd": " ".join(cmd[1:])})
    return subprocess.call(cmd, cwd=str(ROOT), env={**__import__("os").environ, "PYTHONPATH": str(ROOT)})


def _run_script(path: Path, *args: str) -> int:
    if not path.exists():
        log.error("script missing", extra={"path": str(path)})
        return 1
    cmd = [sys.executable, str(path), *args]
    log.info("exec", extra={"cmd": " ".join(cmd[1:])})
    return subprocess.call(cmd, cwd=str(ROOT), env={**__import__("os").environ, "PYTHONPATH": str(ROOT)})


def _module_exists(name: str) -> bool:
    try:
        importlib.import_module(name)
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------


def cmd_download_real_data(args: argparse.Namespace) -> int:
    """Download and verify the real NYC TLC + Open-Meteo estate."""
    from src.real_data_downloader import download_real_data

    records = download_real_data(
        scope=args.scope,
        year=args.year,
        months=args.months,
        services=tuple(args.services),
        force=args.force,
    )
    total = sum(r.megabytes for r in records)
    print(f"\n{len(records)} artefacts verified, {total:,.1f} MB in {RAW_DIR}")
    return 0


def cmd_run_pipeline(args: argparse.Namespace) -> int:
    """Ingest -> clean -> features -> marts -> warehouse."""
    from src.main import PipelineConfig, run_pipeline

    cfg = PipelineConfig(
        scope=args.scope,
        year=args.year,
        months=tuple(args.months) if args.months else (),
        skip_download=args.skip_download,
        force_download=args.force,
        materialize=not args.no_materialize,
        build_warehouse=not args.no_warehouse,
        validate_contract=not args.no_contract,
    )
    result = run_pipeline(cfg)
    return 0 if result.rows_clean > 0 else 1


def cmd_build_excel(args: argparse.Namespace) -> int:
    """Rebuild every Excel model from the real marts."""
    rc = _run_module("excel_models.build_excel_model")
    rc |= _run_module("excel_models.build_analytics_excel")
    return rc


def cmd_build_bi(args: argparse.Namespace) -> int:
    """Generate the Apache Superset / Tableau / Power BI artefacts."""
    return _run_module("bi_analytics.build_bi_assets")


def cmd_build_latex(args: argparse.Namespace) -> int:
    """Generate vector charts and compile both bilingual PDF reports."""
    return _run_module("reports.generate_report", "--lang", args.lang)


def cmd_test(args: argparse.Namespace) -> int:
    """Run the pytest suite."""
    return subprocess.call(
        [sys.executable, "-m", "pytest", "tests", "-q"],
        cwd=str(ROOT),
        env={**__import__("os").environ, "PYTHONPATH": str(ROOT)},
    )


def cmd_all(args: argparse.Namespace) -> int:
    """Full end-to-end build, in dependency order."""
    steps: list[tuple[str, Callable[[argparse.Namespace], int]]] = [
        ("download-real-data", cmd_download_real_data),
        ("run-pipeline", cmd_run_pipeline),
        ("build-excel", cmd_build_excel),
        ("build-bi", cmd_build_bi),
        ("build-latex-report", cmd_build_latex),
        ("test", cmd_test),
        ("verify", cmd_verify),
    ]
    failures: list[str] = []
    for name, fn in steps:
        print(f"\n{'=' * 74}\n  RUNNING: {name}\n{'=' * 74}")
        t0 = time.perf_counter()
        rc = fn(args)
        print(f"  -> {name}: {'OK' if rc == 0 else f'FAILED ({rc})'} in {time.perf_counter() - t0:.1f}s")
        if rc != 0:
            failures.append(name)
    if failures:
        print(f"\nFAILED STEPS: {', '.join(failures)}")
        return 1
    print("\nALL STEPS COMPLETE")
    return 0


# ---------------------------------------------------------------------------
# Definition of Done verification
# ---------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


def _check_raw_is_real() -> Check:
    """Prove the lake is real TLC data and not the old synthetic artefact."""
    files = sorted(RAW_DIR.glob("yellow_tripdata_*.parquet")) + sorted(
        RAW_DIR.glob("fhvhv_tripdata_*.parquet")
    )
    if not files:
        return Check("Raw real TLC Parquet present", False, "no trip-data parquet in data/raw")
    total_mb = sum(f.stat().st_size for f in files) / 1048576
    if total_mb < 50:
        return Check("Raw real TLC Parquet present", False, f"suspiciously small: {total_mb:.1f} MB")
    return Check("Raw real TLC Parquet present", True, f"{len(files)} files, {total_mb:,.0f} MB")


def _check_no_freshkills() -> Check:
    """The synthetic bias regression test: zone 82 must not lead the ranking."""
    import pandas as pd

    path = MARTS_DIR / "zone_scores.csv"
    if not path.exists():
        return Check("Synthetic bias eliminated (zone 82 not in top 10)", False, "zone_scores.csv missing")
    df = pd.read_csv(path)
    df = df[df["eligible_for_ranking"]] if "eligible_for_ranking" in df else df
    top10 = set(df.head(10)["pu_location_id"].astype(int))
    if 82 in top10:
        return Check(
            "Synthetic bias eliminated (zone 82 not in top 10)",
            False,
            "zone 82 still ranks in the top 10",
        )
    leaders = ", ".join(df.head(3)["zone"].astype(str))
    return Check("Synthetic bias eliminated (zone 82 not in top 10)", True, f"leaders: {leaders}")


def _check_processed_outputs() -> Check:
    needed = [
        KPI_SNAPSHOT_PATH,
        QUALITY_AUDIT_PATH,
        MARTS_DIR / "zone_scores.csv",
        MARTS_DIR / "platform_economics.csv",
        MARTS_DIR / "weather_impact.csv",
        MARTS_DIR / "markov_transition_matrix.parquet",
    ]
    missing = [str(p.relative_to(ROOT)) for p in needed if not p.exists()]
    return Check(
        "data/processed contains clean datasets, weather and zone profiles",
        not missing,
        "missing: " + ", ".join(missing) if missing else f"{len(needed)} artefacts present",
    )


def _check_warehouse() -> Check:
    if not DUCKDB_PATH.exists():
        return Check("DuckDB warehouse built", False, "nyc_tlc_dw.duckdb missing")
    from src.db_loader import warehouse_summary

    summary = warehouse_summary(DUCKDB_PATH)
    n = len(summary.get("tables", {}))
    return Check(
        "DuckDB warehouse built",
        n >= 8,
        f"{n} tables, {summary.get('size_mb', 0):,} MB",
    )


def _check_excel() -> Check:
    files = sorted(EXCEL_DIR.glob("*.xlsx"))
    if len(files) < 2:
        return Check("Excel models regenerated", False, f"only {len(files)} workbook(s)")
    return Check("Excel models regenerated", True, f"{len(files)} workbooks")


def _check_bi() -> Check:
    needed = [
        BI_DIR / "superset" / "docker-compose.superset.yml",
        BI_DIR / "tableau" / "NYC_TLC_Executive_Dashboard.twb",
        BI_DIR / "powerbi" / "dax_measures.tmdl",
        BI_DIR / "powerbi" / "queries.m",
    ]
    missing = [str(p.relative_to(ROOT)) for p in needed if not p.exists()]
    return Check(
        "bi_analytics has Superset + Tableau + Power BI artefacts",
        not missing,
        "missing: " + ", ".join(missing) if missing else "all present",
    )


def _check_latex() -> Check:
    tex = list((REPORTS_DIR / "latex_templates").glob("*.tex"))
    pdfs = [p for p in (TEX_PDF_EN, TEX_PDF_ES) if p.exists()]
    ok = len(tex) >= 2 and len(pdfs) == 2
    detail = f"{len(tex)} .tex templates, {len(pdfs)}/2 PDFs"
    if pdfs:
        sizes = ", ".join(f"{p.name}={p.stat().st_size / 1024:.0f}KB" for p in pdfs)
        detail += f" ({sizes})"
    return Check("LaTeX reports compiled to PDF", ok, detail)


def _check_tests() -> Check:
    rc = subprocess.call(
        [sys.executable, "-m", "pytest", "tests", "-q", "--no-header"],
        cwd=str(ROOT),
        env={**__import__("os").environ, "PYTHONPATH": str(ROOT)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return Check("pytest suite passes", rc == 0, "exit code " + str(rc))


def _check_artefacts_are_real() -> Check:
    """Every reported KPI must be finite and non-trivial."""
    import json

    if not KPI_SNAPSHOT_PATH.exists():
        return Check("KPI snapshot is populated with real values", False, "kpi_snapshot.json missing")
    snap = json.loads(KPI_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    checks = {
        "total_trips": 1_000_000,
        "total_driver_pay_usd": 1_000_000,
        "avg_fare_usd": 1.0,
    }
    bad = [k for k, floor in checks.items() if float(snap.get(k, 0)) < floor]
    if bad:
        return Check("KPI snapshot is populated with real values", False, f"implausible: {bad}")
    return Check(
        "KPI snapshot is populated with real values",
        True,
        f"{snap['total_trips']:,} trips, USD {snap['total_driver_pay_usd'] / 1e6:,.1f}M driver pay",
    )


def cmd_verify(args: argparse.Namespace) -> int:
    """Evaluate every Definition-of-Done criterion and print a scorecard."""
    checks = [
        _check_raw_is_real(),
        _check_processed_outputs(),
        _check_no_freshkills(),
        _check_warehouse(),
        _check_excel(),
        _check_bi(),
        _check_latex(),
        _check_artefacts_are_real(),
        _check_tests(),
    ]
    width = max(len(c.name) for c in checks) + 2
    print("\n" + "=" * 78)
    print("  DEFINITION OF DONE -- VERIFICATION SCORECARD")
    print("=" * 78)
    for c in checks:
        mark = "PASS" if c.ok else "FAIL"
        print(f"  [{mark}] {c.name:<{width}} {c.detail}")
    passed = sum(c.ok for c in checks)
    print("-" * 78)
    print(f"  {passed}/{len(checks)} criteria satisfied")
    print("=" * 78)
    return 0 if passed == len(checks) else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Cross-platform orchestrator for the NYC TLC analytics platform.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--scope", choices=["sample", "sample-fast", "full"], default="sample")
    p.add_argument("--year", type=int, default=2025)
    p.add_argument("--months", nargs="+", type=int, default=None)
    p.add_argument("--services", nargs="+", default=["yellow", "hvfhv"])
    p.add_argument("--skip-download", action="store_true", help="Reuse the local raw lake")
    p.add_argument("--force", action="store_true", help="Force re-download / rebuild")
    p.add_argument("--no-materialize", action="store_true")
    p.add_argument("--no-warehouse", action="store_true")
    p.add_argument("--no-contract", action="store_true")
    p.add_argument("--lang", choices=["en", "es", "both"], default="both")

    sub = p.add_subparsers(dest="command", required=True)
    for name, fn in (
        ("download-real-data", cmd_download_real_data),
        ("run-pipeline", cmd_run_pipeline),
        ("build-excel", cmd_build_excel),
        ("build-bi", cmd_build_bi),
        ("build-latex-report", cmd_build_latex),
        ("test", cmd_test),
        ("verify", cmd_verify),
        ("all", cmd_all),
    ):
        sp = sub.add_parser(name, help=fn.__doc__.splitlines()[0] if fn.__doc__ else name)
        sp.set_defaults(func=fn)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
