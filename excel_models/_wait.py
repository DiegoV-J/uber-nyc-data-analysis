"""Data-readiness guard for the Excel modelling layer.

Why: the pipeline rewrites the CSV marts in place. Building a workbook while a
mart is half-written, or before the new schema lands, would silently embed stale
or partial figures in a document that looks authoritative. This module blocks
until the published contract exposes its freshness marker, then lets the
builders read the files.

The marker is ``is_nyc_zone`` in ``zone_scores.csv``: the spatial feature stage
adds it only when the full zone scoring output has been persisted. The guard
also verifies that every mart the workbooks consume is present, so a missing
file fails with one clear error instead of a stack of pandas errors.
"""

from __future__ import annotations

import csv
import time
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT: Path = Path(__file__).resolve().parents[1]
MARTS_DIR: Path = PROJECT_ROOT / "data" / "processed" / "marts"

#: Every CSV mart used by at least one workbook builder.
REQUIRED_MARTS: tuple[str, ...] = (
    "airport_economics.csv",
    "borough_summary.csv",
    "city_hourly_demand.csv",
    "daily_demand.csv",
    "heatmap_dow_hour.csv",
    "kpi_table.csv",
    "pareto_zones.csv",
    "pay_stats.csv",
    "platform_economics.csv",
    "service_comparison.csv",
    "take_rate_sensitivity.csv",
    "tlc_min_pay_sensitivity.csv",
    "trip_duration_hist.csv",
    "unit_economics.csv",
    "weather_impact.csv",
    "zone_deadhead_risk.csv",
    "zone_hour_demand.csv",
    "zone_scores.csv",
)

#: Mart and column that prove the spatial feature stage has completed.
FRESHNESS_MART: str = "zone_scores.csv"
FRESHNESS_COLUMN: str = "is_nyc_zone"

#: Default polling policy: 25 checks, one minute apart (25 minutes).
DEFAULT_TIMEOUT_S: float = 1500.0
DEFAULT_POLL_INTERVAL_S: float = 60.0
DEFAULT_MAX_ATTEMPTS: int = 25


class MartsNotReadyError(RuntimeError):
    """Raised when the marts never expose the schema the workbooks require."""


class DataContractError(RuntimeError):
    """Raised when a required mart, JSON document or column is missing."""


@dataclass(frozen=True)
class MartsStatus:
    """Result of a successful readiness check."""

    marts_dir: Path
    attempts: int
    waited_seconds: float


def _read_header(path: Path) -> list[str]:
    """Return the CSV header without loading the body."""
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        return next(reader, [])


def _check(marts_dir: Path) -> str:
    """Return an empty string when ready, otherwise a human-readable problem."""
    if not marts_dir.is_dir():
        return f"marts directory not found: {marts_dir}"

    missing = [name for name in REQUIRED_MARTS if not (marts_dir / name).is_file()]
    if missing:
        return "missing mart files: " + ", ".join(missing)

    freshness_path = marts_dir / FRESHNESS_MART
    try:
        header = _read_header(freshness_path)
    except (OSError, csv.Error) as exc:
        return f"cannot read {freshness_path.name}: {exc}"

    if FRESHNESS_COLUMN not in header:
        return (
            f"{FRESHNESS_MART} is stale: column '{FRESHNESS_COLUMN}' is absent "
            f"(found {len(header)} columns)"
        )
    return ""


def wait_for_fresh_marts(
    timeout_s: float = DEFAULT_TIMEOUT_S,
    *,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_dir: Path | str | None = None,
    verbose: bool = True,
) -> MartsStatus:
    """Block until the marts expose the final schema.

    Args:
        timeout_s: Hard wall-clock budget for the wait, in seconds.
        poll_interval_s: Sleep between checks. Defaults to 60 seconds.
        max_attempts: Maximum number of checks, including the first one.
        base_dir: Repository root. Defaults to the package's parent directory.
        verbose: Print a one-line status for each failed check.

    Returns:
        ``MartsStatus`` describing the successful check.

    Raises:
        MartsNotReadyError: If the schema is still stale after the last attempt.
    """
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    if poll_interval_s <= 0:
        raise ValueError("poll_interval_s must be positive")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    root = Path(base_dir).resolve() if base_dir is not None else PROJECT_ROOT
    marts_dir = root / "data" / "processed" / "marts"

    if not marts_dir.is_dir():
        raise MartsNotReadyError(
            f"Marts directory not found: {marts_dir}. "
            "Run `python run_pipeline.py` before building a workbook."
        )
    missing = [name for name in REQUIRED_MARTS if not (marts_dir / name).is_file()]
    if missing:
        raise MartsNotReadyError(
            "Required mart files are missing: " + ", ".join(missing) + ". "
            "Run `python run_pipeline.py` before building a workbook."
        )

    started = time.monotonic()
    last_problem = "not checked"
    attempt = 0

    for attempt in range(1, max_attempts + 1):
        last_problem = _check(marts_dir)
        if not last_problem:
            elapsed = time.monotonic() - started
            if verbose:
                print(
                    f"[marts] ready after {attempt} check(s), "
                    f"{elapsed:.1f}s: {marts_dir}"
                )
            return MartsStatus(
                marts_dir=marts_dir,
                attempts=attempt,
                waited_seconds=elapsed,
            )

        elapsed = time.monotonic() - started
        if attempt >= max_attempts or elapsed >= timeout_s:
            break

        sleep_s = min(poll_interval_s, max(0.0, timeout_s - elapsed))
        if verbose:
            print(
                f"[marts] check {attempt}/{max_attempts} not ready: {last_problem}; "
                f"retrying in {sleep_s:.0f}s",
                flush=True,
            )
        if sleep_s > 0:
            time.sleep(sleep_s)

    elapsed = time.monotonic() - started
    raise MartsNotReadyError(
        f"Marts did not reach the required schema after {attempt} check(s) "
        f"and {elapsed:.0f}s. Last check: {last_problem}. "
        f"Expected column '{FRESHNESS_COLUMN}' in {marts_dir / FRESHNESS_MART}. "
        "Run `python run_pipeline.py` to rebuild the marts, then retry."
    )
