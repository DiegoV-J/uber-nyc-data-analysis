"""
kpis.py
=======
The aggregated **marts** -- the contract between the data engineering layer and
every consumer (Excel, Apache Superset, Tableau, Power BI, LaTeX).

Every artefact in ``data/processed/marts/`` is written from the real feature
view by a single, auditable SQL statement, and each one is described in
``marts_manifest.json`` so downstream generators never have to guess a schema.

Mart inventory
--------------
``kpi_snapshot.json``            Headline executive KPIs (single source of truth).
``kpi_table.csv``                The same KPIs as a long-format table for LaTeX/README.
``zone_scores.csv``              Ranked composite zone score (from feature engineering).
``zone_deadhead_risk.csv``       Empirical expected wait per zone.
``zone_hour_demand.csv``         Zone x hour demand, revenue and speed.
``heatmap_dow_hour.csv``         City-wide 24 x 7 speed and revenue-per-minute grid.
``borough_summary.csv``          Borough-level aggregation.
``platform_economics.csv``       Uber / Lyft / Via / Juno / Yellow unit economics.
``service_comparison.csv``       Yellow vs HVFHV head-to-head.
``daily_demand.csv``             Daily trips, driver pay and weather.
``pay_distribution.csv``         Driver pay-per-hour distribution by segment.
``pay_stats.csv``                Percentiles of pay per hour by segment.
``trip_duration_hist.csv``       Duration histogram for distribution charts.
``pareto_zones.csv``             Cumulative revenue concentration (80/20).
``unit_economics.csv``           ICE vs EV vs TLC lease at several utilisation levels.
``take_rate_sensitivity.csv``    Net hourly income surface: take-rate x utilisation.
``weather_impact.csv``           Weather-regime demand and fare response.
``airport_economics.csv``        Airport vs non-airport trip economics.
``markov_transition_matrix.parquet`` and ``od_flow_matrix.parquet`` (feature stage).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from src.config import (
    KPI_SNAPSHOT_PATH,
    MARTS_DIR,
    PIPELINE_VERSION,
    RANDOM_SEED,
    TLC_MIN_PAY_PER_MILE,
    TLC_MIN_PAY_PER_MINUTE,
    TLC_UTILISATION_RATE,
    VEHICLE_TYPES,
    VEHICLE_ICE,
)
from src.feature_engineering import FEATURES_VIEW, ZONE_SCORES_PATH
from src.logging_utils import get_logger, new_run_id

log = get_logger(__name__)

MANIFEST_PATH: Path = MARTS_DIR / "marts_manifest.json"


@dataclass
class MartWriter:
    """Writes a mart and records its schema in the manifest."""

    con: duckdb.DuckDBPyConnection
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)

    def csv(self, name: str, sql: str, *, description: str) -> pd.DataFrame:
        df = self.con.execute(sql).fetch_df()
        path = MARTS_DIR / f"{name}.csv"
        df.to_csv(path, index=False)
        self.entries[name] = {
            "file": path.name,
            "rows": int(len(df)),
            "columns": list(df.columns),
            "description": description,
            "format": "csv",
        }
        log.info("mart written", extra={"mart": name, "rows": len(df)})
        return df

    def parquet(self, name: str, sql: str, *, description: str) -> pd.DataFrame:
        df = self.con.execute(sql).fetch_df()
        path = MARTS_DIR / f"{name}.parquet"
        df.to_parquet(path, index=False, compression="zstd")
        self.entries[name] = {
            "file": path.name,
            "rows": int(len(df)),
            "columns": list(df.columns),
            "description": description,
            "format": "parquet",
        }
        log.info("mart written", extra={"mart": name, "rows": len(df)})
        return df

    def frame(self, name: str, df: pd.DataFrame, *, description: str) -> pd.DataFrame:
        path = MARTS_DIR / f"{name}.csv"
        df.to_csv(path, index=False)
        self.entries[name] = {
            "file": path.name,
            "rows": int(len(df)),
            "columns": list(df.columns),
            "description": description,
            "format": "csv",
        }
        log.info("mart written", extra={"mart": name, "rows": len(df)})
        return df

    def flush(self) -> Path:
        MANIFEST_PATH.write_text(
            json.dumps(
                {
                    "pipeline_version": PIPELINE_VERSION,
                    "run_id": new_run_id(),
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "mart_count": len(self.entries),
                    "marts": self.entries,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return MANIFEST_PATH


# ---------------------------------------------------------------------------
# Headline KPIs
# ---------------------------------------------------------------------------


def compute_kpi_snapshot(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """One row of every headline metric, computed in a single aggregate."""
    row = con.execute(
        f"""
        SELECT
            count(*)                                                   AS total_trips,
            CAST(sum(total_amount) AS DOUBLE)                           AS total_passenger_spend,
            CAST(sum(driver_pay) AS DOUBLE)                             AS total_driver_pay,
            CAST(sum(tips) AS DOUBLE)                                   AS total_tips,
            CAST(sum(base_passenger_fare) AS DOUBLE)                    AS total_base_fare,
            CAST(sum(trip_miles) AS DOUBLE)                             AS total_miles,
            CAST(sum(trip_time_mins) AS DOUBLE)                         AS total_minutes,
            CAST(avg(base_passenger_fare) AS DOUBLE)                    AS avg_fare,
            CAST(avg(driver_pay) AS DOUBLE)                             AS avg_driver_pay,
            CAST(avg(tips) AS DOUBLE)                                   AS avg_tip,
            CAST(avg(trip_time_mins) AS DOUBLE)                         AS avg_duration_mins,
            CAST(avg(trip_miles) AS DOUBLE)                             AS avg_distance_miles,
            CAST(avg(speed_mph) AS DOUBLE)                              AS avg_speed_mph,
            CAST(avg(revenue_per_min) AS DOUBLE)                        AS avg_revenue_per_min,
            CAST(sum(tips) / NULLIF(sum(base_passenger_fare), 0) AS DOUBLE) AS overall_tip_ratio,
            CAST(avg(is_rush_hour) AS DOUBLE)                           AS pct_rush_hour,
            CAST(avg(is_weekend) AS DOUBLE)                             AS pct_weekend,
            CAST(avg(is_airport_pickup) AS DOUBLE)                      AS pct_airport_pickup,
            CAST(avg(is_manhattan_pickup) AS DOUBLE)                    AS pct_manhattan_pickup,
            CAST(avg(is_precipitating) AS DOUBLE)                       AS pct_precipitating,
            CAST(1 - sum(CASE WHEN service_type = 'hvfhv'
                              THEN driver_pay - COALESCE(tolls, 0) END)
                 / NULLIF(sum(CASE WHEN service_type = 'hvfhv'
                              THEN base_passenger_fare + COALESCE(congestion_surcharge,0)
                                   + COALESCE(airport_fee,0) END), 0) AS DOUBLE) AS hvfhv_take_rate,
            CAST(avg(CASE WHEN service_type = 'hvfhv' THEN approach_minutes END) AS DOUBLE)
                                                                        AS avg_approach_minutes,
            CAST(median(CASE WHEN service_type = 'hvfhv' THEN approach_minutes END) AS DOUBLE)
                                                                        AS median_approach_minutes,
            CAST(count(DISTINCT pu_location_id) AS BIGINT)               AS pickup_zones_active,
            CAST(min(pickup_datetime) AS VARCHAR)                        AS window_start,
            CAST(max(dropoff_datetime) AS VARCHAR)                       AS window_end
        FROM {FEATURES_VIEW}
        """
    ).fetchdf().iloc[0].to_dict()

    # Deadhead-aware citywide earnings rate.
    zone_scores = pd.read_csv(ZONE_SCORES_PATH)
    zone_scores = zone_scores[zone_scores["eligible_for_ranking"]]
    weighted_minutes = float(
        (
            zone_scores["trip_minutes_total"]
            + zone_scores["expected_deadhead_mins"] * zone_scores["total_trips"]
        ).sum()
    )
    weighted_pay = float((zone_scores["base_pay_total"] + zone_scores["tips_total"]).sum())
    deadhead_share = float(
        (
            zone_scores["expected_deadhead_mins"] * zone_scores["total_trips"]
        ).sum()
        / max(weighted_minutes, 1)
    )

    snapshot: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "pipeline_version": PIPELINE_VERSION,
        "run_id": new_run_id(),
        "total_trips": int(row["total_trips"]),
        "total_passenger_spend_usd": round(float(row["total_passenger_spend"]), 2),
        "total_driver_pay_usd": round(float(row["total_driver_pay"]), 2),
        "total_tips_usd": round(float(row["total_tips"]), 2),
        "total_base_fare_usd": round(float(row["total_base_fare"]), 2),
        "total_miles": round(float(row["total_miles"]), 1),
        "total_minutes": round(float(row["total_minutes"]), 1),
        "avg_fare_usd": round(float(row["avg_fare"]), 2),
        "avg_driver_pay_usd": round(float(row["avg_driver_pay"]), 2),
        "avg_tip_usd": round(float(row["avg_tip"]), 2),
        "avg_duration_mins": round(float(row["avg_duration_mins"]), 2),
        "avg_distance_miles": round(float(row["avg_distance_miles"]), 2),
        "avg_speed_mph": round(float(row["avg_speed_mph"]), 2),
        "avg_revenue_per_min_usd": round(float(row["avg_revenue_per_min"]), 4),
        "overall_tip_ratio": round(float(row["overall_tip_ratio"]), 4),
        "pct_rush_hour": round(100 * float(row["pct_rush_hour"]), 2),
        "pct_weekend": round(100 * float(row["pct_weekend"]), 2),
        "pct_airport_pickup": round(100 * float(row["pct_airport_pickup"]), 2),
        "pct_manhattan_pickup": round(100 * float(row["pct_manhattan_pickup"]), 2),
        "pct_precipitating": round(100 * float(row["pct_precipitating"]), 2),
        "hvfhv_take_rate": round(float(row["hvfhv_take_rate"]), 4),
        "avg_approach_minutes": round(float(row["avg_approach_minutes"]), 2),
        "median_approach_minutes": round(float(row["median_approach_minutes"]), 2),
        "pickup_zones_active": int(row["pickup_zones_active"]),
        "analysis_window_start": str(row["window_start"]),
        "analysis_window_end": str(row["window_end"]),
        "deadhead_share_of_working_time": round(deadhead_share, 4),
        "deadhead_measure_note": (
            "Measured approach time (request -> pickup) divided by approach time plus "
            "occupied time. This is a LOWER BOUND on true deadhead: it excludes cruising "
            "between trips, waiting at ranks and repositioning, none of which the public "
            "TLC files expose. It is therefore not comparable to the TLC's published "
            "utilisation rate (53.3% time from 2025-08-01)."
        ),
        "utilisation_assumption_for_modelling": TLC_UTILISATION_RATE,
        "earnings_per_working_hour_usd": round(60.0 * weighted_pay / max(weighted_minutes, 1), 2),
        "earnings_per_productive_hour_usd": round(
            60.0 * float(row["total_driver_pay"]) / max(float(row["total_minutes"]), 1), 2
        ),
        "tlc_min_pay_per_minute_usd": TLC_MIN_PAY_PER_MINUTE,
        "tlc_min_pay_per_mile_usd": TLC_MIN_PAY_PER_MILE,
        "tlc_utilisation_rate": TLC_UTILISATION_RATE,
        "miles_per_hour": round(
            float(row["total_miles"]) / max(float(row["total_minutes"]) / 60.0, 1), 3
        ),
    }

    # Coverage of the NYC TLC minimum driver pay floor (HVFHV only).
    #
    # Definition used here -- and stated verbatim in the report -- is the
    # per-trip floor at the published rate schedule:
    #
    #     floor = TLC_MIN_PAY_PER_MINUTE * trip_time_mins
    #             + TLC_MIN_PAY_PER_MILE   * trip_miles
    #
    # compared against driver pay *net of toll reimbursement* (tolls are a
    # pass-through and are not driver compensation). The TLC enforces the
    # standard at the driver-shift level with a utilisation adjustment, so this
    # is an analytical indicator of floor coverage, not a legal determination.
    rule_row = con.execute(
        f"""
        SELECT
            count(*) AS trips,
            sum(CASE WHEN driver_pay - COALESCE(tolls, 0) <
                     ({TLC_MIN_PAY_PER_MINUTE} * trip_time_mins
                      + {TLC_MIN_PAY_PER_MILE} * trip_miles)
                 THEN 1 ELSE 0 END) AS below_rule
        FROM {FEATURES_VIEW}
        WHERE service_type = 'hvfhv'
        """
    ).fetchdf().iloc[0]
    trips = int(rule_row["trips"])
    below = int(rule_row["below_rule"])
    snapshot["tlc_min_pay_trips_tested"] = trips
    snapshot["tlc_min_pay_trips_below"] = below
    snapshot["tlc_min_pay_compliance_rate"] = round(1 - below / max(trips, 1), 4)
    snapshot["tlc_min_pay_rate_per_minute"] = TLC_MIN_PAY_PER_MINUTE
    snapshot["tlc_min_pay_rate_per_mile"] = TLC_MIN_PAY_PER_MILE
    snapshot["tlc_min_pay_note"] = (
        "Share of HVFHV trips whose driver pay net of tolls meets the per-trip floor "
        f"({TLC_MIN_PAY_PER_MINUTE:.2f} USD/min + {TLC_MIN_PAY_PER_MILE:.2f} USD/mile). "
        "The TLC enforces the standard per driver shift with a utilisation adjustment "
        "(53.3% time / 68.5% distance from 2025-08-01), so this is an indicator of "
        "floor coverage, not a legal compliance finding."
    )

    KPI_SNAPSHOT_PATH.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info(
        "kpi snapshot written",
        extra={
            "trips": f"{snapshot['total_trips']:,}",
            "driver_pay_musd": round(snapshot["total_driver_pay_usd"] / 1e6, 1),
            "take_rate": snapshot["hvfhv_take_rate"],
        },
    )
    return snapshot


def build_kpi_table(snapshot: dict[str, Any]) -> pd.DataFrame:
    """Long-format KPI table with bilingual labels for the report."""
    labels: dict[str, tuple[str, str, str]] = {
        "total_trips": ("Total Trips Analysed", "Viajes Totales Analizados", "count"),
        "total_passenger_spend_usd": ("Total Passenger Spend", "Gasto Total del Pasajero", "USD"),
        "total_driver_pay_usd": ("Total Driver Pay", "Pago Total al Conductor", "USD"),
        "total_tips_usd": ("Total Tips", "Propinas Totales", "USD"),
        "avg_fare_usd": ("Average Base Fare", "Tarifa Base Media", "USD"),
        "avg_driver_pay_usd": ("Average Driver Pay / Trip", "Pago Medio por Viaje", "USD"),
        "avg_tip_usd": ("Average Tip / Trip", "Propina Media por Viaje", "USD"),
        "avg_duration_mins": ("Average Trip Duration", "Duración Media del Viaje", "min"),
        "avg_distance_miles": ("Average Trip Distance", "Distancia Media del Viaje", "mi"),
        "avg_speed_mph": ("Average Speed", "Velocidad Media", "mph"),
        "avg_revenue_per_min_usd": ("Average Revenue / Minute", "Ingreso Medio por Minuto", "USD"),
        "overall_tip_ratio": ("Tip Ratio (tips / base fare)", "Ratio de Propina", "ratio"),
        "pct_rush_hour": ("Rush-Hour Trips", "Viajes en Hora Punta", "%"),
        "pct_weekend": ("Weekend Trips", "Viajes en Fin de Semana", "%"),
        "pct_airport_pickup": ("Airport Pickups", "Recogidas en Aeropuerto", "%"),
        "pct_manhattan_pickup": ("Manhattan Pickups", "Recogidas en Manhattan", "%"),
        "pct_precipitating": ("Trips During Precipitation", "Viajes con Precipitación", "%"),
        "hvfhv_take_rate": ("HVFHV Platform Take-Rate", "Take-Rate de Plataformas HVFHV", "ratio"),
        "avg_approach_minutes": ("Average Approach Time", "Tiempo Medio de Aproximación", "min"),
        "median_approach_minutes": ("Median Approach Time", "Tiempo Mediano de Aproximación", "min"),
        "deadhead_share_of_working_time": (
            "Measured Approach-Time Share (deadhead lower bound)",
            "Proporción Medida de Tiempo de Aproximación (cota inferior del deadhead)",
            "ratio",
        ),
        "utilisation_assumption_for_modelling": (
            "Utilisation Used in the Financial Model",
            "Utilización Usada en el Modelo Financiero",
            "ratio",
        ),
        "earnings_per_working_hour_usd": (
            "Driver Earnings / Working Hour",
            "Ingreso del Conductor / Hora Trabajada",
            "USD/h",
        ),
        "earnings_per_productive_hour_usd": (
            "Driver Earnings / Productive Hour",
            "Ingreso del Conductor / Hora Productiva",
            "USD/h",
        ),
        "tlc_min_pay_compliance_rate": (
            "TLC Minimum Pay Compliance",
            "Cumplimiento del Pago Mínimo TLC",
            "ratio",
        ),
        "pickup_zones_active": ("Active Pickup Zones", "Zonas de Recogida Activas", "count"),
    }
    rows = []
    for key, (label_en, label_es, unit) in labels.items():
        if key in snapshot:
            rows.append(
                {
                    "metric": key,
                    "label_en": label_en,
                    "label_es": label_es,
                    "value": snapshot[key],
                    "unit": unit,
                }
            )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Mart builders
# ---------------------------------------------------------------------------


def build_all_marts(con: duckdb.DuckDBPyConnection, snapshot: dict[str, Any]) -> dict[str, pd.DataFrame]:
    """Produce every mart file and return the in-memory frames."""
    w = MartWriter(con)
    out: dict[str, pd.DataFrame] = {}

    out["kpi_table"] = w.frame("kpi_table", build_kpi_table(snapshot), description="Headline KPIs, bilingual labels")

    out["zone_hour_demand"] = w.csv(
        "zone_hour_demand",
        f"""
        SELECT pu_location_id, any_value(pickup_zone) AS pickup_zone,
               any_value(pickup_borough) AS pickup_borough,
               CAST(pickup_hour AS SMALLINT) AS pickup_hour,
               count(*) AS trips,
               CAST(sum(driver_pay) AS DOUBLE) AS driver_pay,
               CAST(sum(tips) AS DOUBLE) AS tips,
               CAST(avg(revenue_per_min) AS DOUBLE) AS avg_revenue_per_min,
               CAST(avg(speed_mph) AS DOUBLE) AS avg_speed_mph,
               CAST(avg(trip_time_mins) AS DOUBLE) AS avg_duration_mins
        FROM {FEATURES_VIEW}
        WHERE pu_location_id BETWEEN 1 AND 263
        GROUP BY 1, 4
        """,
        description="Demand, revenue and speed per TLC zone and hour of day.",
    )

    out["heatmap_dow_hour"] = w.csv(
        "heatmap_dow_hour",
        f"""
        SELECT CAST(pickup_dow AS SMALLINT) AS pickup_dow,
               any_value(day_name) AS day_name,
               CAST(pickup_hour AS SMALLINT) AS pickup_hour,
               count(*) AS trips,
               CAST(avg(speed_mph) AS DOUBLE) AS avg_speed_mph,
               CAST(avg(revenue_per_min) AS DOUBLE) AS avg_revenue_per_min,
               CAST(avg(revenue_per_min) * 60 AS DOUBLE) AS implied_hourly_usd,
               CAST(avg(trip_time_mins) AS DOUBLE) AS avg_duration_mins
        FROM {FEATURES_VIEW}
        GROUP BY 1, 3
        """,
        description="City-wide 24x7 grid of speed and revenue per minute.",
    )

    out["borough_summary"] = w.csv(
        "borough_summary",
        f"""
        SELECT pickup_borough AS borough,
               count(*) AS trips,
               CAST(sum(driver_pay) AS DOUBLE) AS driver_pay,
               CAST(sum(tips) AS DOUBLE) AS tips,
               CAST(avg(revenue_per_min) AS DOUBLE) AS avg_revenue_per_min,
               CAST(avg(speed_mph) AS DOUBLE) AS avg_speed_mph,
               CAST(avg(trip_miles) AS DOUBLE) AS avg_distance_miles,
               CAST(avg(trip_time_mins) AS DOUBLE) AS avg_duration_mins,
               CAST(avg(tip_ratio) AS DOUBLE) AS avg_tip_ratio
        FROM {FEATURES_VIEW}
        WHERE pickup_borough IS NOT NULL
        GROUP BY 1 ORDER BY trips DESC
        """,
        description="Borough-level aggregation across all services.",
    )

    out["platform_economics"] = w.csv(
        "platform_economics",
        f"""
        SELECT platform, service_type,
               count(*) AS trips,
               CAST(sum(base_passenger_fare) AS DOUBLE) AS base_fare,
               CAST(sum(tips) AS DOUBLE) AS tips,
               CAST(sum(driver_pay) AS DOUBLE) AS driver_pay,
               CAST(sum(platform_gross) AS DOUBLE) AS platform_gross,
               -- Tolls are a pass-through on both sides of the ratio (see
               -- feature_engineering.take_rate); the aggregate is a ratio of sums, not
               -- a mean of per-trip ratios.
               CAST(CASE WHEN service_type = 'hvfhv'
                         THEN 1 - sum(driver_pay - COALESCE(tolls, 0))
                                  / NULLIF(sum(platform_gross), 0)
                    END AS DOUBLE) AS take_rate,
               CAST(avg(revenue_per_min) AS DOUBLE) AS avg_revenue_per_min,
               CAST(avg(revenue_per_min) * 60 AS DOUBLE) AS implied_hourly_usd,
               CAST(avg(trip_time_mins) AS DOUBLE) AS avg_duration_mins,
               CAST(avg(trip_miles) AS DOUBLE) AS avg_distance_miles,
               CAST(avg(tip_ratio) AS DOUBLE) AS avg_tip_ratio,
               CAST(avg(approach_minutes) AS DOUBLE) AS avg_approach_minutes
        FROM {FEATURES_VIEW}
        GROUP BY 1, 2 ORDER BY trips DESC
        """,
        description="Unit economics per platform (Uber, Lyft, Via, Juno, Yellow).",
    )

    out["service_comparison"] = w.csv(
        "service_comparison",
        f"""
        SELECT service_type,
               count(*) AS trips,
               CAST(sum(driver_pay) AS DOUBLE) AS driver_pay,
               CAST(avg(base_passenger_fare) AS DOUBLE) AS avg_fare,
               CAST(avg(driver_pay) AS DOUBLE) AS avg_driver_pay,
               CAST(avg(tips) AS DOUBLE) AS avg_tip,
               CAST(avg(tip_ratio) AS DOUBLE) AS avg_tip_ratio,
               CAST(avg(trip_time_mins) AS DOUBLE) AS avg_duration_mins,
               CAST(avg(trip_miles) AS DOUBLE) AS avg_distance_miles,
               CAST(avg(speed_mph) AS DOUBLE) AS avg_speed_mph,
               CAST(avg(revenue_per_min) AS DOUBLE) AS avg_revenue_per_min,
               CAST(avg(revenue_per_min) * 60 AS DOUBLE) AS implied_hourly_usd,
               CAST(avg(is_rush_hour) AS DOUBLE) AS pct_rush_hour,
               CAST(avg(is_weekend) AS DOUBLE) AS pct_weekend,
               CAST(avg(is_airport_pickup) AS DOUBLE) AS pct_airport,
               CAST(avg(is_manhattan_pickup) AS DOUBLE) AS pct_manhattan
        FROM {FEATURES_VIEW}
        GROUP BY 1 ORDER BY trips DESC
        """,
        description="Yellow medallion vs high-volume for-hire head-to-head.",
    )

    out["daily_demand"] = w.csv(
        "daily_demand",
        f"""
        SELECT pickup_date AS date_key,
               count(*) AS trips,
               CAST(sum(driver_pay) AS DOUBLE) AS driver_pay,
               CAST(avg(revenue_per_min) AS DOUBLE) AS avg_revenue_per_min,
               CAST(avg(speed_mph) AS DOUBLE) AS avg_speed_mph,
               CAST(avg(precipitation) AS DOUBLE) AS avg_precipitation_mm,
               CAST(avg(temperature_2m) AS DOUBLE) AS avg_temperature_c,
               CAST(max(is_precipitating) AS TINYINT) AS any_precipitation,
               CAST(avg(is_weekend) AS DOUBLE) AS is_weekend
        FROM {FEATURES_VIEW}
        GROUP BY 1 ORDER BY 1
        """,
        description="Daily demand, revenue and weather for the time series charts.",
    )

    # Hourly city-wide spine consumed by the weather elasticity regression.
    out["city_hourly_demand"] = w.csv(
        "city_hourly_demand",
        f"""
        SELECT CAST(pickup_date AS DATE) AS pickup_date,
               CAST(pickup_hour AS SMALLINT) AS pickup_hour,
               count(*) AS trips,
               CAST(avg(base_passenger_fare) AS DOUBLE) AS avg_fare,
               CAST(sum(driver_pay) AS DOUBLE) AS driver_pay,
               CAST(avg(revenue_per_min) AS DOUBLE) AS avg_revenue_per_min
        FROM {FEATURES_VIEW}
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
        description="City-wide hourly trip counts and fares, the input to the weather regression.",
    )

    out["pay_stats"] = w.csv(
        "pay_stats",
        f"""
        WITH per_trip AS (
            SELECT service_type,
                   CASE WHEN is_rush_hour = 1 THEN 'Peak' ELSE 'Off-Peak' END AS period,
                   revenue_per_min * 60 AS hourly_equiv
            FROM {FEATURES_VIEW}
            WHERE revenue_per_min IS NOT NULL AND revenue_per_min BETWEEN 0 AND 10
        )
        SELECT service_type, period, count(*) AS n,
               CAST(quantile_cont(hourly_equiv, 0.10) AS DOUBLE) AS p10,
               CAST(quantile_cont(hourly_equiv, 0.25) AS DOUBLE) AS p25,
               CAST(quantile_cont(hourly_equiv, 0.50) AS DOUBLE) AS p50,
               CAST(quantile_cont(hourly_equiv, 0.75) AS DOUBLE) AS p75,
               CAST(quantile_cont(hourly_equiv, 0.90) AS DOUBLE) AS p90,
               CAST(quantile_cont(hourly_equiv, 0.99) AS DOUBLE) AS p99,
               CAST(avg(hourly_equiv) AS DOUBLE) AS mean,
               CAST(stddev_pop(hourly_equiv) AS DOUBLE) AS sd
        FROM per_trip GROUP BY 1, 2 ORDER BY 1, 2
        """,
        description="Percentiles of implied hourly driver income by service and peak regime.",
    )

    out["pay_distribution"] = w.csv(
        "pay_distribution",
        f"""
        WITH per_trip AS (
            SELECT service_type,
                   CASE WHEN is_rush_hour = 1 THEN 'Peak' ELSE 'Off-Peak' END AS period,
                   revenue_per_min * 60 AS hourly_equiv
            FROM {FEATURES_VIEW}
            WHERE revenue_per_min IS NOT NULL AND revenue_per_min BETWEEN 0 AND 10
        ), binned AS (
            SELECT service_type, period,
                   CAST(floor(hourly_equiv / 5) * 5 AS DOUBLE) AS bin_lo,
                   count(*) AS trips
            FROM per_trip WHERE hourly_equiv < 150
            GROUP BY 1, 2, 3
        )
        SELECT service_type, period, bin_lo, bin_lo + 5 AS bin_hi, trips,
               CAST(trips / sum(trips) OVER (PARTITION BY service_type, period) AS DOUBLE) AS density
        FROM binned ORDER BY service_type, period, bin_lo
        """,
        description="Histogram of implied hourly income, 5 USD bins, for KDE/violin plots.",
    )

    out["trip_duration_hist"] = w.csv(
        "trip_duration_hist",
        f"""
        SELECT service_type,
               CAST(floor(trip_time_mins) AS SMALLINT) AS duration_min_bin,
               count(*) AS trips
        FROM {FEATURES_VIEW}
        WHERE trip_time_mins BETWEEN 1 AND 120
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
        description="Trip duration histogram by service.",
    )

    out["pareto_zones"] = w.csv(
        "pareto_zones",
        f"""
        WITH z AS (
            SELECT pu_location_id, any_value(pickup_zone) AS zone,
                   any_value(pickup_borough) AS borough,
                   count(*) AS trips,
                   CAST(sum(driver_pay) AS DOUBLE) AS driver_pay
            FROM {FEATURES_VIEW} WHERE pu_location_id BETWEEN 1 AND 263
            GROUP BY 1
        ), ranked AS (
            SELECT *, row_number() OVER (ORDER BY driver_pay DESC) AS revenue_rank,
                   sum(driver_pay) OVER (ORDER BY driver_pay DESC
                       ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cumulative_pay,
                   sum(driver_pay) OVER () AS total_pay,
                   count(*) OVER () AS zone_count
            FROM z
        )
        SELECT revenue_rank, pu_location_id, zone, borough, trips, driver_pay,
               CAST(cumulative_pay / total_pay AS DOUBLE) AS cumulative_share,
               CAST(revenue_rank / zone_count AS DOUBLE) AS cumulative_zone_share
        FROM ranked ORDER BY revenue_rank
        """,
        description="Pareto / 80-20 revenue concentration across TLC zones.",
    )

    out["airport_economics"] = w.csv(
        "airport_economics",
        f"""
        SELECT CASE WHEN is_airport_pickup = 1 THEN 'Airport pickup'
                    ELSE 'Street pickup' END AS segment,
               count(*) AS trips,
               CAST(avg(base_passenger_fare) AS DOUBLE) AS avg_fare,
               CAST(avg(driver_pay) AS DOUBLE) AS avg_driver_pay,
               CAST(avg(trip_miles) AS DOUBLE) AS avg_distance_miles,
               CAST(avg(trip_time_mins) AS DOUBLE) AS avg_duration_mins,
               CAST(avg(revenue_per_min) AS DOUBLE) AS avg_revenue_per_min,
               CAST(avg(revenue_per_min) * 60 AS DOUBLE) AS implied_hourly_usd,
               CAST(avg(tip_ratio) AS DOUBLE) AS avg_tip_ratio,
               CAST(avg(speed_mph) AS DOUBLE) AS avg_speed_mph
        FROM {FEATURES_VIEW}
        GROUP BY 1 ORDER BY trips DESC
        """,
        description="Airport-pickup vs street-pickup economics.",
    )

    out["tlc_min_pay_sensitivity"] = w.csv(
        "tlc_min_pay_sensitivity",
        f"""
        WITH rates AS (
            SELECT * FROM (VALUES
                (0.700, 1.1300, '2024 schedule'),
                (0.735, 1.1865, '2025 CPI +5% (effective 2025-08-01)'),
                (0.770, 1.2400, '2025 adopted amendment (vote 2025-09-09)')
            ) AS t(per_minute, per_mile, schedule)
        ), trips AS (
            SELECT trip_time_mins, trip_miles,
                   driver_pay - COALESCE(tolls, 0) AS pay_net
            FROM {FEATURES_VIEW}
            WHERE service_type = 'hvfhv'
        )
        SELECT schedule, per_minute, per_mile,
               CAST(count(*) AS BIGINT) AS trips,
               CAST(avg(CASE WHEN pay_net >= per_minute * trip_time_mins
                                  + per_mile * trip_miles THEN 1 ELSE 0 END) AS DOUBLE)
                   AS coverage_rate,
               CAST(avg(pay_net) AS DOUBLE) AS avg_driver_pay_net_tolls,
               CAST(avg(per_minute * trip_time_mins + per_mile * trip_miles) AS DOUBLE)
                   AS avg_floor_usd
        FROM trips CROSS JOIN rates
        GROUP BY 1, 2, 3 ORDER BY per_minute
        """,
        description="TLC minimum-pay floor coverage under three published rate schedules.",
    )

    out["unit_economics"] = build_unit_economics(snapshot)
    w.frame("unit_economics", out["unit_economics"], description="ICE vs EV vs TLC lease driver economics.")
    out["take_rate_sensitivity"] = build_take_rate_sensitivity(snapshot)
    w.frame(
        "take_rate_sensitivity",
        out["take_rate_sensitivity"],
        description="Net hourly driver income surface across take-rate and utilisation.",
    )

    w.flush()
    log.info("all marts written", extra={"marts": len(w.entries), "path": str(MARTS_DIR)})
    return out


# ---------------------------------------------------------------------------
# Financial models
# ---------------------------------------------------------------------------


def build_unit_economics(snapshot: dict[str, Any]) -> pd.DataFrame:
    """Driver net income by vehicle type at several weekly-hour levels.

    Formula::

        net_hourly = gross_hourly
                     - variable_cost_per_mile * miles_per_hour
                     - fixed_weekly / weekly_hours

    ``gross_hourly`` is the deadhead-aware earnings rate from the real data, so
    the model already prices the wait for the next hail.
    """
    gross_hourly = float(snapshot["earnings_per_working_hour_usd"])
    miles_per_hour = float(snapshot["miles_per_hour"])
    rows: list[dict[str, Any]] = []
    for code, veh in VEHICLE_TYPES.items():
        for weekly_hours in (20, 30, 40, 50, 60):
            variable = veh.variable_cost_per_mile * miles_per_hour
            fixed = veh.fixed_weekly / weekly_hours
            net = gross_hourly - variable - fixed
            rows.append(
                {
                    "vehicle_code": code,
                    "vehicle_en": veh.label_en,
                    "vehicle_es": veh.label_es,
                    "weekly_hours": weekly_hours,
                    "gross_hourly_usd": round(gross_hourly, 2),
                    "variable_cost_per_hour_usd": round(variable, 2),
                    "fixed_cost_per_hour_usd": round(fixed, 2),
                    "net_hourly_usd": round(net, 2),
                    "net_weekly_usd": round(net * weekly_hours, 2),
                    "net_annual_usd": round(net * weekly_hours * 50, 0),
                    "variable_cost_per_mile_usd": round(veh.variable_cost_per_mile, 4),
                    "miles_per_hour": round(miles_per_hour, 3),
                }
            )
    return pd.DataFrame(rows)


def build_take_rate_sensitivity(
    snapshot: dict[str, Any],
    take_rates: tuple[float, ...] = (0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45),
    utilisations: tuple[float, ...] = (0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75),
) -> pd.DataFrame:
    """Net hourly income surface over (take-rate, utilisation).

    Gross bookable revenue per productive hour is held at the observed market
    level; the driver keeps ``(1 - take_rate)`` of it, and the share of the
    working hour that is actually productive is ``utilisation``.
    """
    productive_hourly = float(snapshot["earnings_per_productive_hour_usd"])
    miles_per_hour = float(snapshot["miles_per_hour"])
    variable = VEHICLE_ICE.variable_cost_per_mile * miles_per_hour

    rows: list[dict[str, Any]] = []
    for tr in take_rates:
        for util in utilisations:
            gross = productive_hourly * util
            driver_gross = gross * (1 - tr)
            net = driver_gross - variable * util
            rows.append(
                {
                    "take_rate": tr,
                    "utilisation": util,
                    "gross_booking_per_hour_usd": round(gross, 2),
                    "driver_gross_per_hour_usd": round(driver_gross, 2),
                    "vehicle_variable_cost_per_hour_usd": round(variable * util, 2),
                    "net_hourly_usd": round(net, 2),
                    "net_weekly_40h_usd": round(net * 40, 2),
                }
            )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Entry point used by the orchestrator
# ---------------------------------------------------------------------------


def run_kpis(con: duckdb.DuckDBPyConnection) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
    """Compute the snapshot then all marts."""
    snapshot = compute_kpi_snapshot(con)
    marts = build_all_marts(con, snapshot)
    return snapshot, marts


if __name__ == "__main__":  # pragma: no cover - manual utility
    from src.geospatial import ensure_geo_assets
    from src.ingestion import NycTlcIngestor, connect

    assets = ensure_geo_assets()
    con = connect()
    NycTlcIngestor(connection=con).register_canonical_view()
    con.execute(f"CREATE OR REPLACE VIEW trips_features AS SELECT * FROM '{FEATURES_VIEW}'")
    snap, _ = run_kpis(con)
    print(json.dumps(snap, indent=2)[:2000])
