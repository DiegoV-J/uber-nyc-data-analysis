"""
generate_synthetic_data.py
==========================
**CI-only** deterministic fixture generator.

Retained exclusively for the reason it is still useful: unit tests and CI runs
must execute in seconds without a 2.1 GB network download. It is *never* a data
source for any analytical output, and every artefact it produces is written to
``data/interim/ci_fixtures/`` with a ``SYNTHETIC_CI_FIXTURE`` marker in the file
name so it can never be mistaken for the real estate.

Usage
-----
::

    python -m src.generate_synthetic_data --rows 500
    python -m src.generate_synthetic_data --synthetic-ci-test

The real platform uses :mod:`src.real_data_downloader` exclusively.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

import numpy as np
import pandas as pd

from src.config import INTERIM_DIR, RANDOM_SEED, SERVICE_HVFHV, SERVICE_YELLOW
from src.logging_utils import get_logger

log = get_logger(__name__)

CI_FIXTURE_DIR: Path = INTERIM_DIR / "ci_fixtures"
MarkedFrame = pd.DataFrame

#: Small set of real TLC zones used by the fixtures (id, name, borough).
_ZONES: tuple[tuple[int, str, str], ...] = (
    (132, "JFK Airport", "Queens"),
    (138, "LaGuardia Airport", "Queens"),
    (161, "Midtown Center", "Manhattan"),
    (237, "Upper East Side South", "Manhattan"),
    (79, "East Village", "Manhattan"),
    (68, "East Chelsea", "Manhattan"),
)


def _pickups(rng: np.random.Generator, n: int) -> pd.DatetimeIndex:
    """Uniform random pickup instants inside a fixed CI window."""
    base = pd.Timestamp("2025-01-15 06:00:00")
    offsets = rng.integers(0, 7 * 24 * 3600, size=n)
    return base + pd.to_timedelta(offsets, unit="s")


def build_yellow_fixture(rows: int = 400, seed: int = RANDOM_SEED) -> pd.DataFrame:
    """Build a Yellow-taxi-shaped frame (the TLC physical schema)."""
    rng = np.random.default_rng(seed)
    n = rows
    pickup = _pickups(rng, n)
    duration = rng.integers(2, 60, size=n)
    miles = np.round(rng.gamma(2.0, 1.8, size=n), 2)
    fare = np.round(3.0 + 2.5 * miles + 0.35 * duration, 2)
    tips = np.round(np.where(rng.random(n) < 0.7, fare * rng.uniform(0.0, 0.3, n), 0.0), 2)
    zone_idx = rng.integers(0, len(_ZONES), size=n)
    return pd.DataFrame(
        {
            "VendorID": rng.choice([1, 2], size=n),
            "tpep_pickup_datetime": pickup,
            "tpep_dropoff_datetime": pickup + pd.to_timedelta(duration, unit="m"),
            "passenger_count": rng.integers(1, 5, size=n),
            "trip_distance": miles,
            "RatecodeID": rng.choice([1, 2], size=n),
            "store_and_fwd_flag": "N",
            "PULocationID": [_ZONES[i][0] for i in zone_idx],
            "DOLocationID": [_ZONES[i][0] for i in rng.integers(0, len(_ZONES), size=n)],
            "payment_type": rng.choice([1, 2], size=n),
            "fare_amount": fare,
            "extra": 1.0,
            "mta_tax": 0.5,
            "tip_amount": tips,
            "tolls_amount": 0.0,
            "improvement_surcharge": 1.0,
            "total_amount": np.round(fare + tips + 2.5, 2),
            "congestion_surcharge": 2.5,
            "Airport_fee": np.where([_ZONES[i][1] in {"JFK Airport", "LaGuardia Airport"} for i in zone_idx], 1.75, 0.0),
            "cbd_congestion_fee": 0.75,
        }
    )


def build_hvfhv_fixture(rows: int = 400, seed: int = RANDOM_SEED + 1) -> pd.DataFrame:
    """Build a High-Volume-FHV-shaped frame (the TLC physical schema)."""
    rng = np.random.default_rng(seed)
    n = rows
    request = _pickups(rng, n)
    approach = rng.integers(1, 12, size=n)
    pickup = request + pd.to_timedelta(approach, unit="m")
    duration = rng.integers(60, 60 * 45, size=n)
    miles = np.round(rng.gamma(2.2, 1.9, size=n), 2)
    base = np.round(2.5 + 1.9 * miles + 0.32 * (duration / 60.0), 2)
    tips = np.round(np.where(rng.random(n) < 0.55, base * rng.uniform(0.0, 0.25, n), 0.0), 2)
    driver_pay = np.round((base + tips) * rng.uniform(0.72, 0.82, n), 2)
    zone_idx = rng.integers(0, len(_ZONES), size=n)
    return pd.DataFrame(
        {
            "hvfhs_license_num": rng.choice(["HV0003", "HV0005"], size=n),
            "dispatching_base_num": "B03404",
            "originating_base_num": "B03404",
            "request_datetime": request,
            "on_scene_datetime": request + pd.to_timedelta(approach - 1, unit="m"),
            "pickup_datetime": pickup,
            "dropoff_datetime": pickup + pd.to_timedelta(duration, unit="s"),
            "PULocationID": [_ZONES[i][0] for i in zone_idx],
            "DOLocationID": [_ZONES[i][0] for i in rng.integers(0, len(_ZONES), size=n)],
            "trip_miles": miles,
            "trip_time": duration,
            "base_passenger_fare": base,
            "tolls": 0.0,
            "bcf": np.round(base * 0.0285, 2),
            "sales_tax": np.round(base * 0.08875, 2),
            "congestion_surcharge": 2.5,
            "airport_fee": 0.0,
            "tips": tips,
            "driver_pay": driver_pay,
            "shared_request_flag": "N",
            "shared_match_flag": "N",
            "access_a_ride_flag": "N",
            "wav_request_flag": "N",
            "wav_match_flag": "N",
            "cbd_congestion_fee": 0.75,
        }
    )


def write_fixtures(rows: int = 400, out_dir: Path = CI_FIXTURE_DIR) -> list[Path]:
    """Write both fixtures to Parquet and return their paths."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for name, builder, pattern in (
        (SERVICE_YELLOW, build_yellow_fixture, "yellow_tripdata_CI-SYNTHETIC_FIXTURE_{year}-01.parquet"),
        (SERVICE_HVFHV, build_hvfhv_fixture, "fhvhv_tripdata_CI-SYNTHETIC_FIXTURE_{year}-01.parquet"),
    ):
        df = builder(rows)
        path = out_dir / pattern.format(year=2025)
        df.to_parquet(path, index=False)
        paths.append(path)
        log.info("ci fixture written", extra={"service": name, "rows": len(df), "path": path.name})
    return paths


