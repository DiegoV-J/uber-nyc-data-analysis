"""
weather_enrichment.py
=====================
Real historical weather for New York City, joined to trip demand.

Source: the **Open-Meteo Historical Weather Archive API** -- free, no key,
ERA5/ERA5-Land reanalysis, hourly resolution, 1940-to-present.

The reference point is Central Park (40.7829 N, -73.9654 W), the canonical
micro-climate station for Manhattan and the point used by the TLC in its own
surge analyses.

Outputs
-------
``data/raw/weather/open_meteo_central_park_<start>_<end>.parquet``
    Raw hourly observations, cached so re-runs never hit the network.
``data/processed/marts/weather_hourly.parquet``
    Analysis-ready table keyed on ``(weather_date, weather_hour)`` in
    ``America/New_York`` local time, matching the TLC timestamps.
``data/processed/marts/weather_impact.csv``
    Weather-regime elasticity summary (trips/hour, fare, surge proxy).

Why local time matters
----------------------
TLC trip timestamps are naive local New York times. Open-Meteo is asked for
``timezone=America/New_York`` so that joining on ``(date, hour)`` is exact and
DST transitions are handled by the API rather than by hand.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np
import pandas as pd
import requests

from src.config import (
    CENTRAL_PARK_LAT,
    CENTRAL_PARK_LON,
    MARTS_DIR,
    OPEN_METEO_ARCHIVE_URL,
    RAW_DIR,
)
from src.logging_utils import get_logger

log = get_logger(__name__)

WEATHER_RAW_DIR: Path = RAW_DIR / "weather"
WEATHER_RAW_DIR.mkdir(parents=True, exist_ok=True)

WEATHER_HOURLY_PATH: Path = MARTS_DIR / "weather_hourly.parquet"
WEATHER_IMPACT_PATH: Path = MARTS_DIR / "weather_impact.csv"

TIMEZONE = "America/New_York"

#: Hourly variables requested from the archive endpoint.
HOURLY_VARIABLES: tuple[str, ...] = (
    "temperature_2m",
    "apparent_temperature",
    "relative_humidity_2m",
    "precipitation",
    "rain",
    "snowfall",
    "snow_depth",
    "weather_code",
    "cloud_cover",
    "wind_speed_10m",
    "wind_gusts_10m",
)

#: WMO 4677 weather codes collapsed into analyst-friendly regimes.
WMO_REGIME: dict[int, str] = {
    0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Dense drizzle",
    56: "Freezing drizzle", 57: "Dense freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Heavy freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Light showers", 81: "Showers", 82: "Violent showers",
    85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Severe thunderstorm",
}


class WeatherAPIError(RuntimeError):
    """Raised when Open-Meteo cannot be reached or returns an error payload."""


@dataclass
class WeatherFetchResult:
    frame: pd.DataFrame
    path: Path
    from_cache: bool
    hours: int


# ---------------------------------------------------------------------------
# Acquisition
# ---------------------------------------------------------------------------


def _cache_path(start: date, end: date) -> Path:
    return WEATHER_RAW_DIR / f"open_meteo_central_park_{start.isoformat()}_{end.isoformat()}.parquet"


def fetch_open_meteo(
    start: date,
    end: date,
    *,
    latitude: float = CENTRAL_PARK_LAT,
    longitude: float = CENTRAL_PARK_LON,
    use_cache: bool = True,
    retries: int = 4,
) -> WeatherFetchResult:
    """Download hourly weather for ``[start, end]`` (inclusive) and cache it."""
    cache = _cache_path(start, end)
    if use_cache and cache.exists():
        frame = pd.read_parquet(cache)
        log.info("weather loaded from cache", extra={"path": str(cache), "hours": len(frame)})
        return WeatherFetchResult(frame=frame, path=cache, from_cache=True, hours=len(frame))

    params: dict[str, Any] = {
        "latitude": latitude,
        "longitude": longitude,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "hourly": ",".join(HOURLY_VARIABLES),
        "timezone": TIMEZONE,
        "wind_speed_unit": "mph",
        "temperature_unit": "celsius",
        "precipitation_unit": "mm",
    }

    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            log.info(
                "querying Open-Meteo archive",
                extra={"start": start.isoformat(), "end": end.isoformat(), "attempt": attempt},
            )
            response = requests.get(
                OPEN_METEO_ARCHIVE_URL,
                params=params,
                timeout=(30, 180),
                headers={"User-Agent": "nyc-tlc-analytics/2.0 (data engineering)"},
            )
            response.raise_for_status()
            payload = response.json()
            if "hourly" not in payload:
                raise WeatherAPIError(f"Unexpected payload keys: {list(payload)}")
            break
        except Exception as exc:  # noqa: BLE001 - retried below
            last_exc = exc
            sleep_for = 2.0 ** attempt
            log.warning(
                "Open-Meteo attempt failed",
                extra={"attempt": attempt, "err": str(exc)[:160], "retry_in_s": sleep_for},
            )
            time.sleep(sleep_for)
    else:
        raise WeatherAPIError(f"Open-Meteo failed after {retries} attempts: {last_exc}")

    hourly = payload["hourly"]
    frame = pd.DataFrame({"timestamp_local": pd.to_datetime(hourly["time"])})
    for var in HOURLY_VARIABLES:
        frame[var] = pd.to_numeric(pd.Series(hourly.get(var, [np.nan] * len(frame))), errors="coerce")
    frame["latitude"] = float(payload.get("latitude", latitude))
    frame["longitude"] = float(payload.get("longitude", longitude))
    frame["source"] = "open-meteo-archive-era5"
    frame["fetched_at"] = datetime.now().isoformat(timespec="seconds")

    cache.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(cache, index=False)
    log.info(
        "weather downloaded",
        extra={"hours": len(frame), "path": str(cache), "mb": round(cache.stat().st_size / 1048576, 2)},
    )
    return WeatherFetchResult(frame=frame, path=cache, from_cache=False, hours=len(frame))


def fetch_for_months(year: int, months: Iterable[int]) -> WeatherFetchResult:
    """Fetch weather covering the full span of the requested TLC months."""
    months = sorted(set(int(m) for m in months))
    if not months:
        raise ValueError("At least one month is required")
    start = date(year, months[0], 1)
    last = months[-1]
    end = date(year + (last == 12), 1, 1) - timedelta(days=1) if last == 12 else (
        date(year, last + 1, 1) - timedelta(days=1)
    )
    return fetch_open_meteo(start, end)


# ---------------------------------------------------------------------------
# Transformation
# ---------------------------------------------------------------------------


def enrich_weather(frame: pd.DataFrame) -> pd.DataFrame:
    """Add analytical weather features and the join keys used by the pipeline."""
    df = frame.copy()
    ts = pd.to_datetime(df["timestamp_local"])
    df["weather_date"] = ts.dt.date
    df["weather_hour"] = ts.dt.hour.astype("int16")
    df["weather_dow"] = ts.dt.dayofweek.astype("int8")

    # Binary / regime flags used by every downstream elasticity cut.
    df["is_precipitating"] = (df["precipitation"].fillna(0) > 0.0).astype("int8")
    df["is_raining"] = (df["rain"].fillna(0) > 0.0).astype("int8")
    df["is_snowing"] = (df["snowfall"].fillna(0) > 0.0).astype("int8")
    df["is_heavy_rain"] = (df["precipitation"].fillna(0) >= 2.5).astype("int8")
    df["is_freezing"] = (df["temperature_2m"].fillna(99) <= 0.0).astype("int8")
    df["is_high_wind"] = (df["wind_speed_10m"].fillna(0) >= 20.0).astype("int8")
    df["is_adverse"] = (
        (df["is_precipitating"] == 1) | (df["is_freezing"] == 1) | (df["is_high_wind"] == 1)
    ).astype("int8")

    df["weather_regime"] = (
        df["weather_code"].round().astype("Int64").map(WMO_REGIME).fillna("Unknown")
    )
    df["weather_severity"] = (
        df["precipitation"].fillna(0) / 2.5
        + df["snowfall"].fillna(0) / 2.5
        + df["wind_speed_10m"].fillna(0) / 30.0
    ).round(3)
    return df


def build_weather_hourly(
    start: date,
    end: date,
    out_path: Path = WEATHER_HOURLY_PATH,
) -> pd.DataFrame:
    """Fetch + enrich + persist the canonical hourly weather mart."""
    result = fetch_open_meteo(start, end)
    enriched = enrich_weather(result.frame)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    enriched.to_parquet(out_path, index=False)
    log.info("weather mart written", extra={"path": str(out_path), "rows": len(enriched)})
    return enriched


# ---------------------------------------------------------------------------
# Elasticity analysis
# ---------------------------------------------------------------------------


def _ols_with_fixed_effects(
    y: np.ndarray,
    x: np.ndarray,
    hour_of_week: np.ndarray,
) -> tuple[float, float, float]:
    """Estimate ``log(y) = a + b*x + FE(hour_of_week)`` by within transformation.

    Demeaning ``y`` and ``x`` inside each hour-of-week cell absorbs the 168
    seasonal/traffic fixed effects exactly (Frisch-Waugh-Lovell), which is what
    isolates the weather effect from the simple fact that it rains more at
    night.

    Returns
    -------
    (coefficient, std_error, r_squared)
    """
    y = np.asarray(y, dtype=float)
    x = np.asarray(x, dtype=float)
    groups = pd.factorize(hour_of_week)[0]

    n = len(y)
    y_mean = np.bincount(groups, weights=y, minlength=groups.max() + 1) / np.bincount(
        groups, minlength=groups.max() + 1
    )
    x_mean = np.bincount(groups, weights=x, minlength=groups.max() + 1) / np.bincount(
        groups, minlength=groups.max() + 1
    )
    y_t = y - y_mean[groups]
    x_t = x - x_mean[groups]

    denom = float(np.dot(x_t, x_t))
    if denom <= 1e-12:
        return float("nan"), float("nan"), float("nan")
    beta = float(np.dot(x_t, y_t) / denom)

    resid = y_t - beta * x_t
    dof = max(n - (groups.max() + 1) - 1, 1)
    sigma2 = float(np.dot(resid, resid) / dof)
    se = float(np.sqrt(sigma2 / denom))
    ss_tot = float(np.dot(y_t, y_t))
    r2 = 1.0 - float(np.dot(resid, resid)) / ss_tot if ss_tot > 0 else float("nan")
    return beta, se, r2


def compute_weather_impact(hourly_demand: pd.DataFrame) -> pd.DataFrame:
    """Quantify demand and fare response to precipitation.

    Parameters
    ----------
    hourly_demand : DataFrame
        Must contain ``pickup_date`` (or ``weather_date``), ``pickup_hour``,
        ``trips`` and optionally ``avg_fare`` / ``avg_revenue_per_min``.

    Returns
    -------
    DataFrame with one row per weather regime plus an elasticity block.
    """
    if WEATHER_HOURLY_PATH.exists():
        weather = pd.read_parquet(WEATHER_HOURLY_PATH)
    else:
        raise FileNotFoundError(
            "weather_hourly.parquet missing; run build_weather_hourly() first"
        )

    demand = hourly_demand.copy()
    date_col = "pickup_date" if "pickup_date" in demand.columns else "weather_date"
    demand[date_col] = pd.to_datetime(demand[date_col]).dt.date
    hour_col = "pickup_hour" if "pickup_hour" in demand.columns else "weather_hour"

    keys = weather[
        [
            "weather_date",
            "weather_hour",
            "precipitation",
            "snowfall",
            "temperature_2m",
            "wind_speed_10m",
            "is_precipitating",
            "is_adverse",
            "weather_regime",
            "weather_severity",
        ]
    ]
    merged = demand.merge(
        keys,
        left_on=[date_col, hour_col],
        right_on=["weather_date", "weather_hour"],
        how="left",
    )

    # City-wide hourly aggregate for the regression.
    if "avg_fare" in merged.columns:
        merged["fare_weighted"] = merged["avg_fare"] * merged["trips"]
    elif "weighted_fare" in merged.columns:
        merged["fare_weighted"] = merged["weighted_fare"]

    agg_spec: dict[str, tuple[str, str]] = {"trips": ("trips", "sum")}
    if "fare_weighted" in merged.columns:
        agg_spec["fare_revenue"] = ("fare_weighted", "sum")
    city = merged.groupby(["weather_date", "weather_hour"], as_index=False).agg(**agg_spec)
    city["is_rideable"] = city["trips"] > 0
    city = city[city["is_rideable"]].copy()

    meta = keys.drop_duplicates(subset=["weather_date", "weather_hour"])
    city = city.merge(meta, on=["weather_date", "weather_hour"], how="left")
    city["log_trips"] = np.log(city["trips"].clip(lower=1))

    ts = pd.to_datetime(city["weather_date"]) + pd.to_timedelta(city["weather_hour"], unit="h")
    city["hour_of_week"] = (ts.dt.dayofweek * 24 + ts.dt.hour).to_numpy()

    beta, se, r2 = _ols_with_fixed_effects(
        city["log_trips"].to_numpy(),
        city["precipitation"].fillna(0).to_numpy(),
        city["hour_of_week"].to_numpy(),
    )

    # Second elasticity: does precipitation move the *price* (surge proxy)?
    fare_beta = fare_se = fare_r2 = float("nan")
    if "fare_revenue" in city.columns:
        city["avg_fare"] = city["fare_revenue"] / city["trips"].clip(lower=1)
        city = city[city["avg_fare"] > 0]
        if len(city) > 100:
            fare_beta, fare_se, fare_r2 = _ols_with_fixed_effects(
                np.log(city["avg_fare"].to_numpy()),
                city["precipitation"].fillna(0).to_numpy(),
                city["hour_of_week"].to_numpy(),
            )

    elasticity = {
        "elasticity_log_trips_per_mm": round(beta * 100, 3),  # % change per mm/h
        "std_error": round(se * 100, 3),
        "r_squared_within": round(r2, 4),
        "fare_elasticity_pct_per_mm": round(fare_beta * 100, 4) if np.isfinite(fare_beta) else None,
        "fare_std_error": round(fare_se * 100, 4) if np.isfinite(fare_se) else None,
        "fare_r_squared_within": round(fare_r2, 4) if np.isfinite(fare_r2) else None,
        "observations": int(len(city)),
        "interpretation": (
            "Percentage change in city-wide hourly trips / average fare for each "
            "additional millimetre of hourly precipitation, net of 168 hour-of-week "
            "fixed effects (Frisch-Waugh-Lovell within transformation)."
        ),
    }

    # Fare / surge response by regime.
    regime_rows: list[dict[str, Any]] = []
    for regime, grp in merged.groupby("weather_regime", dropna=False):
        trips = float(grp["trips"].sum())
        row: dict[str, Any] = {
            "weather_regime": regime,
            "hourly_observations": int(len(grp)),
            "trips": int(round(trips)),
            "share_of_trips": None,
            "avg_precipitation_mm": round(float(grp["precipitation"].fillna(0).mean()), 4),
            "avg_temperature_c": round(float(grp["temperature_2m"].mean()), 2),
        }
        if "fare_revenue" in grp.columns:
            row["avg_fare_usd"] = round(float(grp["fare_revenue"].sum() / max(trips, 1)), 4)
        regime_rows.append(row)

    impact = pd.DataFrame(regime_rows)
    total_trips = impact["trips"].sum()
    impact["share_of_trips"] = (impact["trips"] / max(total_trips, 1)).round(6)
    impact = impact.sort_values("trips", ascending=False).reset_index(drop=True)

    impact.attrs["elasticity"] = elasticity
    WEATHER_IMPACT_PATH.parent.mkdir(parents=True, exist_ok=True)
    impact.to_csv(WEATHER_IMPACT_PATH, index=False)
    elasticity_path = WEATHER_IMPACT_PATH.with_suffix(".json")
    elasticity_path.write_text(json.dumps(elasticity, indent=2), encoding="utf-8")
    log.info(
        "weather impact computed",
        extra={
            "elasticity_pct_per_mm": elasticity["elasticity_log_trips_per_mm"],
            "r2": elasticity["r_squared_within"],
            "regimes": len(impact),
        },
    )
    return impact


def weather_regime_summary() -> dict[str, float]:
    """Headline weather KPIs for the executive report."""
    if not WEATHER_HOURLY_PATH.exists():
        return {}
    weather = pd.read_parquet(WEATHER_HOURLY_PATH)
    return {
        "hours_observed": float(len(weather)),
        "hours_precipitating": float(weather["is_precipitating"].sum()),
        "pct_hours_precipitating": round(100 * float(weather["is_precipitating"].mean()), 2),
        "hours_snowing": float(weather["is_snowing"].sum()),
        "hours_adverse": float(weather["is_adverse"].sum()),
        "pct_hours_adverse": round(100 * float(weather["is_adverse"].mean()), 2),
        "mean_temperature_c": round(float(weather["temperature_2m"].mean()), 2),
        "min_temperature_c": round(float(weather["temperature_2m"].min()), 2),
        "max_temperature_c": round(float(weather["temperature_2m"].max()), 2),
        "total_precipitation_mm": round(float(weather["precipitation"].sum()), 1),
        "total_snowfall_cm": round(float(weather["snowfall"].sum()), 1),
        "mean_wind_mph": round(float(weather["wind_speed_10m"].mean()), 2),
    }


if __name__ == "__main__":  # pragma: no cover - manual utility
    from src.config import DEFAULT_MONTHS, DEFAULT_YEAR

    result = fetch_for_months(DEFAULT_YEAR, DEFAULT_MONTHS)
    enriched = enrich_weather(result.frame)
    enriched.to_parquet(WEATHER_HOURLY_PATH, index=False)
    print(enriched.head(12).to_string(index=False))
    print(f"\nrows={len(enriched)} -> {WEATHER_HOURLY_PATH}")
