"""
logging_utils.py
================
Structured, dual-sink logging for the pipeline.

Two sinks are configured:

1. **Human console sink** -- compact, colour-free, ASCII-only so that it works
   on Windows ``cp1252`` consoles as well as POSIX terminals.
2. **Machine JSON-Lines sink** -- one JSON object per record in
   ``logs/pipeline_<run_id>.jsonl`` for downstream observability tooling
   (Loki / Datadog ingestion, or simply ``jq``).

Usage
-----
>>> from src.logging_utils import get_logger, new_run_id
>>> log = get_logger(__name__)
>>> log.info("downloaded", extra={"ctx": {"file": "yellow_tripdata_2025-01.parquet"}})
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from src.config import LOG_DIR

_CONSOLE_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)-28s | %(message)s"
_DATE_FORMAT = "%H:%M:%S"

_CONFIGURED = False
_RUN_ID = os.getenv("NYC_TLC_RUN_ID") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")[:15] + "-" + uuid.uuid4().hex[:6]


#: Attributes every LogRecord already owns; anything else is caller context.
_RESERVED: frozenset[str] = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()
) | {"message", "asctime"}


def _extract_context(record: logging.LogRecord) -> dict[str, Any]:
    """Collect caller-supplied context from either ``extra={...}`` or ``ctx=``.

    ``log.info("msg", extra={"file": name})`` and
    ``log.info("msg", extra={"ctx": {"file": name}})`` are both supported so
    that call sites stay terse without losing machine-readable fields.
    """
    fields = {k: v for k, v in record.__dict__.items() if k not in _RESERVED}
    ctx = fields.pop("ctx", None)
    merged: dict[str, Any] = dict(ctx) if isinstance(ctx, dict) else {}
    merged.update(fields)
    return merged


class JsonLineFormatter(logging.Formatter):
    """Serialise every record as a single JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "run_id": _RUN_ID,
        }
        ctx = _extract_context(record)
        if ctx:
            payload["ctx"] = ctx
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class ConsoleFormatter(logging.Formatter):
    """ASCII-only console formatter with inline context rendering."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003
        base = super().format(record)
        ctx = _extract_context(record)
        if ctx:
            pairs = " ".join(f"{k}={v}" for k, v in ctx.items() if v is not None)
            if pairs:
                return f"{base} | {pairs}"
        return base


def _configure() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("nyc_tlc")
    root.setLevel(os.getenv("NYC_TLC_LOG_LEVEL", "INFO").upper())
    root.propagate = False

    if not root.handlers:
        console = logging.StreamHandler(stream=sys.stdout)
        console.setFormatter(ConsoleFormatter(_CONSOLE_FORMAT, _DATE_FORMAT))
        root.addHandler(console)

        jsonl_path = LOG_DIR / f"pipeline_{_RUN_ID}.jsonl"
        file_handler = logging.FileHandler(jsonl_path, encoding="utf-8")
        file_handler.setFormatter(JsonLineFormatter())
        root.addHandler(file_handler)

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced logger wired to both sinks."""
    _configure()
    short = name.split(".")[-1]
    return logging.getLogger(f"nyc_tlc.{short}")


def new_run_id() -> str:
    """Expose the run identifier so it can be stamped into artefacts."""
    return _RUN_ID


class _Timer:
    """Context manager that times a block and logs the duration."""

    def __init__(self, logger: logging.Logger, label: str) -> None:
        self.logger = logger
        self.label = label
        self.elapsed = 0.0

    def __enter__(self) -> "_Timer":
        self._t0 = time.perf_counter()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.elapsed = time.perf_counter() - self._t0
        self.logger.info(
            f"{self.label} done",
            extra={"ctx": {"seconds": round(self.elapsed, 2)}},
        )


def timed(logger: logging.Logger, label: str) -> _Timer:
    """``with timed(log, "clean"): ...`` -> logs elapsed seconds."""
    return _Timer(logger, label)


@contextmanager
def stage(logger: logging.Logger, title: str) -> Iterator[None]:
    """Render a visual stage banner in the console sink."""
    bar = "=" * 74
    logger.info(bar)
    logger.info(f"  {title}")
    logger.info(bar)
    t0 = time.perf_counter()
    try:
        yield
    finally:
        logger.info(f"--- stage finished in {time.perf_counter() - t0:.2f}s ---")


def log_path(logger: logging.Logger) -> Path:
    """Absolute path of the active JSONL log file (for diagnostics)."""
    return LOG_DIR / f"pipeline_{_RUN_ID}.jsonl"
