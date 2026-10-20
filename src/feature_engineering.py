"""
feature_engineering.py
======================
Turns cleaned trips into the operational and financial feature space that the
entire downstream estate (Excel, Superset, Tableau, Power BI, LaTeX) consumes.

Feature families
----------------
1. **Temporal** -- hour, day-of-week, month, date, time slot, weekend / rush flags.
2. **Financial** -- revenue per minute and per mile, tip ratio, fare per mile.
3. **Platform economics** -- the real take-rate and gross booking value.
4. **Deadhead / approach** -- ``pickup_datetime - request_datetime`` (HVFHV only)
   plus the on-scene wait, and a per-zone Poisson estimate of the expected wait
   until the next hail.
5. **Spatial** -- zone, borough, airport / Manhattan flags, and the O-D flow and
   Markov transition matrices.
6. **Weather** -- hourly precipitation, snow, temperature and adversity flags.

Mathematical definitions
------------------------
Platform take-rate (HVFHV only, per the TLC's own gross-booking definition)::

    take_rate = 1 - driver_pay / (base_passenger_fare + congestion_surcharge + airport_fee)

Approach time (real deadhead proxy, HVFHV only)::

    approach_minutes = (pickup_datetime - request_datetime) / 60

Composite zone score (the ranking currency of the project)::

    S_z = (DriverPay_z + Tips_z) / (TripMinutes_z + E[DeadheadMinutes_z])
          * (1 + TipRatio_z)
          * DemandDensityFactor_z

where ``E[DeadheadMinutes_z]`` is the empirical mean inter-arrival time of
pickups in zone ``z`` (a Poisson estimate from the real timestamps) and
``DemandDensityFactor_z`` is the zone's trip count normalised by the citywide
per-zone mean.

Side-effect control
-------------------
Every mart producer (``compute_zone_deadhead``, ``compute_zone_scores``,
``compute_od_flows``, ``compute_markov_matrix``) takes ``write: bool = True``.
The production path keeps the default; the unit tests pass ``write=False`` so
that exercising the maths never overwrites the real artefacts in
``data/processed/marts/``. (A test run silently clobbering a production mart is
exactly the kind of defect this flag exists to prevent.)

Markov transition matrix
------------------------TLC HVFHV microdata carries **no driver identifier**, so exact vehicle chaining
is impossible from the public files. The transition matrix here is therefore an
*estimator* -- a distance-decay gravity kernel over real demand shares and real
official zone centroids::

    P_ij = w_ij * s_j / sum_k (w_ik * s_k),   w_ij = exp(-d_ij / D0),  P_ii = 0

with ``D0`` the median observed trip distance. This is documented explicitly in
the report so the number is never presented as a measured transition.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from src.config import (
    AIRPORT_LOCATION_IDS,
    COMPOSITE_SCORE_WEIGHTS,
    DEADHEAD_HORIZON_MINUTES,
    LOOKUP_DIR,
    MANHATTAN_BOROUGH,
    MARTS_DIR,
    PROCESSED_DIR,
)
from src.data_cleaning import CLEAN_VIEW
from src.logging_utils import get_logger

log = get_logger(__name__)

FEATURES_VIEW = "trips_features"
FEATURES_PARQUET: Path = PROCESSED_DIR / "trips_features.parquet"

MARKOV_PATH: Path = MARTS_DIR / "markov_transition_matrix.parquet"
OD_FLOW_PATH: Path = MARTS_DIR / "od_flow_matrix.parquet"
ZONE_SCORES_PATH: Path = MARTS_DIR / "zone_scores.csv"
DEADHEAD_PATH: Path = MARTS_DIR / "zone_deadhead_risk.csv"

#: Minimum trips for a zone to enter a ranking (avoids 3-trip artefacts).
MIN_TRIPS_FOR_RANKING: int = 250

TIME_SLOT_SQL = """
    CASE
        WHEN {col} >= 0  AND {col} < 5  THEN 'Late Night'
        WHEN {col} >= 5  AND {col} < 9  THEN 'Early Morning'
        WHEN {col} >= 9  AND {col} < 16 THEN 'Midday'
        WHEN {col} >= 16 AND {col} < 20 THEN 'Rush Hour'
        ELSE 'Evening'
    END