def canonical_fixture(rows: int = 400) -> pd.DataFrame:
    """Return the fixture projected onto the canonical trip schema.

    This is what the unit tests consume: a small, fully in-memory canonical trip
    table with real dtypes, no DuckDB table scan and no network.
    """
    return pd.concat(
        [_canonical_yellow(build_yellow_fixture(rows)),
         _canonical_hvfhv(build_hvfhv_fixture(rows))],
        ignore_index=True,
    )


def _canonical_yellow(raw: pd.DataFrame) -> pd.DataFrame:
    """Mirror ``_YELLOW_PROJECTION`` in pure pandas."""
    out = pd.DataFrame(index=raw.index)
    out["service_type"] = SERVICE_YELLOW
    out["hvfhv_license_num"] = pd.NA
    out["platform"] = "Yellow Medallion"
    out["request_datetime"] = pd.NaT
    out["on_scene_datetime"] = pd.NaT
    out["pickup_datetime"] = pd.to_datetime(raw["tpep_pickup_datetime"])
    out["dropoff_datetime"] = pd.to_datetime(raw["tpep_dropoff_datetime"])
    out["pu_location_id"] = raw["PULocationID"].astype("int16")
    out["do_location_id"] = raw["DOLocationID"].astype("int16")
    out["trip_miles"] = raw["trip_distance"].astype("float64")
    out["trip_time_mins"] = (
        (out["dropoff_datetime"] - out["pickup_datetime"]).dt.total_seconds() / 60.0
    ).astype("float64")
    out["base_passenger_fare"] = raw["fare_amount"].astype("float64")
    out["tolls"] = raw["tolls_amount"].astype("float64")
    out["bcf"] = 0.0
    out["sales_tax"] = 0.0
    out["congestion_surcharge"] = raw["congestion_surcharge"].astype("float64")
    out["airport_fee"] = raw["Airport_fee"].astype("float64")
    out["tips"] = raw["tip_amount"].astype("float64")
    out["driver_pay"] = (raw["fare_amount"] + raw["extra"] + raw["tip_amount"]).astype("float64")
    out["cbd_congestion_fee"] = raw["cbd_congestion_fee"].astype("float64")
    out["total_amount"] = raw["total_amount"].astype("float64")
    for flag in ("shared_request_flag", "shared_match_flag", "wav_request_flag",
                 "wav_match_flag", "access_a_ride_flag"):
        out[flag] = pd.NA
    out["passenger_count"] = raw["passenger_count"].astype("Int64")
    out["payment_type"] = raw["payment_type"].astype("Int64")
    out["source_file"] = "yellow_tripdata_CI-SYNTHETIC_FIXTURE_2025-01.parquet"
    return out


