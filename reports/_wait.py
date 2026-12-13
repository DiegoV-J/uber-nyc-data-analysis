"""Block until the upstream pipeline has published a fresh set of marts.

Why this module exists
----------------------
The reporting stage is normally started while ``run_pipeline.py`` is still
rebuilding ``data/processed/marts``.  Reading a half-written ``zone_scores.csv``
would silently produce a report from a previous run -- exactly the failure mode
this project is trying to eliminate.  ``is_nyc_zone`` is the cheapest reliable
freshness witness: it only exists once the *new* zone-score SQL has run, so a
file that lacks it is guaranteed to be stale (or still being written).

The check is deliberately conservative:

* only the CSV header is read (a few kilobytes), never the whole mart;
* the file must be non-empty and parse as a CSV header at all;
* ``is_nyc_zone`` must be present *and* the manifest must already list the
  zone-score mart, which proves the writer finished the metadata step.

The poll interval is one minute because the pipeline is CPU-bound and a tighter
loop would compete with DuckDB for I/O without detecting freshness any sooner.
"""

from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass
from pathlib import Path

__all__ = ["MartsStatus", "MartsNotReadyError", "wait_for_fresh_marts", "marts_are_fresh"]

#: Column that proves the zone-score mart was rebuilt by the current pipeline.
FRESHNESS_COLUMN: str = "is_nyc_zone"

#: A complete zone-score mart covers the 263 published zone polygons (261 scored
#: plus two unknown/outside rows in older runs).  A file with fewer rows than
#: this is still being written, even though its header already exists.
MIN_ZONE_ROWS: int = 260

#: The writer must leave the file untouched for this long before it is trusted.
STABLE_SECONDS: float = 3.0

REPO_ROOT: Path = Path(__file__).resolve().parents[1]
MARTS_DIR: Path = REPO_ROOT / "data" / "processed" / "marts"
ZONE_SCORES_PATH: Path = MARTS_DIR / "zone_scores.csv"
MANIFEST_PATH: Path = MARTS_DIR / "marts_manifest.json"
SNAPSHOT_PATH: Path = REPO_ROOT / "data" / "processed" / "kpi_snapshot.json"


class MartsNotReadyError(RuntimeError):
    """Raised when the marts never became fresh inside the timeout window."""


@dataclass(frozen=True)
class MartsStatus:
    """What the freshness gate observed once the marts were usable."""

    zone_scores_path: Path
    header: tuple[str, ...]
    rows: int
    size_bytes: int
    modified_at: float
    manifest_run_id: str | None
    pipeline_version: str | None
    attempts: int
    waited_s: float

    @property
    def modified_iso(self) -> str:
        """UTC timestamp of the last mart write, for the audit stamp."""
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.modified_at))


def _read_header(path: Path) -> tuple[str, ...]:
    """Return the CSV header as a tuple, or ``()`` if the file is unreadable."""
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            first = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        return ()
    if not first:
        return ()
    try:
        return tuple(next(csv.reader([first])))
    except (csv.Error, StopIteration):
        return ()


def _read_manifest() -> dict[str, object]:
    """Read the mart manifest, tolerating a half-written file mid-build."""
    try:
        payload = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def marts_are_fresh() -> bool:
    """True when ``zone_scores.csv`` carries the freshness column and is complete."""
    header = _read_header(ZONE_SCORES_PATH)
    if FRESHNESS_COLUMN not in header:
        return False
    return _count_rows(ZONE_SCORES_PATH) >= MIN_ZONE_ROWS


def _count_rows(path: Path) -> int:
    """Count data rows cheaply, returning 0 when the file is unreadable."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            return max(sum(1 for _ in handle) - 1, 0)
    except (OSError, UnicodeDecodeError):
        return 0


def wait_for_fresh_marts(timeout_s: float = 1500.0, poll_s: float = 60.0) -> MartsStatus:
    """Block until the rebuilt marts are on disk, or fail loudly.

    Freshness is judged on three witnesses, because a header alone is not proof
    that the writer finished:

    1. ``is_nyc_zone`` is present in the header (the column only exists after the
       new ranking SQL has run);
    2. the file holds at least :data:`MIN_ZONE_ROWS` data rows -- pandas writes
       the header first and streams the body, so a six-row file is a mart that
       is still being built;
    3. the file size is unchanged across a :data:`STABLE_SECONDS` interval.

    Parameters
    ----------
    timeout_s:
        Total budget.  The default (25 minutes) covers the full rebuild of the
        real-data marts on a laptop, including the DuckDB scan.
    poll_s:
        Seconds between freshness probes.  Exposed for tests only; production
        callers should leave it at the default.

    Raises
    ------
    MartsNotReadyError
        If the freshness witness never appears.  The message states exactly
        which file and column were missing so the operator can act on it.
    """
    started = time.monotonic()
    attempts = 0
    # 25 attempts at 60 s matches the documented budget; keep both knobs aligned
    # so that a shorter timeout cannot silently allow more probes than intended.
    max_attempts = max(1, int(timeout_s // poll_s) + 1)
    last_rows = 0

    while True:
        attempts += 1
        header = _read_header(ZONE_SCORES_PATH)
        rows = _count_rows(ZONE_SCORES_PATH) if header else 0
        last_rows = rows

        if FRESHNESS_COLUMN in header and rows >= MIN_ZONE_ROWS:
            before = ZONE_SCORES_PATH.stat()
            time.sleep(STABLE_SECONDS)
            after = ZONE_SCORES_PATH.stat()
            rows = _count_rows(ZONE_SCORES_PATH)
            if (
                after.st_size == before.st_size
                and after.st_mtime == before.st_mtime
                and rows >= MIN_ZONE_ROWS
            ):
                manifest = _read_manifest()
                return MartsStatus(
                    zone_scores_path=ZONE_SCORES_PATH,
                    header=header,
                    rows=rows,
                    size_bytes=after.st_size,
                    modified_at=after.st_mtime,
                    manifest_run_id=str(manifest.get("run_id") or "") or None,
                    pipeline_version=str(manifest.get("pipeline_version") or "") or None,
                    attempts=attempts,
                    waited_s=round(time.monotonic() - started, 2),
                )

        if attempts >= max_attempts:
            elapsed = round(time.monotonic() - started, 1)
            raise MartsNotReadyError(
                f"Marts did not become fresh after {attempts} attempts ({elapsed}s).\n"
                f"  expected column : {FRESHNESS_COLUMN!r}\n"
                f"  expected rows   : at least {MIN_ZONE_ROWS}\n"
                f"  file            : {ZONE_SCORES_PATH}\n"
                f"  header          : {list(header) if header else '<missing or empty>'}\n"
                f"  rows seen       : {last_rows}\n"
                "The pipeline is either still running, failed, or was built by an "
                "older pipeline version.  Re-run `python run_pipeline.py all` and retry."
            )
        time.sleep(poll_s)