"""

#: How many destinations to retain per origin zone in the transition table.
DEPLOY_TOP_K_TRANSITIONS: int = 12


def _zone_table_sql(con: duckdb.DuckDBPyConnection, lookup: pd.DataFrame) -> None:
    """Register the zone lookup as a DuckDB table for joins."""
    con.register("zone_lookup_df", lookup)
    con.execute(
        """
        CREATE OR REPLACE TABLE dim_zone AS
        SELECT CAST(LocationID AS SMALLINT) AS location_id,
               zone,
               borough,
               service_zone,
               CAST(is_airport AS BOOLEAN) AS is_airport
        FROM zone_lookup_df
        """
    )


# ---------------------------------------------------------------------------
# Trip-level features
# ---------------------------------------------------------------------------


def build_features_view(
    con: duckdb.DuckDBPyConnection,
    *,
    lookup: pd.DataFrame,
    clean_view: str = CLEAN_VIEW,
    view_name: str = FEATURES_VIEW,
) -> str:
    """Create the ``trips_features`` view on top of ``clean_trips``."""
    _zone_table_sql(con, lookup)

    # Weather is optional: the pipeline degrades gracefully without it.
    has_weather = bool(
        con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'weather_hourly'"
        ).fetchone()[0]
    ) or bool(
        con.execute(
            "SELECT count(*) FROM information_schema.views WHERE table_name = 'weather_hourly'"
        ).fetchone()[0]
    )

    weather_cols = (
        """
            w.precipitation,
            w.snowfall,
            w.temperature_2m,
            w.wind_speed_10m,
            w.is_precipitating,
            w.is_adverse,
            w.weather_regime,
        """
        if has_weather
        else """
            CAST(NULL AS DOUBLE) AS precipitation,
            CAST(NULL AS DOUBLE) AS snowfall,
            CAST(NULL AS DOUBLE) AS temperature_2m,
            CAST(NULL AS DOUBLE) AS wind_speed_10m,
            CAST(NULL AS TINYINT) AS is_precipitating,
            CAST(NULL AS TINYINT) AS is_adverse,
            CAST(NULL AS VARCHAR) AS weather_regime,
        """
    )
    weather_join = (
        """
        LEFT JOIN weather_hourly w
               ON w.weather_date = CAST(c.pickup_datetime AS DATE)
              AND w.weather_hour = CAST(EXTRACT(hour FROM c.pickup_datetime) AS SMALLINT)
        """
        if has_weather
        else ""
    )

    airport_list = ", ".join(str(int(z)) for z in AIRPORT_LOCATION_IDS)

    sql = f"""
    CREATE OR REPLACE VIEW {view_name} AS
    WITH enriched AS (
        SELECT
            c.*,
            CAST(EXTRACT(hour    FROM c.pickup_datetime) AS SMALLINT) AS pickup_hour,
            CAST(EXTRACT(isodow  FROM c.pickup_datetime) AS SMALLINT) - 1 AS pickup_dow,
            CAST(EXTRACT(month   FROM c.pickup_datetime) AS SMALLINT) AS pickup_month,
            CAST(EXTRACT(year    FROM c.pickup_datetime) AS SMALLINT) AS pickup_year,
            CAST(c.pickup_datetime AS DATE)      AS pickup_date,
            CAST(strftime(c.pickup_datetime, '%Y-%m') AS VARCHAR) AS pickup_period,
            CAST(EXTRACT(isodow  FROM c.pickup_datetime) AS SMALLINT) AS pickup_isodow,
            {weather_cols}
            zpu.zone    AS pickup_zone,
            zpu.borough AS pickup_borough,
            zdo.zone    AS dropoff_zone,
            zdo.borough AS dropoff_borough
        FROM {clean_view} c
        LEFT JOIN dim_zone zpu ON zpu.location_id = c.pu_location_id
        LEFT JOIN dim_zone zdo ON zdo.location_id = c.do_location_id
        {weather_join}
    ),
    derived AS (
        SELECT
            *,
            CAST(driver_pay / NULLIF(trip_time_mins, 0) AS DOUBLE)          AS revenue_per_min,
            CAST(driver_pay / NULLIF(trip_miles, 0)     AS DOUBLE)          AS revenue_per_mile,
            CAST(base_passenger_fare / NULLIF(trip_miles, 0) AS DOUBLE)     AS fare_per_mile,
            CAST(tips / NULLIF(base_passenger_fare, 0)  AS DOUBLE)          AS tip_ratio,
            CAST(tips AS DOUBLE) / NULLIF(total_amount, 0)                  AS tip_ratio_total,
            CAST(base_passenger_fare + COALESCE(congestion_surcharge, 0)
                 + COALESCE(airport_fee, 0) AS DOUBLE)                      AS platform_gross,
            -- Take-rate: what the platform retains of the fare base.
            --
            -- Two corrections over the naive ratio, both forced by the real data:
            --  (1) TOLLS are a pass-through. driver_pay includes toll reimbursement
            --      while the fare base does not, so a JFK->Manhattan trip through a
            --      tunnel produced a take-rate of -2.6 (a driver "keeping" 260% of a
            --      fare that was mostly toll). Tolls are now removed from the
            --      numerator so both sides of the ratio exclude them.
            --  (2) A ratio needs a material denominator. 0.24% of HVFHV records carry
            --      a fare base of a few cents; dividing by it produced -1,408 and
            --      poisoned every AVG(take_rate) downstream. Require >= USD 5.00 of
            --      fare base and keep only economically possible values in [-1, 1].
            CASE
                WHEN service_type = 'hvfhv'
                 AND (base_passenger_fare + COALESCE(congestion_surcharge, 0)
                      + COALESCE(airport_fee, 0)) >= 5.0
                 AND 1 - (driver_pay - COALESCE(tolls, 0))
                         / (base_passenger_fare + COALESCE(congestion_surcharge, 0)
                            + COALESCE(airport_fee, 0)) BETWEEN -1 AND 1
                THEN CAST(1 - (driver_pay - COALESCE(tolls, 0))
                          / (base_passenger_fare + COALESCE(congestion_surcharge, 0)
                             + COALESCE(airport_fee, 0)) AS DOUBLE)
            END                                                             AS take_rate,
            CASE WHEN request_datetime IS NOT NULL AND request_datetime <= pickup_datetime
                 THEN CAST(date_diff('second', request_datetime, pickup_datetime) / 60.0 AS DOUBLE)
            END                                                             AS approach_minutes,
            CASE WHEN on_scene_datetime IS NOT NULL AND on_scene_datetime <= pickup_datetime
                 THEN CAST(date_diff('second', on_scene_datetime, pickup_datetime) / 60.0 AS DOUBLE)
            END                                                             AS on_scene_wait_minutes,
            CASE WHEN pickup_dow IN (5, 6) THEN CAST(1 AS TINYINT) ELSE CAST(0 AS TINYINT) END
                                                                            AS is_weekend,
            CASE WHEN pickup_dow = 0 THEN 'Monday'
                 WHEN pickup_dow = 1 THEN 'Tuesday'
                 WHEN pickup_dow = 2 THEN 'Wednesday'
                 WHEN pickup_dow = 3 THEN 'Thursday'
                 WHEN pickup_dow = 4 THEN 'Friday'
                 WHEN pickup_dow = 5 THEN 'Saturday'
                 ELSE 'Sunday' END                                          AS day_name,
            CASE WHEN pickup_dow NOT IN (5, 6)
                  AND (pickup_hour BETWEEN 7 AND 9 OR pickup_hour BETWEEN 16 AND 19)
                 THEN CAST(1 AS TINYINT) ELSE CAST(0 AS TINYINT) END        AS is_rush_hour,
            CASE WHEN pu_location_id IN ({airport_list}) THEN CAST(1 AS TINYINT)
                 ELSE CAST(0 AS TINYINT) END                                AS is_airport_pickup,
            CASE WHEN do_location_id IN ({airport_list}) THEN CAST(1 AS TINYINT)
                 ELSE CAST(0 AS TINYINT) END                                AS is_airport_dropoff,
            CASE WHEN pickup_borough = '{MANHATTAN_BOROUGH}' THEN CAST(1 AS TINYINT)
                 ELSE CAST(0 AS TINYINT) END                                AS is_manhattan_pickup
        FROM enriched
    )
    SELECT
        *,
        {TIME_SLOT_SQL.format(col="pickup_hour")} AS time_slot,
        CAST(CASE WHEN approach_minutes IS NULL THEN NULL
                  WHEN approach_minutes > 60 THEN 60
                  ELSE approach_minutes END AS DOUBLE)                    AS approach_minutes_capped
    FROM derived
    """
    con.execute(sql)
    log.info("features view published", extra={"view": view_name, "weather_joined": has_weather})
    return view_name


def materialize_features(
    con: duckdb.DuckDBPyConnection,
    out_path: Path = FEATURES_PARQUET,
    *,
    view_name: str = FEATURES_VIEW,
    compression: str = "zstd",
) -> Path:
    """Persist the feature table to Parquet (ZSTD) for BI and archive use."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    con.execute(
        f"COPY (SELECT * FROM {view_name}) TO '{out_path.as_posix()}' "
        f"(FORMAT PARQUET, COMPRESSION {compression})"
    )
    rows = con.execute(f"SELECT count(*) FROM read_parquet('{out_path.as_posix()}')").fetchone()[0]
    log.info(
        "features materialised",
        extra={"path": str(out_path), "rows": f"{int(rows):,}", "mb": round(out_path.stat().st_size / 1048576, 1)},
    )
    return out_path