def _canonical_hvfhv(raw: pd.DataFrame) -> pd.DataFrame:
    """Mirror ``_HVFHV_PROJECTION`` in pure pandas."""
    from src.config import HVFHV_LICENSE_MAP

    out = pd.DataFrame(index=raw.index)
    out["service_type"] = SERVICE_HVFHV
    out["hvfhv_license_num"] = raw["hvfhs_license_num"].astype("string")
    out["platform"] = (
        raw["hvfhs_license_num"].map(HVFHV_LICENSE_MAP).fillna(raw["hvfhs_license_num"])
    )
    out["request_datetime"] = pd.to_datetime(raw["request_datetime"])
    out["on_scene_datetime"] = pd.to_datetime(raw["on_scene_datetime"])
    out["pickup_datetime"] = pd.to_datetime(raw["pickup_datetime"])
    out["dropoff_datetime"] = pd.to_datetime(raw["dropoff_datetime"])
    out["pu_location_id"] = raw["PULocationID"].astype("int16")
    out["do_location_id"] = raw["DOLocationID"].astype("int16")
    out["trip_miles"] = raw["trip_miles"].astype("float64")
    out["trip_time_mins"] = (raw["trip_time"].astype("float64") / 60.0)
    out["base_passenger_fare"] = raw["base_passenger_fare"].astype("float64")
    out["tolls"] = raw["tolls"].astype("float64")
    out["bcf"] = raw["bcf"].astype("float64")
    out["sales_tax"] = raw["sales_tax"].astype("float64")
    out["congestion_surcharge"] = raw["congestion_surcharge"].astype("float64")
    out["airport_fee"] = raw["airport_fee"].astype("float64")
    out["tips"] = raw["tips"].astype("float64")
    out["driver_pay"] = raw["driver_pay"].astype("float64")
    out["cbd_congestion_fee"] = raw["cbd_congestion_fee"].astype("float64")
    out["total_amount"] = (
        raw["base_passenger_fare"]
        + raw["tolls"]
        + raw["bcf"]
        + raw["sales_tax"]
        + raw["congestion_surcharge"]
        + raw["airport_fee"]
        + raw["tips"]
        + raw["cbd_congestion_fee"]
    ).astype("float64")
    for flag in ("shared_request_flag", "shared_match_flag", "wav_request_flag",
                 "wav_match_flag", "access_a_ride_flag"):
        out[flag] = raw[flag].astype("string")
    out["passenger_count"] = pd.Series(pd.NA, index=raw.index, dtype="Int64")
    out["payment_type"] = pd.Series(pd.NA, index=raw.index, dtype="Int64")
    out["source_file"] = "fhvhv_tripdata_CI-SYNTHETIC_FIXTURE_2025-01.parquet"
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=400)
    parser.add_argument(
        "--synthetic-ci-test",
        action="store_true",
        help="Explicit acknowledgement that this is a CI fixture, not analytics input.",
    )
    args = parser.parse_args(argv)
    if not args.synthetic_ci_test:
        print("REFUSED: this generator is a CI fixture builder only.")
        print("Real analytics use: python -m src.real_data_downloader --scope sample")
        print("Pass --synthetic-ci-test to write fixtures to data/interim/ci_fixtures/.")
        return 2
    paths = write_fixtures(args.rows)
    for p in paths:
        print(f"wrote {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
