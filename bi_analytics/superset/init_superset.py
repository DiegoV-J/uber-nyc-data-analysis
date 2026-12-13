"""Bootstrap Apache Superset 4.x from a declarative, idempotent spec.

Why this file exists
--------------------
A compose stack that starts Superset is only half a deliverable: the database
connection, the virtual datasets, the 18 charts and the four dashboards all have
to exist before anyone can look at a chart.  Doing that by hand is not
reproducible, so this module drives Superset's own REST API
(``/api/v1/security/login``, ``/database/``, ``/dataset/``, ``/chart/``,
``/dashboard/``) from the data structures below.

The spec is plain data on purpose
---------------------------------
:data:`DATASETS`, :data:`CHARTS` and :data:`DASHBOARDS` contain no I/O and no
side effects at import time, so ``bi_analytics.build_bi_assets`` can import this
module on the host, validate every column reference against the DuckDB
warehouse, and emit ``dashboard_export.zip`` from the *same* spec the container
applies.  One spec, two consumers, no drift.

Idempotency
-----------
Every ``ensure_*`` helper looks the object up by its natural key (database name,
table name, chart name, dashboard slug) and updates it instead of creating a
duplicate.  Re-running the bootstrap after a schema change updates the charts
in place, which is what an operator actually wants.

DuckDB notes
------------
Two kinds of dataset are used:

* warehouse tables (``fact_zone_score``, ``fact_platform_daily`` ...) so the
  warehouse is exercised end to end;
* virtual datasets over ``read_csv_auto`` against the mounted CSV marts, because
  the sensitivity and unit-economics marts are model outputs that only exist as
  CSV files.

Both are read-only: ``allow_ctas``/``allow_cvas``/``allow_dml`` are off.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

# ---------------------------------------------------------------------------
# Configuration (all overridable through the environment / CLI)
# ---------------------------------------------------------------------------

DEFAULT_URL: str = os.getenv("SUPERSET_URL", "http://localhost:8088")
DEFAULT_USERNAME: str = os.getenv("SUPERSET_ADMIN_USERNAME", "admin")
DEFAULT_PASSWORD: str = os.getenv("SUPERSET_ADMIN_PASSWORD", "admin")
DEFAULT_EMAIL: str = os.getenv("SUPERSET_ADMIN_EMAIL", "admin@nyc-tlc.local")

DATABASE_NAME: str = "NYC TLC Warehouse (DuckDB)"
DATABASE_URI: str = os.getenv(
    "NYC_TLC_DUCKDB_URI", "duckdb:////app/data/nyc_tlc_dw.duckdb"
)
MARTS_CONTAINER_DIR: str = os.getenv("NYC_TLC_MARTS_DIR", "/app/data/marts")
GEOJSON_STATIC_PATH: str = os.getenv(
    "NYC_TLC_GEOJSON_URL", "/static/assets/taxi_zones.geojson"
)

#: UUID namespace for deterministic object identities.  Superset exports carry
#: a uuid per object; deriving them from names keeps the export byte-stable.
UUID_NAMESPACE = uuid.UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff")

#: Basemap for deck.gl.  Carto's positron style is keyless, so the stack works
#: without a Mapbox token; swap it in superset_config or the chart editor.
DECKGL_MAPBOX_STYLE: str = (
    "https://basemaps.cartocdn.com/gl/positron-gl-style/style.json"
)


def _stable_uuid(name: str) -> str:
    """Deterministic uuid5 for a Superset object name."""
    return str(uuid.uuid5(UUID_NAMESPACE, name))


# ---------------------------------------------------------------------------
# Metric / filter builders
# ---------------------------------------------------------------------------


def simple_metric(
    column: str,
    aggregate: str,
    label: str,
    *,
    column_type: str = "DOUBLE",
) -> dict[str, Any]:
    """Build a Superset ad-hoc SIMPLE metric (no saved metric needed)."""
    option = f"{aggregate.lower()}_{column}"
    return {
        "expressionType": "SIMPLE",
        "column": {"column_name": column, "type": column_type},
        "aggregate": aggregate,
        "label": label,
        "hasCustomLabel": True,
        "optionName": option,
    }


def sql_metric(expression: str, label: str) -> dict[str, Any]:
    """Build a Superset ad-hoc SQL metric for ratios that must be weighted."""
    return {
        "expressionType": "SQL",
        "sqlExpression": expression,
        "label": label,
        "hasCustomLabel": True,
        "optionName": "metric_" + "".join(
            ch if ch.isalnum() else "_" for ch in label
        ).lower(),
    }


def cell_filter(column: str, value: Any, *, operator: str = "==") -> dict[str, Any]:
    """Build a simple WHERE clause entry for a chart."""
    return {
        "expressionType": "SIMPLE",
        "subject": column,
        "operator": operator,
        "comparator": value,
        "clause": "WHERE",
        "isExtra": False,
        "isNew": False,
        "filterOptionName": "filter_"
        + "".join(ch if ch.isalnum() else "_" for ch in f"{column}_{value}").lower(),
    }


def _base_params(viz_type: str, **extra: Any) -> dict[str, Any]:
    """Common chart params shared by every visualization."""
    params: dict[str, Any] = {
        "viz_type": viz_type,
        "time_range": "No filter",
        "granularity_sqla": None,
        "adhoc_filters": [],
        "row_limit": 10_000,
    }
    params.update(extra)
    return params


# ---------------------------------------------------------------------------
# Declarative datasets
# ---------------------------------------------------------------------------

#: Each dataset is a virtual dataset with an explicit SQL body.  Using SQL (and
#: therefore the DuckDB dialect) is what proves the dialect works, and it keeps
#: the aggregation semantics visible instead of hidden in a physical table.
DATASETS: tuple[dict[str, Any], ...] = (
    {
        "table_name": "tlc_zone_score",
        "name": "TLC Zone Score",
        "description": (
            "One row per TLC pickup zone: composite score, earnings per working "
            "hour, deadhead risk and ranking eligibility."
        ),
        "sql": "SELECT * FROM fact_zone_score",
    },
    {
        "table_name": "tlc_zone_dow_hour",
        "name": "TLC Demand by Day and Hour",
        "description": (
            "Citywide 24x7 grid aggregated from fact_zone_dow_hour: day-of-week "
            "x hour, with trip-weighted revenue per minute."
        ),
        "sql": (
            "SELECT pickup_dow,\n"
            "       CASE pickup_dow\n"
            "            WHEN 0 THEN 'Monday' WHEN 1 THEN 'Tuesday'\n"
            "            WHEN 2 THEN 'Wednesday' WHEN 3 THEN 'Thursday'\n"
            "            WHEN 4 THEN 'Friday' WHEN 5 THEN 'Saturday'\n"
            "            ELSE 'Sunday' END AS day_name,\n"
            "       pickup_hour,\n"
            "       SUM(trips) AS trips,\n"
            "       SUM(driver_pay) AS driver_pay,\n"
            "       SUM(avg_revenue_per_min * trips) / NULLIF(SUM(trips), 0)\n"
            "           AS avg_revenue_per_min,\n"
            "       SUM(avg_speed_mph * trips) / NULLIF(SUM(trips), 0)\n"
            "           AS avg_speed_mph\n"
            "FROM fact_zone_dow_hour\n"
            "GROUP BY 1, 2, 3"
        ),
    },
    {
        "table_name": "tlc_platform_daily",
        "name": "TLC Platform Daily",
        "description": (
            "Platform x service x day economics from the warehouse: trips, "
            "driver pay, take rate and approach minutes."
        ),
        "sql": "SELECT * FROM fact_platform_daily",
    },
    {
        "table_name": "tlc_daily_demand",
        "name": "TLC Daily Demand",
        "description": (
            "Daily citywide demand joined to Central Park weather: the input to "
            "the precipitation elasticity charts."
        ),
        "sql": (
            "SELECT * FROM read_csv_auto("
            f"'{MARTS_CONTAINER_DIR}/daily_demand.csv', "
            "header = true, sample_size = 20000)"
        ),
    },
    {
        "table_name": "tlc_take_rate_sensitivity",
        "name": "TLC Take-Rate Sensitivity",
        "description": (
            "Net driver income surface across take rate and utilisation, a "
            "model output materialised as a CSV mart."
        ),
        "sql": (
            "SELECT * FROM read_csv_auto("
            f"'{MARTS_CONTAINER_DIR}/take_rate_sensitivity.csv', "
            "header = true, sample_size = 20000)"
        ),
    },
    {
        "table_name": "tlc_platform_economics",
        "name": "TLC Platform Economics",
        "description": (
            "Unit economics per platform.  Street-hail has no platform, so its "
            "take rate is NULL by construction."
        ),
        "sql": (
            "SELECT * FROM read_csv_auto("
            f"'{MARTS_CONTAINER_DIR}/platform_economics.csv', "
            "header = true, sample_size = 20000)"
        ),
    },
    {
        "table_name": "tlc_unit_economics",
        "name": "TLC Vehicle Unit Economics",
        "description": (
            "Net weekly and annual income per drivetrain at 20/30/40/50 hour "
            "weeks."
        ),
        "sql": (
            "SELECT * FROM read_csv_auto("
            f"'{MARTS_CONTAINER_DIR}/unit_economics.csv', "
            "header = true, sample_size = 20000)"
        ),
    },
    {
        "table_name": "tlc_kpi_table",
        "name": "TLC KPI Table",
        "description": (
            "Published bilingual KPI table, including the modelling utilisation "
            "assumption and the measured approach-time share (a deadhead lower "
            "bound, not a utilisation rate)."
        ),
        "sql": (
            "SELECT * FROM read_csv_auto("
            f"'{MARTS_CONTAINER_DIR}/kpi_table.csv', "
            "header = true, sample_size = 20000)"
        ),
    },
    {
        "table_name": "tlc_weather_impact",
        "name": "TLC Weather Impact",
        "description": (
            "Demand share and precipitation profile per weather regime."
        ),
        "sql": (
            "SELECT * FROM read_csv_auto("
            f"'{MARTS_CONTAINER_DIR}/weather_impact.csv', "
            "header = true, sample_size = 20000)"
        ),
    },
)

#: Every metric label used below, so the bundle export can resolve adhoc metric
#: objects back to names without re-parsing expressions.
_TRIPS = simple_metric("total_trips", "SUM", "Trips", column_type="BIGINT")
_DRIVER_PAY = simple_metric("driver_pay_total", "SUM", "Driver Pay (USD)")
_EARNINGS_PER_WORKING_HOUR = sql_metric(
    "SUM(driver_pay_total) / NULLIF("
    "SUM(trip_minutes_total) + SUM(expected_deadhead_mins * total_trips), 0) * 60",
    "Earnings per Working Hour (USD)",
)
_DEADHEAD = simple_metric(
    "expected_deadhead_mins", "AVG", "Expected Approach Wait (min; deadhead lower bound)"
)
_P90_APPROACH = simple_metric("p90_approach_mins", "AVG", "P90 Approach (min)")
_WAIT_RANK = simple_metric("wait_rank", "AVG", "Wait Rank")
_NET_HOURLY = simple_metric("net_hourly_usd", "AVG", "Net Hourly (USD)")
_WEEKLY_NET = simple_metric("net_weekly_usd", "AVG", "Net Weekly (USD)")
_TAKE_RATE = simple_metric("take_rate", "AVG", "Take Rate")
_AVG_REVENUE_PER_MIN = simple_metric(
    "avg_revenue_per_min", "AVG", "Revenue per Minute (USD)"
)


# ---------------------------------------------------------------------------
# Declarative charts
# ---------------------------------------------------------------------------

CHARTS: tuple[dict[str, Any], ...] = (
    # -- Executive Mobility Overview -----------------------------------------
    {
        "slice_name": "KPI - Trips Analysed",
        "viz_type": "big_number_total",
        "dataset": "tlc_zone_score",
        "description": "Sum of zone-level trips in the TLC warehouse fact.",
        "params": _base_params(
            "big_number_total",
            metric=_TRIPS,
            subheader="All services, 5M-trip stratified fact",
            y_axis_format="SMART_NUMBER",
        ),
    },
    {
        "slice_name": "KPI - Driver Pay",
        "viz_type": "big_number_total",
        "dataset": "tlc_zone_score",
        "description": "Total driver pay across ranked and unranked zones.",
        "params": _base_params(
            "big_number_total",
            metric=_DRIVER_PAY,
            subheader="Driver pay, USD",
            y_axis_format="CURRENCY",
        ),
    },
    {
        "slice_name": "KPI - Earnings per Working Hour",
        "viz_type": "big_number_total",
        "dataset": "tlc_zone_score",
        "description": (
            "Trip-weighted earnings per working hour: driver pay divided by "
            "productive minutes plus measured approach minutes (a deadhead lower bound)."
        ),
        "params": _base_params(
            "big_number_total",
            metric=_EARNINGS_PER_WORKING_HOUR,
            subheader="Deadhead-adjusted, USD/hour",
            y_axis_format="CURRENCY",
        ),
    },
    {
        "slice_name": "Top 15 Zones by Driver Pay",
        "viz_type": "echarts_timeseries_bar",
        "dataset": "tlc_zone_score",
        "description": "Horizontal ranking of the highest-grossing pickup zones.",
        "params": _base_params(
            "echarts_timeseries_bar",
            x_axis="zone",
            metrics=[_DRIVER_PAY],
            groupby=[],
            row_limit=15,
            order_desc=True,
            orientation="horizontal",
            show_legend=False,
            adhoc_filters=[cell_filter("eligible_for_ranking", True)],
        ),
    },
    {
        "slice_name": "Borough Revenue Mix",
        "viz_type": "pie",
        "dataset": "tlc_zone_score",
        "description": "Share of driver pay by pickup borough.",
        "params": _base_params(
            "pie",
            groupby=["borough"],
            metric=_DRIVER_PAY,
            row_limit=12,
            show_labels=True,
            label_type="key_value",
            donut=False,
        ),
    },
    {
        "slice_name": "Weekly Demand Heatmap",
        "viz_type": "heatmap",
        "dataset": "tlc_zone_dow_hour",
        "description": "Revenue per minute for every day-of-week x hour cell.",
        "params": _base_params(
            "heatmap",
            x_axis="pickup_hour",
            groupby="day_name",
            metric=_AVG_REVENUE_PER_MIN,
            linear_color_scheme="blue_white_yellow",
            normalize_across="heatmap",
            show_values=True,
            xscale_interval="-1",
            yscale_interval="-1",
            left_margin="auto",
            bottom_margin="auto",
        ),
    },
    {
        "slice_name": "Daily Demand Trend",
        "viz_type": "echarts_timeseries_line",
        "dataset": "tlc_daily_demand",
        "description": "Daily trips across the four sampled months.",
        "params": _base_params(
            "echarts_timeseries_line",
            x_axis="date_key",
            granularity_sqla="date_key",
            metrics=[simple_metric("trips", "SUM", "Trips", column_type="BIGINT")],
            groupby=[],
            show_legend=False,
            row_limit=10_000,
        ),
    },
    # -- Spatial Profitability & Deadhead Heatmap ----------------------------
    {
        "slice_name": "Zone Choropleth - Earnings per Working Hour",
        "viz_type": "deck_geojson",
        "dataset": "tlc_zone_score",
        "description": (
            "Taxi-zone polygons coloured by earnings per working hour; the "
            "GeoJSON is shipped with the stack at "
            "/static/assets/taxi_zones.geojson."
        ),
        "params": _base_params(
            "deck_geojson",
            geojson=GEOJSON_STATIC_PATH,
            featureProperty="LocationID",
            metric=simple_metric(
                "earnings_per_working_hour", "AVG", "Earnings per Working Hour"
            ),
            js_columns=["zone", "borough"],
            filled=True,
            opacity=0.75,
            line_width=1,
            line_color="#FFFFFF",
            mapbox_style=DECKGL_MAPBOX_STYLE,
            legend=True,
            row_limit=500,
            adhoc_filters=[cell_filter("is_nyc_zone", True)],
        ),
    },
    {
        "slice_name": "Approach-Wait Risk Table (deadhead lower bound)",
        "viz_type": "table",
        "dataset": "tlc_zone_score",
        "description": (
            "Zone-level approach-wait and pay table, sorted by earnings per "
            "working hour so the worst trade-offs surface first. Approach time is "
            "a deadhead lower bound, not utilisation."
        ),
        "params": _base_params(
            "table",
            groupby=["zone", "borough"],
            metrics=[
                _EARNINGS_PER_WORKING_HOUR,
                _DEADHEAD,
                _P90_APPROACH,
                _WAIT_RANK,
            ],
            row_limit=100,
            order_desc=True,
            include_search=True,
            page_length=25,
            adhoc_filters=[cell_filter("eligible_for_ranking", True)],
        ),
    },
    {
        "slice_name": "Wait Rank vs P90 Approach",
        "viz_type": "echarts_timeseries_scatter",
        "dataset": "tlc_zone_score",
        "description": (
            "Deadhead risk against dwell rank: do the busiest zones really have "
            "shorter approaches?"
        ),
        "params": _base_params(
            "echarts_timeseries_scatter",
            x_axis="wait_rank",
            metrics=[_P90_APPROACH],
            groupby=["borough"],
            row_limit=500,
            show_legend=True,
        ),
    },
    {
        "slice_name": "Top 15 Zones by Approach Wait (lower bound)",
        "viz_type": "echarts_timeseries_bar",
        "dataset": "tlc_zone_score",
        "description": "Zones where waiting for the next trip costs the most minutes.",
        "params": _base_params(
            "echarts_timeseries_bar",
            x_axis="zone",
            metrics=[_DEADHEAD],
            groupby=[],
            row_limit=15,
            order_desc=True,
            orientation="horizontal",
            show_legend=False,
            adhoc_filters=[cell_filter("eligible_for_ranking", True)],
        ),
    },
    # -- Driver Unit Economics & Take-Rate Sensitivity -----------------------
    {
        "slice_name": "Driver Net Hourly vs Take Rate",
        "viz_type": "echarts_timeseries_line",
        "dataset": "tlc_take_rate_sensitivity",
        "description": (
            "The sensitivity surface cut by utilisation: every line is one "
            "utilisation level."
        ),
        "params": _base_params(
            "echarts_timeseries_line",
            x_axis="take_rate",
            metrics=[_NET_HOURLY],
            groupby=["utilisation"],
            show_legend=True,
            row_limit=1000,
        ),
    },
    {
        "slice_name": "Net Income Surface (Take Rate x Utilisation)",
        "viz_type": "heatmap",
        "dataset": "tlc_take_rate_sensitivity",
        "description": "Two-dimensional net hourly income surface.",
        "params": _base_params(
            "heatmap",
            x_axis="take_rate",
            groupby="utilisation",
            metric=_NET_HOURLY,
            linear_color_scheme="blue_white_yellow",
            normalize_across="heatmap",
            show_values=True,
            row_limit=1000,
        ),
    },
    {
        "slice_name": "Platform Take Rate",
        "viz_type": "echarts_timeseries_bar",
        "dataset": "tlc_platform_economics",
        "description": "Commission retained by each HVFHV platform.",
        "params": _base_params(
            "echarts_timeseries_bar",
            x_axis="platform",
            metrics=[_TAKE_RATE],
            groupby=[],
            row_limit=10,
            order_desc=True,
            orientation="vertical",
            show_legend=False,
            y_axis_format=".1%",
            adhoc_filters=[cell_filter("service_type", "hvfhv")],
        ),
    },
    {
        "slice_name": "Net Weekly Income by Vehicle",
        "viz_type": "echarts_timeseries_bar",
        "dataset": "tlc_unit_economics",
        "description": "Net weekly income at a 40-hour week, by drivetrain.",
        "params": _base_params(
            "echarts_timeseries_bar",
            x_axis="vehicle_en",
            metrics=[_WEEKLY_NET],
            groupby=[],
            row_limit=10,
            order_desc=True,
            orientation="horizontal",
            show_legend=False,
            adhoc_filters=[cell_filter("weekly_hours", 40)],
        ),
    },
    {
        "slice_name": "KPI - Modelling Utilisation Assumption",
        "viz_type": "big_number_total",
        "dataset": "tlc_kpi_table",
        "description": (
            "The 62% utilisation used by the financial model and the sensitivity "
            "surface. The measured 16.99% approach share is a deadhead lower "
            "bound, not utilisation."
        ),
        "params": _base_params(
            "big_number_total",
            metric=simple_metric("value", "SUM", "Assumption Value"),
            subheader=(
                "Financial-model assumption; approach share 16.99% is not "
                "utilisation"
            ),
            y_axis_format="0.0%",
            adhoc_filters=[
                cell_filter("metric", "utilisation_assumption_for_modelling")
            ],
        ),
    },
    # -- Weather & Surge Elasticity Analysis ---------------------------------
    {
        "slice_name": "Trips by Weather Regime",
        "viz_type": "pie",
        "dataset": "tlc_weather_impact",
        "description": "Demand split across the weather regimes observed in the data.",
        "params": _base_params(
            "pie",
            groupby=["weather_regime"],
            metric=simple_metric("trips", "SUM", "Trips", column_type="BIGINT"),
            row_limit=20,
            show_labels=True,
            label_type="key_value",
            donut=True,
        ),
    },
    {
        "slice_name": "Rain vs Dry - Trips and Revenue",
        "viz_type": "table",
        "dataset": "tlc_daily_demand",
        "description": (
            "Average daily trips and revenue per minute with and without "
            "precipitation, the honest elasticity comparison."
        ),
        "params": _base_params(
            "table",
            groupby=["any_precipitation"],
            metrics=[
                simple_metric("trips", "AVG", "Avg Daily Trips"),
                _AVG_REVENUE_PER_MIN,
            ],
            row_limit=10,
            order_desc=False,
        ),
    },
    {
        "slice_name": "Precipitation vs Daily Trips",
        "viz_type": "echarts_timeseries_scatter",
        "dataset": "tlc_daily_demand",
        "description": "Scatter of daily precipitation against daily trips.",
        "params": _base_params(
            "echarts_timeseries_scatter",
            x_axis="avg_precipitation_mm",
            metrics=[simple_metric("trips", "AVG", "Avg Trips")],
            groupby=[],
            row_limit=1000,
            show_legend=False,
        ),
    },
    {
        "slice_name": "Daily Trips and Precipitation",
        "viz_type": "echarts_timeseries_line",
        "dataset": "tlc_daily_demand",
        "description": "Dual time series: demand against the weather driver.",
        "params": _base_params(
            "echarts_timeseries_line",
            x_axis="date_key",
            granularity_sqla="date_key",
            metrics=[
                simple_metric("trips", "SUM", "Trips", column_type="BIGINT"),
                simple_metric(
                    "avg_precipitation_mm", "AVG", "Precipitation (mm)"
                ),
            ],
            groupby=[],
            show_legend=True,
            row_limit=10_000,
        ),
    },
)

#: Required dashboards and the charts each one contains, in layout order.
DASHBOARDS: tuple[dict[str, Any], ...] = (
    {
        "dashboard_title": "Executive Mobility Overview",
        "slug": "executive-mobility-overview",
        "description": (
            "Citywide demand, driver pay and the weekly rhythm, for an executive "
            "audience that needs the headline before the detail."
        ),
        "charts": (
            "KPI - Trips Analysed",
            "KPI - Driver Pay",
            "KPI - Earnings per Working Hour",
            "Top 15 Zones by Driver Pay",
            "Borough Revenue Mix",
            "Weekly Demand Heatmap",
            "Daily Demand Trend",
        ),
    },
    {
        "dashboard_title": "Spatial Profitability & Deadhead Heatmap",
        "slug": "spatial-profitability-deadhead-heatmap",
        "description": (
            "Where a driver's hour is actually worth the most, and where waiting "
            "for the next trip eats the margin."
        ),
        "charts": (
            "Zone Choropleth - Earnings per Working Hour",
            "Approach-Wait Risk Table (deadhead lower bound)",
            "Wait Rank vs P90 Approach",
            "Top 15 Zones by Approach Wait (lower bound)",
        ),
    },
    {
        "dashboard_title": "Driver Unit Economics & Take-Rate Sensitivity",
        "slug": "driver-unit-economics-take-rate-sensitivity",
        "description": (
            "Net driver income as take rate and utilisation move, plus the "
            "vehicle-cost view that decides whether the week pays."
        ),
        "charts": (
            "KPI - Modelling Utilisation Assumption",
            "Driver Net Hourly vs Take Rate",
            "Net Income Surface (Take Rate x Utilisation)",
            "Platform Take Rate",
            "Net Weekly Income by Vehicle",
        ),
    },
    {
        "dashboard_title": "Weather & Surge Elasticity Analysis",
        "slug": "weather-surge-elasticity-analysis",
        "description": (
            "Does rain lift demand, and does that lift survive into revenue per "
            "minute?  The answer decides whether surge chasing pays."
        ),
        "charts": (
            "Trips by Weather Regime",
            "Rain vs Dry - Trips and Revenue",
            "Precipitation vs Daily Trips",
            "Daily Trips and Precipitation",
        ),
    },
)

#: Dashboard layout metadata (Superset 4.x json_metadata schema).
DASHBOARD_METADATA: dict[str, Any] = {
    "timed_refresh_immune_slices": [],
    "expanded_slices": {},
    "refresh_frequency": 0,
    "default_filters": "{}",
    "color_scheme": "supersetColors",
    "label_colors": {},
    "shared_label_colors": {},
    "cross_filters_enabled": True,
}


def build_position(charts: Sequence[tuple[int, str]], title: str) -> dict[str, Any]:
    """Build a Superset v2 ``position_json`` tree for a two-column dashboard.

    ``charts`` is ``(chart_id, chart_name)`` in display order.  Two charts per
    row keeps every chart readable at 1080p without horizontal scrolling, which
    is the layout reviewers actually use.
    """
    position: dict[str, Any] = {
        "DASHBOARD_VERSION_KEY": "v2",
        "ROOT_ID": {
            "type": "ROOT",
            "id": "ROOT_ID",
            "children": ["GRID_ID"],
            "parents": [],
        },
        "GRID_ID": {
            "type": "GRID",
            "id": "GRID_ID",
            "children": [],
            "parents": ["ROOT_ID"],
        },
        "HEADER_ID": {"type": "HEADER", "id": "HEADER_ID", "meta": {"text": title}},
    }
    for row_index in range(0, len(charts), 2):
        pair = charts[row_index : row_index + 2]
        row_id = f"ROW-{row_index // 2 + 1}"
        position["GRID_ID"]["children"].append(row_id)
        position[row_id] = {
            "type": "ROW",
            "id": row_id,
            "children": [],
            "parents": ["ROOT_ID", "GRID_ID"],
            "meta": {"background": "BACKGROUND_TRANSPARENT"},
        }
        width = 12 if len(pair) == 1 else 6
        for chart_id, chart_name in pair:
            component_id = f"CHART-{chart_id}"
            position[row_id]["children"].append(component_id)
            position[component_id] = {
                "type": "CHART",
                "id": component_id,
                "children": [],
                "parents": ["ROOT_ID", "GRID_ID", row_id],
                "meta": {
                    "chartId": chart_id,
                    "height": 50,
                    "sliceName": chart_name,
                    "uuid": _stable_uuid(f"component:{component_id}"),
                    "width": width,
                },
            }
    return position


# ---------------------------------------------------------------------------
# REST client
# ---------------------------------------------------------------------------


class SupersetApiError(RuntimeError):
    """Raised when Superset answers with an error we cannot recover from."""


@dataclass
class SupersetClient:
    """Minimal, typed wrapper over the Superset REST API.

    Only the five endpoints the bootstrap needs are implemented.  The wrapper
    exists so every call gets the same timeout, error message and CSRF header
    handling; scattering ``requests.post`` calls through the script is how
    half-configured dashboards happen.
    """

    base_url: str = DEFAULT_URL
    username: str = DEFAULT_USERNAME
    password: str = DEFAULT_PASSWORD
    timeout: float = 60.0
    session: Any = field(init=False, repr=False)
    access_token: str = field(default="", init=False)
    csrf_token: str = field(default="", init=False)

    def __post_init__(self) -> None:
        import requests

        self.base_url = self.base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

    # -- auth ---------------------------------------------------------------
    def login(self) -> None:
        """Authenticate with username/password and cache the JWT + CSRF token."""
        response = self.post(
            "/api/v1/security/login",
            {
                "username": self.username,
                "password": self.password,
                "provider": "db",
                "refresh": False,
            },
        )
        token = response.get("access_token")
        if not token:
            raise SupersetApiError(
                "Superset login returned no access_token; check "
                "SUPERSET_ADMIN_USERNAME/PASSWORD"
            )
        self.access_token = str(token)
        self.session.headers["Authorization"] = f"Bearer {self.access_token}"
        try:
            csrf = self.get("/api/v1/security/csrf_token/")
            self.csrf_token = str(csrf.get("result", ""))
            if self.csrf_token:
                self.session.headers["X-CSRFToken"] = self.csrf_token
        except SupersetApiError:
            # JWT-authenticated calls do not require CSRF; a missing endpoint
            # (e.g. an auth backend that disables sessions) is not fatal.
            self.csrf_token = ""

    # -- low level ----------------------------------------------------------
    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def post(
        self,
        path: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        import requests

        try:
            response = self.session.post(
                self._url(path),
                data=json.dumps(payload),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise SupersetApiError(f"POST {path} failed: {exc}") from exc
        return self._decode("POST", path, response)

    def put(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        import requests

        try:
            response = self.session.put(
                self._url(path), data=json.dumps(payload), timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise SupersetApiError(f"PUT {path} failed: {exc}") from exc
        return self._decode("PUT", path, response)

    def get(
        self, path: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        import requests

        try:
            response = self.session.get(
                self._url(path), params=params, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise SupersetApiError(f"GET {path} failed: {exc}") from exc
        return self._decode("GET", path, response)

    @staticmethod
    def _decode(method: str, path: str, response: Any) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            payload = {"raw": response.text[:500]}
        if response.status_code >= 400:
            message = ""
            if isinstance(payload, dict):
                message = str(payload.get("message", ""))
            raise SupersetApiError(
                f"{method} {path} -> HTTP {response.status_code}: {message or payload}"
            )
        return payload if isinstance(payload, dict) else {"result": payload}

    # -- object lookups -----------------------------------------------------
    def find_one(self, path: str, column: str, value: str) -> dict[str, Any] | None:
        """Return the first object whose ``column`` equals ``value``."""
        query = {
            "filters": [{"col": column, "op": "eq", "value": value}],
            "page_size": 100,
        }
        payload = self.get(path, params={"q": json.dumps(query)})
        result = payload.get("result", [])
        if isinstance(result, list) and result:
            return result[0] if isinstance(result[0], dict) else None
        return None


# ---------------------------------------------------------------------------
# Idempotent ensure_* operations
# ---------------------------------------------------------------------------


def ensure_database(client: SupersetClient) -> int:
    """Create (or update) the DuckDB database connection and return its id."""
    existing = client.find_one("/api/v1/database/", "database_name", DATABASE_NAME)
    payload = {
        "database_name": DATABASE_NAME,
        "sqlalchemy_uri": DATABASE_URI,
        "expose_in_sqllab": True,
        "allow_run_async": False,
        "allow_ctas": False,
        "allow_cvas": False,
        "allow_dml": False,
        "allow_file_upload": False,
        "extra": json.dumps(
            {"metadata_params": {}, "engine_params": {}, "schemas_allowed_for_file_upload": []}
        ),
    }
    if existing:
        database_id = int(existing["id"])
        client.put(f"/api/v1/database/{database_id}", payload)
        print(f"[superset] database updated: {DATABASE_NAME} (id={database_id})")
    else:
        created = client.post("/api/v1/database/", payload)
        database_id = int(created["id"])
        print(f"[superset] database created: {DATABASE_NAME} (id={database_id})")
    return database_id


def ensure_dataset(
    client: SupersetClient, database_id: int, spec: Mapping[str, Any]
) -> int:
    """Create (or update) one virtual dataset and return its id."""
    table_name = str(spec["table_name"])
    existing = client.find_one("/api/v1/dataset/", "table_name", table_name)
    payload = {
        "database": database_id,
        "table_name": table_name,
        "sql": spec["sql"],
        "description": spec.get("description", ""),
        "is_managed_externally": False,
    }
    if existing:
        dataset_id = int(existing["id"])
        # The owning database cannot be changed on update; every other field can.
        update = {key: value for key, value in payload.items() if key != "database"}
        client.put(f"/api/v1/dataset/{dataset_id}", update)
        print(f"[superset] dataset updated: {table_name} (id={dataset_id})")
    else:
        created = client.post("/api/v1/dataset/", payload)
        dataset_id = int(created["id"])
        print(f"[superset] dataset created: {table_name} (id={dataset_id})")
    return dataset_id


def chart_payload(
    spec: Mapping[str, Any], dataset_id: int
) -> dict[str, Any]:
    """Assemble the Chart API body, injecting the resolved datasource."""
    params = dict(spec["params"])
    params["datasource"] = f"{dataset_id}__table"
    params["viz_type"] = spec["viz_type"]
    return {
        "slice_name": spec["slice_name"],
        "viz_type": spec["viz_type"],
        "datasource_id": dataset_id,
        "datasource_type": "table",
        "params": json.dumps(params, sort_keys=True),
        "description": spec.get("description", ""),
        "cache_timeout": None,
    }


def ensure_chart(
    client: SupersetClient,
    spec: Mapping[str, Any],
    dataset_ids: Mapping[str, int],
    dashboard_ids: Mapping[str, int],
) -> int:
    """Create (or update) one chart and link it to its dashboards."""
    dataset_id = dataset_ids[str(spec["dataset"])]
    payload = chart_payload(spec, dataset_id)
    existing = client.find_one(
        "/api/v1/chart/", "slice_name", str(spec["slice_name"])
    )
    if existing:
        chart_id = int(existing["id"])
        client.put(f"/api/v1/chart/{chart_id}", payload)
        action = "updated"
    else:
        created = client.post("/api/v1/chart/", payload)
        chart_id = int(created["id"])
        action = "created"
    # Chart -> dashboard association lives on the chart resource in Superset 4.
    linked = [
        dashboard_ids[slug]
        for slug in _dashboards_containing(str(spec["slice_name"]))
        if slug in dashboard_ids
    ]
    if linked:
        client.put(f"/api/v1/chart/{chart_id}", {"dashboards": linked})
    print(f"[superset] chart {action}: {spec['slice_name']} (id={chart_id})")
    return chart_id


def ensure_dashboard(
    client: SupersetClient,
    spec: Mapping[str, Any],
    chart_ids: Mapping[str, int],
) -> int:
    """Create (or update) one dashboard with its validated chart layout."""
    chart_pairs = [
        (chart_ids[name], name) for name in spec["charts"] if name in chart_ids
    ]
    position = build_position(chart_pairs, str(spec["dashboard_title"]))
    payload = {
        "dashboard_title": spec["dashboard_title"],
        "slug": spec["slug"],
        "description": spec.get("description", ""),
        "published": True,
        "position_json": json.dumps(position, sort_keys=True),
        "json_metadata": json.dumps(DASHBOARD_METADATA, sort_keys=True),
        "css": "",
    }
    existing = client.find_one(
        "/api/v1/dashboard/", "dashboard_title", str(spec["dashboard_title"])
    )
    if existing:
        dashboard_id = int(existing["id"])
        client.put(f"/api/v1/dashboard/{dashboard_id}", payload)
        action = "updated"
    else:
        created = client.post("/api/v1/dashboard/", payload)
        dashboard_id = int(created["id"])
        action = "created"
    print(
        f"[superset] dashboard {action}: {spec['dashboard_title']} "
        f"(id={dashboard_id}, {len(chart_pairs)} charts)"
    )
    return dashboard_id


def _dashboards_containing(chart_name: str) -> Iterable[str]:
    """Return the dashboard slugs that reference ``chart_name``."""
    return [
        str(dashboard["slug"])
        for dashboard in DASHBOARDS
        if chart_name in dashboard["charts"]
    ]


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def wait_for_superset(
    base_url: str = DEFAULT_URL, wait_seconds: float = 600.0, poll_seconds: float = 3.0
) -> None:
    """Block until ``/health`` answers, so the bootstrap is not racing gunicorn.

    The webserver starts the bootstrap in the background before gunicorn binds
    the port, so this wait is mandatory in the compose stack.
    """
    import requests

    deadline = time.monotonic() + max(0.0, wait_seconds)
    url = f"{base_url.rstrip('/')}/health"
    last_error = "no attempt"
    while time.monotonic() < deadline:
        try:
            response = requests.get(url, timeout=5)
            if response.status_code < 400:
                print(f"[superset] webserver healthy at {url}")
                return
            last_error = f"HTTP {response.status_code}"
        except requests.RequestException as exc:
            last_error = exc.__class__.__name__
        time.sleep(poll_seconds)
    raise SupersetApiError(
        f"Superset did not become healthy at {url} within {wait_seconds:.0f}s "
        f"({last_error})"
    )


def bootstrap(client: SupersetClient) -> dict[str, int]:
    """Apply the whole spec and return a summary of created object counts."""
    client.login()
    database_id = ensure_database(client)
    dataset_ids = {
        str(spec["table_name"]): ensure_dataset(client, database_id, spec)
        for spec in DATASETS
    }
    # Dashboards must exist before charts can be linked to them.
    dashboard_ids = {
        str(spec["slug"]): ensure_dashboard(client, spec, {}) for spec in DASHBOARDS
    }
    chart_ids: dict[str, int] = {
        str(spec["slice_name"]): ensure_chart(
            client, spec, dataset_ids, dashboard_ids
        )
        for spec in CHARTS
    }
    # Re-apply the layout now that real chart ids exist.
    for spec in DASHBOARDS:
        dashboard_ids[str(spec["slug"])] = ensure_dashboard(client, spec, chart_ids)
    return {
        "databases": 1,
        "datasets": len(dataset_ids),
        "charts": len(chart_ids),
        "dashboards": len(dashboard_ids),
    }


def describe_spec() -> dict[str, Any]:
    """Return the spec as plain data (used by ``--dry-run`` and the zip build)."""
    return {
        "database": {"database_name": DATABASE_NAME, "sqlalchemy_uri": DATABASE_URI},
        "datasets": list(DATASETS),
        "charts": list(CHARTS),
        "dashboards": list(DASHBOARDS),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point used by the compose bootstrap and by operators."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL, help="Superset base URL")
    parser.add_argument("--username", default=DEFAULT_USERNAME)
    parser.add_argument("--password", default=DEFAULT_PASSWORD)
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=0.0,
        help="Wait for /health before bootstrapping (compose uses 600).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the declarative spec and exit without touching Superset.",
    )
    args = parser.parse_args(argv)

    if args.dry_run:
        print(json.dumps(describe_spec(), indent=2, sort_keys=True))
        return 0

    if args.wait_seconds > 0:
        wait_for_superset(args.url, args.wait_seconds)
    client = SupersetClient(
        base_url=args.url, username=args.username, password=args.password
    )
    summary = bootstrap(client)
    print(
        "[superset] bootstrap complete: "
        + ", ".join(f"{value} {key}" for key, value in summary.items())
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - requires a live Superset
    raise SystemExit(main())