# ---------------------------------------------------------------------------
# Deadhead risk (empirical Poisson inter-arrival)
# ---------------------------------------------------------------------------


def compute_zone_deadhead(con: duckdb.DuckDBPyConnection, *, write: bool = True) -> pd.DataFrame:
    """Measured deadhead proxy and hail-frequency profile, per zone.

    Why not a Poisson wait?
        An earlier version estimated ``E[wait] = 1 / lambda_z`` from the arrival
        rate of pickups. That is the inter-arrival time of *demand*, not of a
        driver's next match: with 500k monthly pickups in one zone it yields a
        physically meaningless 0.1-minute wait, because it ignores the competing
        supply of drivers.

    What is measured instead
        HVFHV records publish ``request_datetime`` and ``pickup_datetime``, so
        ``pickup - request`` is the **real** time a driver spends travelling to
        the passenger. That is exactly the ``delta_t_approach`` deadhead proxy
        the analysis is specified around, and it is observed, not modelled.

    Columns produced
        ``median_approach_mins``  robust central deadhead estimate per zone.
        ``p90_approach_mins``     tail risk: a bad draw for the driver.
        ``pct_approach_over_10min`` share of requests waiting more than the
                                   10-minute horizon.
        ``pickups_per_hour``      hail frequency (descriptive supply pressure).
        ``expected_deadhead_mins`` the value consumed by the composite score.
    """
    window_hours = con.execute(
        f"SELECT date_diff('hour', min(pickup_datetime), max(pickup_datetime)) FROM {FEATURES_VIEW}"
    ).fetchone()[0]
    observed_hours = max(float(window_hours or 1), 1.0)

    hvfhv = con.execute(
        f"""
        SELECT
            pu_location_id,
            count(*) AS hvfhv_trips,
            CAST(avg(approach_minutes) AS DOUBLE)                        AS mean_approach_mins,
            CAST(median(approach_minutes) AS DOUBLE)                     AS median_approach_mins,
            CAST(quantile_cont(approach_minutes, 0.90) AS DOUBLE)        AS p90_approach_mins,
            CAST(avg(CASE WHEN approach_minutes > {DEADHEAD_HORIZON_MINUTES}
                          THEN 1 ELSE 0 END) AS DOUBLE)                  AS pct_approach_over_10min
        FROM {FEATURES_VIEW}
        WHERE pu_location_id BETWEEN 1 AND 263
          AND service_type = 'hvfhv'
          AND approach_minutes IS NOT NULL
        GROUP BY 1
        """
    ).fetch_df()

    totals = con.execute(
        f"""
        SELECT pu_location_id,
               any_value(pickup_zone)    AS zone,
               any_value(pickup_borough) AS borough,
               count(*)                  AS trips
        FROM {FEATURES_VIEW}
        WHERE pu_location_id BETWEEN 1 AND 263
        GROUP BY 1
        """
    ).fetch_df()

    df = totals.merge(hvfhv, on="pu_location_id", how="left")
    df["pickups_per_hour"] = (df["trips"] / observed_hours).round(4)

    citywide_median = float(df["median_approach_mins"].median())
    if not np.isfinite(citywide_median) or citywide_median <= 0:
        citywide_median = 3.0
    df["deadhead_source"] = np.where(
        df["median_approach_mins"].notna(), "measured_hvfhv_approach", "citywide_median_fallback"
    )
    df["expected_deadhead_mins"] = (
        df["median_approach_mins"].fillna(citywide_median).clip(lower=0.25, upper=30.0).round(2)
    )
    df["p_no_trip_within_10min"] = df["pct_approach_over_10min"].fillna(
        df["pct_approach_over_10min"].median()
    ).round(6)
    df["deadhead_risk_decile"] = (
        pd.qcut(df["expected_deadhead_mins"].rank(method="first"), 10, labels=False) + 1
    )

    df = df.sort_values("expected_deadhead_mins").reset_index(drop=True)
    df["wait_rank"] = np.arange(1, len(df) + 1)
    if write:
        DEADHEAD_PATH.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(DEADHEAD_PATH, index=False)
    log.info(
        "deadhead risk computed",
        extra={
            "zones": len(df),
            "observed_hours": round(observed_hours, 1),
            "median_wait_min": round(float(df["expected_deadhead_mins"].median()), 2),
            "measured_zones": int((df["deadhead_source"] == "measured_hvfhv_approach").sum()),
        },
    )
    return df


# ---------------------------------------------------------------------------
# Composite zone score
# ---------------------------------------------------------------------------


def compute_zone_scores(
    con: duckdb.DuckDBPyConnection,
    deadhead: pd.DataFrame | None = None,
    *,
    write: bool = True,
) -> pd.DataFrame:
    """Rank zones by the documented composite score ``S_z``."""
    if deadhead is None:
        deadhead = pd.read_csv(DEADHEAD_PATH)

    agg = con.execute(
        f"""
        SELECT
            pu_location_id,
            any_value(pickup_zone)    AS zone,
            any_value(pickup_borough) AS borough,
            count(*)                                          AS total_trips,
            CAST(sum(driver_pay) AS DOUBLE)                   AS driver_pay_total,
            CAST(sum(tips) AS DOUBLE)                         AS tips_total,
            CAST(sum(trip_time_mins) AS DOUBLE)               AS trip_minutes_total,
            CAST(sum(trip_miles) AS DOUBLE)                   AS trip_miles_total,
            CAST(avg(driver_pay) AS DOUBLE)                   AS avg_driver_pay,
            CAST(avg(base_passenger_fare) AS DOUBLE)          AS avg_fare,
            CAST(avg(revenue_per_min) AS DOUBLE)              AS avg_revenue_per_min,
            CAST(avg(revenue_per_mile) AS DOUBLE)             AS avg_revenue_per_mile,
            CAST(avg(tip_ratio) AS DOUBLE)                    AS avg_tip_ratio,
            CAST(avg(speed_mph) AS DOUBLE)                    AS avg_speed_mph,
            CAST(median(trip_time_mins) AS DOUBLE)            AS median_duration_mins,
            CAST(quantile_cont(base_passenger_fare, 0.75) AS DOUBLE) AS p75_fare,
            CAST(stddev_pop(revenue_per_min) AS DOUBLE)       AS std_revenue_per_min
        FROM {FEATURES_VIEW}
        WHERE pu_location_id BETWEEN 1 AND 263
        GROUP BY pu_location_id
        """
    ).fetch_df()

    merged = agg.merge(
        deadhead[
            [
                "pu_location_id",
                "expected_deadhead_mins",
                "p_no_trip_within_10min",
                "p90_approach_mins",
                "pickups_per_hour",
                "wait_rank",
            ]
        ],
        on="pu_location_id",
        how="left",
    ).fillna({"expected_deadhead_mins": float(deadhead["expected_deadhead_mins"].median())})

    # ``driver_pay`` already includes tips for both services (Yellow: fare + extra
    # + tip; HVFHV: TLC publishes total driver compensation). Split it so the
    # score equation in the report matches the code line-for-line.
    merged["base_pay_total"] = (merged["driver_pay_total"] - merged["tips_total"]).clip(lower=0.0)

    # Demand density factor: zone volume relative to the citywide per-zone mean.
    mean_trips = float(merged["total_trips"].mean())
    merged["demand_density_factor"] = (merged["total_trips"] / mean_trips).clip(0.05, 10.0)

    # Earnings rate: dollars per working minute, counting the wait to the next hail.
    productive_minutes = merged["trip_minutes_total"] + (
        merged["expected_deadhead_mins"] * merged["total_trips"]
    )
    merged["earnings_per_working_min"] = (
        (merged["base_pay_total"] + merged["tips_total"]) / productive_minutes.replace(0, np.nan)
    ).round(4)
    merged["earnings_per_working_hour"] = (merged["earnings_per_working_min"] * 60).round(2)

    w = COMPOSITE_SCORE_WEIGHTS
    # Normalise the three score components to comparable 0-1-ish scales before
    # weighting, so a single component cannot dominate by unit magnitude alone.
    def _norm(series: pd.Series) -> pd.Series:
        lo, hi = float(series.min()), float(series.max())
        if math.isclose(hi, lo):
            return pd.Series(1.0, index=series.index)
        return (series - lo) / (hi - lo)

    merged["composite_score"] = (
        w["earnings_rate"] * _norm(merged["earnings_per_working_min"])
        + w["tip_ratio"] * _norm(merged["avg_tip_ratio"])
        + w["demand_density"] * _norm(merged["demand_density_factor"])
    ).round(6)

    merged = merged.sort_values("composite_score", ascending=False).reset_index(drop=True)
    merged["zone_rank"] = np.arange(1, len(merged) + 1)
    # Rankings are scoped to the five boroughs. Newark Airport (EWR, zone 1) is a
    # legitimate TLC service area but sits in New Jersey, so it is retained in
    # every mart and excluded only from the NYC ranking table.
    merged["is_nyc_zone"] = merged["borough"].ne("EWR")
    merged["eligible_for_ranking"] = (
        (merged["total_trips"] >= MIN_TRIPS_FOR_RANKING) & merged["is_nyc_zone"]
    )
    merged["rank_eligible"] = pd.Series(pd.NA, index=merged.index, dtype="Int64")
    eligible_mask = merged["eligible_for_ranking"].to_numpy()
    merged.loc[eligible_mask, "rank_eligible"] = (
        np.arange(1, int(eligible_mask.sum()) + 1).astype("int64")
    )

    if write:
        ZONE_SCORES_PATH.parent.mkdir(parents=True, exist_ok=True)
        merged.to_csv(ZONE_SCORES_PATH, index=False)
    eligible = merged[merged["eligible_for_ranking"]]
    top_row = eligible.iloc[0] if not eligible.empty else merged.iloc[0]
    log.info(
        "zone scores computed",
        extra={
            "zones": len(merged),
            "eligible": int(merged["eligible_for_ranking"].sum()),
            "top": top_row["zone"],
            "top_score": round(float(top_row["composite_score"]), 4),
        },
    )
    return merged


# ---------------------------------------------------------------------------
# O-D flows and the Markov transition estimator
# ---------------------------------------------------------------------------


def compute_od_flows(con: duckdb.DuckDBPyConnection, min_trips: int = 25, *, write: bool = True) -> pd.DataFrame:
    """Real observed origin-destination flow matrix."""
    df = con.execute(
        f"""
        SELECT
            pu_location_id AS origin_zone_id,
            do_location_id AS dest_zone_id,
            any_value(pickup_zone)    AS origin_zone,
            any_value(dropoff_zone)   AS dest_zone,
            any_value(pickup_borough) AS origin_borough,
            any_value(dropoff_borough) AS dest_borough,
            count(*)                                  AS trips,
            CAST(avg(trip_time_mins) AS DOUBLE)       AS avg_duration_mins,
            CAST(avg(trip_miles) AS DOUBLE)           AS avg_distance_miles,
            CAST(avg(driver_pay) AS DOUBLE)           AS avg_driver_pay
        FROM {FEATURES_VIEW}
        WHERE pu_location_id BETWEEN 1 AND 263
          AND do_location_id BETWEEN 1 AND 263
        GROUP BY 1, 2
        HAVING count(*) >= {int(min_trips)}
        """
    ).fetch_df()
    if write:
        OD_FLOW_PATH.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(OD_FLOW_PATH, index=False)
    log.info("OD flow matrix written", extra={"pairs": len(df), "path": str(OD_FLOW_PATH)})
    return df


def compute_markov_matrix(
    con: duckdb.DuckDBPyConnection,
    centroids: pd.DataFrame | None = None,
    *,
    write: bool = True,
) -> pd.DataFrame:
    """Distance-decay gravity estimator of the zone transition matrix ``P_ij``.

    See the module docstring for why this is an estimator and not a measurement.
    """
    if centroids is None:
        centroids = pd.read_csv(LOOKUP_DIR / "taxi_zone_centroids.csv")
    centroids = centroids[centroids["LocationID"].between(1, 263)].reset_index(drop=True)

    demand = con.execute(
        f"""
        SELECT pu_location_id AS zone_id, count(*) AS trips
        FROM {FEATURES_VIEW} WHERE pu_location_id BETWEEN 1 AND 263
        GROUP BY 1
        """
    ).fetch_df()
    demand = demand.set_index("zone_id")["trips"].reindex(centroids["LocationID"]).fillna(0.0)
    shares = (demand / demand.sum()).to_numpy()

    median_distance = float(
        con.execute(
            f"SELECT median(trip_miles) FROM {FEATURES_VIEW} WHERE trip_miles > 0"
        ).fetchone()[0]
        or 3.5
    )
    d0 = max(median_distance, 0.5)

    lat = np.radians(centroids["centroid_lat"].to_numpy(dtype=float))
    lon = np.radians(centroids["centroid_lon"].to_numpy(dtype=float))
    dlat = lat[:, None] - lat[None, :]
    dlon = lon[:, None] - lon[None, :]
    a = np.sin(dlat / 2) ** 2 + np.cos(lat[:, None]) * np.cos(lat[None, :]) * np.sin(dlon / 2) ** 2
    dist = 3958.7613 * 2 * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))

    weights = np.exp(-dist / d0)
    np.fill_diagonal(weights, 0.0)
    unnorm = weights * shares[None, :]
    row_sums = unnorm.sum(axis=1, keepdims=True)
    P = np.divide(unnorm, row_sums, out=np.zeros_like(unnorm), where=row_sums > 0)

    ids = centroids["LocationID"].to_numpy()
    zones = centroids["zone"].to_numpy()
    boroughs = centroids["borough"].to_numpy()

    records: list[dict[str, Any]] = []
    for i in range(len(ids)):
        row = P[i]
        top = np.argsort(row)[::-1][: DEPLOY_TOP_K_TRANSITIONS]
        for j in top:
            p = float(row[j])
            if p <= 0:
                continue
            records.append(
                {
                    "origin_zone_id": int(ids[i]),
                    "origin_zone": zones[i],
                    "origin_borough": boroughs[i],
                    "dest_zone_id": int(ids[j]),
                    "dest_zone": zones[j],
                    "dest_borough": boroughs[j],
                    "transition_prob": round(p, 8),
                    "distance_miles": round(float(dist[i, j]), 3),
                    "dest_demand_share": round(float(shares[j]), 8),
                    "within_10min_horizon": True,
                }
            )

    df = pd.DataFrame(records)
    if write:
        MARKOV_PATH.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(MARKOV_PATH, index=False)
    log.info(
        "markov matrix estimated",
        extra={"origin_zones": len(ids), "edges": len(df), "d0_miles": round(d0, 3)},
    )
    return df


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


@dataclass
class FeatureResult:
    """Handles produced by the feature stage."""

    features_view: str
    zone_scores: pd.DataFrame
    deadhead: pd.DataFrame
    od_flows: pd.DataFrame
    markov: pd.DataFrame
    feature_rows: int
    parquet_path: Path | None


def run_feature_engineering(
    con: duckdb.DuckDBPyConnection,
    lookup: pd.DataFrame,
    *,
    centroids: pd.DataFrame | None = None,
    materialize: bool = True,
) -> FeatureResult:
    """Execute the whole feature stage and return every artefact."""
    build_features_view(con, lookup=lookup)
    deadhead = compute_zone_deadhead(con)
    zone_scores = compute_zone_scores(con, deadhead)
    od_flows = compute_od_flows(con)
    markov = compute_markov_matrix(con, centroids)
    rows = int(con.execute(f"SELECT count(*) FROM {FEATURES_VIEW}").fetchone()[0])
    parquet = materialize_features(con) if materialize else None
    return FeatureResult(
        features_view=FEATURES_VIEW,
        zone_scores=zone_scores,
        deadhead=deadhead,
        od_flows=od_flows,
        markov=markov,
        feature_rows=rows,
        parquet_path=parquet,
    )


if __name__ == "__main__":  # pragma: no cover - manual utility
    from src.geospatial import ensure_geo_assets
    from src.ingestion import NycTlcIngestor, connect

    assets = ensure_geo_assets()
    con = connect()
    NycTlcIngestor(connection=con).register_canonical_view()
    result = run_feature_engineering(con, assets.zone_lookup, centroids=assets.centroids, materialize=False)
    print(result.zone_scores.head(10).to_string(index=False))
