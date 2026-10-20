"""Single, idempotent entry point for every NYC TLC BI artefact.

``python -m bi_analytics.build_bi_assets`` does seven things, in order:

1. waits for the data contract to be final (:func:`bi_analytics._wait.wait_for_fresh_marts`);
2. loads the live schema (CSV headers, DuckDB catalogue, KPI snapshot);
3. validates every column referenced by Tableau, Superset, TMDL and DAX and
   aborts with the *exact* missing column instead of emitting a plausible lie;
4. regenerates the tool-agnostic semantic layer from that schema;
5. regenerates the Power BI TMDL model and DAX catalogue from the same contract;
6. regenerates the Tableau workbook and the Superset import bundle;
7. prints a summary of every artefact with its byte size and exits non-zero on
   any failure.

Why generation instead of hand-maintained files?
    Three tools, one data contract.  If the contract changes and one artefact is
    edited by hand, dashboards silently lie.  Everything here is derived from
    ``data/processed/marts/marts_manifest.json`` plus the DuckDB catalogue, so a
    rebuild after a pipeline change either succeeds with consistent artefacts or
    fails loudly on the column that moved.

Idempotency
-----------
* No wall-clock timestamps: the only ``generated_at`` values are the mart build
  timestamp recorded in ``marts_manifest.json``.
* All identifiers (lineage tags, uuids, zip members) are deterministic.
* Files are rewritten only when their bytes change, so a no-op rebuild leaves
  mtimes and downstream incremental builds untouched.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from bi_analytics._wait import (
    MARTS_DIR,
    WAREHOUSE_PATH,
    MartReadiness,
    MartReadinessError,
    wait_for_fresh_marts,
)
from bi_analytics.superset import init_superset
from bi_analytics.tableau import build_tableau_assets

# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
BI_ROOT: Path = PROJECT_ROOT / "bi_analytics"
POWERBI_DIR: Path = BI_ROOT / "powerbi"
SEMANTIC_LAYER_PATH: Path = BI_ROOT / "semantic_layer.yml"
DAX_PATH: Path = POWERBI_DIR / "dax_measures.dax"
DAX_TMDL_PATH: Path = POWERBI_DIR / "dax_measures.tmdl"
TMDL_MODEL_DIR: Path = POWERBI_DIR / "NYC_TLC_SemanticModel"
TMDL_TABLES_DIR: Path = TMDL_MODEL_DIR / "tables"
SUPERSET_DIR: Path = BI_ROOT / "superset"
SUPERSET_ZIP_PATH: Path = SUPERSET_DIR / "dashboard_export.zip"
TABLEAU_PATH: Path = BI_ROOT / "tableau" / build_tableau_assets.WORKBOOK_NAME
LOD_DOC_PATH: Path = BI_ROOT / "tableau" / build_tableau_assets.LOD_DOC_NAME

#: Deterministic uuid namespace for every generated identifier.
UUID_NAMESPACE = uuid.UUID("0e6f5d3c-9a4b-4f2e-8d1c-7b5a3f9e2d10")

#: Power BI format strings used by the generated measures/columns.
FMT_COUNT = "#,0"
FMT_CURRENCY = "$#,##0.00"
FMT_CURRENCY_WHOLE = "$#,##0"
FMT_RATE = "0.0%"
FMT_DECIMAL = "0.000"
FMT_DECIMAL4 = "0.0000"
FMT_ONE_DECIMAL = "0.0"


class ContractError(RuntimeError):
    """Raised when an artefact references a column the data does not expose."""


# ---------------------------------------------------------------------------
# Power BI model specification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PbiColumn:
    """One TMDL column: name, storage type, display format, summarisation."""

    name: str
    data_type: str  # int64 | double | string | boolean | dateTime
    format_string: str | None = None
    summarize_by: str = "none"
    description: str = ""


@dataclass(frozen=True)
class PbiTable:
    """One table in the semantic model.

    ``mart`` is the CSV the partition loads; ``None`` means the table is
    authored in DAX/M (Calendar, What-If scenario).
    """

    name: str
    mart: str | None
    description: str
    columns: tuple[PbiColumn, ...]
    partition: str = "m"  # "m" | "calculated"


@dataclass(frozen=True)
class PbiMeasure:
    """A DAX measure with everything TMDL and the ``.dax`` catalogue need."""

    table: str
    name: str
    expression: str
    format_string: str
    display_folder: str
    description: str


def col(
    name: str,
    data_type: str,
    format_string: str | None = None,
    summarize_by: str = "none",
) -> PbiColumn:
    """Small constructor so the table specs stay readable."""
    return PbiColumn(name, data_type, format_string, summarize_by)


PBI_TABLES: tuple[PbiTable, ...] = (
    PbiTable(
        name="ZoneScores",
        mart="zone_scores.csv",
        description="Zone-level demand, pay, deadhead and composite score.",
        columns=(
            col("pu_location_id", "int64", "0"),
            col("zone", "string"),
            col("borough", "string"),
            col("total_trips", "int64", FMT_COUNT, "sum"),
            col("driver_pay_total", "double", FMT_CURRENCY, "sum"),
            col("tips_total", "double", FMT_CURRENCY, "sum"),
            col("base_pay_total", "double", FMT_CURRENCY, "sum"),
            col("trip_minutes_total", "double", FMT_COUNT, "sum"),
            col("trip_miles_total", "double", FMT_COUNT, "sum"),
            col("avg_speed_mph", "double", FMT_ONE_DECIMAL),
            col("avg_revenue_per_min", "double", FMT_DECIMAL4),
            col("expected_deadhead_mins", "double", FMT_ONE_DECIMAL),
            col("p90_approach_mins", "double", FMT_ONE_DECIMAL),
            col("p_no_trip_within_10min", "double", FMT_RATE),
            col("pickups_per_hour", "double", FMT_ONE_DECIMAL),
            col("avg_tip_ratio", "double", FMT_RATE),
            col("earnings_per_working_hour", "double", FMT_CURRENCY),
            col("composite_score", "double", FMT_DECIMAL),
            col("zone_rank", "int64", "0"),
            col("wait_rank", "int64", "0"),
            col("is_nyc_zone", "boolean"),
            col("eligible_for_ranking", "boolean"),
        ),
    ),
    PbiTable(
        name="DailyDemand",
        mart="daily_demand.csv",
        description="Daily citywide trips, pay and Central Park weather.",
        columns=(
            col("date_key", "dateTime", "yyyy-mm-dd"),
            col("trips", "int64", FMT_COUNT, "sum"),
            col("driver_pay", "double", FMT_CURRENCY, "sum"),
            col("avg_revenue_per_min", "double", FMT_DECIMAL4),
            col("avg_speed_mph", "double", FMT_ONE_DECIMAL),
            col("avg_precipitation_mm", "double", FMT_ONE_DECIMAL),
            col("avg_temperature_c", "double", FMT_ONE_DECIMAL),
            col("any_precipitation", "double", "0"),
            col("is_weekend", "double", "0"),
        ),
    ),
    PbiTable(
        name="PlatformEconomics",
        mart="platform_economics.csv",
        description="Unit economics per platform; take rate is null for street hail.",
        columns=(
            col("platform", "string"),
            col("service_type", "string"),
            col("trips", "int64", FMT_COUNT, "sum"),
            col("base_fare", "double", FMT_CURRENCY, "sum"),
            col("tips", "double", FMT_CURRENCY, "sum"),
            col("driver_pay", "double", FMT_CURRENCY, "sum"),
            col("platform_gross", "double", FMT_CURRENCY, "sum"),
            col("take_rate", "double", FMT_RATE),
            col("avg_revenue_per_min", "double", FMT_DECIMAL4),
            col("implied_hourly_usd", "double", FMT_CURRENCY),
            col("avg_approach_minutes", "double", FMT_ONE_DECIMAL),
            col("avg_tip_ratio", "double", FMT_RATE),
        ),
    ),
    PbiTable(
        name="TakeRateSensitivity",
        mart="take_rate_sensitivity.csv",
        description="Net driver income surface across take rate and utilisation.",
        columns=(
            col("take_rate", "double", "0.00"),
            col("utilisation", "double", FMT_RATE),
            col("gross_booking_per_hour_usd", "double", FMT_CURRENCY),
            col("driver_gross_per_hour_usd", "double", FMT_CURRENCY),
            col("vehicle_variable_cost_per_hour_usd", "double", FMT_CURRENCY),
            col("net_hourly_usd", "double", FMT_CURRENCY),
            col("net_weekly_40h_usd", "double", FMT_CURRENCY),
        ),
    ),
    PbiTable(
        name="HeatmapDowHour",
        mart="heatmap_dow_hour.csv",
        description="Citywide day-of-week x hour demand and revenue grid.",
        columns=(
            col("pickup_dow", "int64", "0"),
            col("day_name", "string"),
            col("pickup_hour", "int64", "0"),
            col("trips", "int64", FMT_COUNT, "sum"),
            col("avg_speed_mph", "double", FMT_ONE_DECIMAL),
            col("avg_revenue_per_min", "double", FMT_DECIMAL4),
            col("implied_hourly_usd", "double", FMT_CURRENCY),
        ),
    ),
    PbiTable(
        name="BoroughSummary",
        mart="borough_summary.csv",
        description="Borough-level aggregation across all services.",
        columns=(
            col("borough", "string"),
            col("trips", "int64", FMT_COUNT, "sum"),
            col("driver_pay", "double", FMT_CURRENCY, "sum"),
            col("tips", "double", FMT_CURRENCY, "sum"),
            col("avg_revenue_per_min", "double", FMT_DECIMAL4),
            col("avg_speed_mph", "double", FMT_ONE_DECIMAL),
            col("avg_tip_ratio", "double", FMT_RATE),
        ),
    ),
    PbiTable(
        name="KpiTable",
        mart="kpi_table.csv",
        description=(
            "Published headline KPIs with bilingual labels. Metrics surfaced by "
            "measures: total_passenger_spend_usd, avg_fare_usd, "
            "deadhead_share_of_working_time (approach-only lower bound) and "
            "utilisation_assumption_for_modelling."
        ),
        columns=(
            col("metric", "string"),
            col("label_en", "string"),
            col("label_es", "string"),
            col("value", "double", "#,0.00"),
            col("unit", "string"),
        ),
    ),
    PbiTable(
        name="UnitEconomics",
        mart="unit_economics.csv",
        description="Net weekly and annual income per drivetrain and hour load.",
        columns=(
            col("vehicle_code", "string"),
            col("vehicle_en", "string"),
            col("vehicle_es", "string"),
            col("weekly_hours", "int64", "0"),
            col("net_hourly_usd", "double", FMT_CURRENCY),
            col("net_weekly_usd", "double", FMT_CURRENCY),
            col("net_annual_usd", "double", FMT_CURRENCY_WHOLE),
        ),
    ),
    PbiTable(
        name="Calendar",
        mart=None,
        description=(
            "Date dimension for time intelligence over the four sampled months. "
            "Is Data Month marks the months that actually carry trips."
        ),
        columns=(
            col("Date", "dateTime", "yyyy-mm-dd"),
            col("Year", "int64", "0"),
            col("Month Number", "int64", "0"),
            col("Month Start", "dateTime", "yyyy-mm"),
            col("Month Name", "string"),
            col("Day Name", "string"),
            col("Is Weekend", "boolean"),
            col("Is Data Month", "boolean"),
        ),
        partition="m",
    ),
    PbiTable(
        name="Take Rate Scenario",
        mart=None,
        description="What-If parameter: take rate from 15% to 45% in 1-point steps.",
        columns=(
            col("Take Rate Scenario", "double", "0.00"),
        ),
        partition="calculated",
    ),
)

#: Tables whose partitions are M expressions over the mart folder.
PBI_MART_TABLES: Mapping[str, str] = {
    table.name: table.mart
    for table in PBI_TABLES
    if table.mart is not None
}

PBI_MEASURES: tuple[PbiMeasure, ...] = (
    # -- Demand --------------------------------------------------------------
    PbiMeasure(
        table="ZoneScores",
        name="Total Trips",
        expression="SUM ( 'ZoneScores'[total_trips] )",
        format_string=FMT_COUNT,
        display_folder="01 Demand",
        description="Trips captured by the zone fact across all services.",
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Ranked Zones",
        expression=(
            "CALCULATE ( COUNTROWS ( 'ZoneScores' ), "
            "'ZoneScores'[eligible_for_ranking] = TRUE )"
        ),
        format_string=FMT_COUNT,
        display_folder="01 Demand",
        description="Zones that pass the TLC ranking-eligibility rule.",
    ),
    # -- Driver pay ----------------------------------------------------------
    PbiMeasure(
        table="ZoneScores",
        name="Total Driver Pay",
        expression="SUM ( 'ZoneScores'[driver_pay_total] )",
        format_string=FMT_CURRENCY_WHOLE,
        display_folder="02 Driver Pay",
        description="Driver pay, net of platform commission, in USD.",
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Total Tips",
        expression="SUM ( 'ZoneScores'[tips_total] )",
        format_string=FMT_CURRENCY_WHOLE,
        display_folder="02 Driver Pay",
        description="Tips recorded on the same trips as Total Driver Pay.",
    ),
    PbiMeasure(
        table="KpiTable",
        name="Total Passenger Spend",
        expression=(
            "CALCULATE ( SUM ( 'KpiTable'[value] ), "
            "'KpiTable'[metric] = \"total_passenger_spend_usd\" )"
        ),
        format_string=FMT_CURRENCY_WHOLE,
        display_folder="02 Driver Pay",
        description=(
            "Citywide passenger spend taken from the published KPI snapshot, not "
            "recomputed from a partial mart."
        ),
    ),
    PbiMeasure(
        table="KpiTable",
        name="Citywide Avg Fare",
        expression=(
            "CALCULATE ( SUM ( 'KpiTable'[value] ), "
            "'KpiTable'[metric] = \"avg_fare_usd\" )"
        ),
        format_string=FMT_CURRENCY,
        display_folder="02 Driver Pay",
        description="Average base fare per trip from the published KPI snapshot.",
    ),
    # -- Productivity --------------------------------------------------------
    PbiMeasure(
        table="ZoneScores",
        name="Avg Revenue per Minute",
        expression=(
            "DIVIDE (\n"
            "    SUMX ( 'ZoneScores', 'ZoneScores'[avg_revenue_per_min] * 'ZoneScores'[total_trips] ),\n"
            "    [Total Trips]\n"
            ")"
        ),
        format_string=FMT_DECIMAL4,
        display_folder="03 Productivity",
        description=("Trip-weighted average of zone revenue per minute; reconciles "
            "with the published revenue-per-minute KPI."),
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Avg Revenue per Mile",
        expression=(
            "DIVIDE ( [Total Driver Pay], SUM ( 'ZoneScores'[trip_miles_total] ) )"
        ),
        format_string="$#,##0.00",
        display_folder="03 Productivity",
        description="Driver pay per mile driven with a passenger on board.",
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Earnings per Working Hour",
        expression=(
            "DIVIDE (\n"
            "    [Total Driver Pay],\n"
            "    DIVIDE (\n"
            "        SUM ( 'ZoneScores'[trip_minutes_total] )\n"
            "            + SUMX (\n"
            "                'ZoneScores',\n"
            "                'ZoneScores'[expected_deadhead_mins] * 'ZoneScores'[total_trips]\n"
            "            ),\n"
            "        60\n"
            "    )\n"
            ")"
        ),
        format_string=FMT_CURRENCY,
        display_folder="03 Productivity",
        description=(
            "Driver pay divided by productive plus measured approach hours. "
            "Approach time is a lower bound on deadhead, so this is an upper-bound "
            "estimate of true working-hour earnings; it matches the published KPI."
        ),
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Avg Speed MPH",
        expression=(
            "DIVIDE (\n"
            "    SUMX ( 'ZoneScores', 'ZoneScores'[avg_speed_mph] * 'ZoneScores'[total_trips] ),\n"
            "    [Total Trips]\n"
            ")"
        ),
        format_string=FMT_ONE_DECIMAL,
        display_folder="03 Productivity",
        description=("Trip-weighted average of zone speed; reconciles with the published "
            "average-speed KPI."),
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Avg Trip Duration (min)",
        expression="DIVIDE ( SUM ( 'ZoneScores'[trip_minutes_total] ), [Total Trips] )",
        format_string=FMT_ONE_DECIMAL,
        display_folder="03 Productivity",
        description="Average trip duration in minutes across the selected zones.",
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Avg Tip Ratio",
        expression=(
            "DIVIDE (\n"
            "    SUMX ( 'ZoneScores', 'ZoneScores'[avg_tip_ratio] * 'ZoneScores'[total_trips] ),\n"
            "    [Total Trips]\n"
            ")"
        ),
        format_string=FMT_RATE,
        display_folder="02 Driver Pay",
        description=(
            "Trip-weighted average of the zone tip ratio. The citywide published "
            "ratio (tips / base fare) lives in the KPI table."
        ),
    ),
    # -- Pareto --------------------------------------------------------------
    PbiMeasure(
        table="ZoneScores",
        name="Zone Revenue Rank",
        expression=(
            "RANKX ( ALL ( 'ZoneScores'[zone] ), [Total Driver Pay], , DESC, DENSE )"
        ),
        format_string="#,0",
        display_folder="04 Pareto",
        description="Dense rank of zones by driver pay, recomputed per filter.",
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Cumulative Zone Revenue Share",
        expression=(
            "VAR CurrentRank = [Zone Revenue Rank]\n"
            "VAR TotalRevenue = CALCULATE ( [Total Driver Pay], ALL ( 'ZoneScores'[zone] ) )\n"
            "VAR CumulativeRevenue =\n"
            "    SUMX (\n"
            "        FILTER (\n"
            "            ALL ( 'ZoneScores'[zone] ),\n"
            "            [Zone Revenue Rank] <= CurrentRank\n"
            "        ),\n"
            "        [Total Driver Pay]\n"
            "    )\n"
            "RETURN\n"
            "    DIVIDE ( CumulativeRevenue, TotalRevenue )"
        ),
        format_string=FMT_RATE,
        display_folder="04 Pareto",
        description=(
            "Running share of driver pay from the top zone down to the current "
            "one; the Pareto curve in a single measure."
        ),
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Zones for 80% of Revenue",
        expression=(
            "COUNTROWS (\n"
            "    FILTER (\n"
            "        ALL ( 'ZoneScores'[zone] ),\n"
            "        [Cumulative Zone Revenue Share] <= 0.8\n"
            "    )\n"
            ")\n"
            "+ 1"
        ),
        format_string=FMT_COUNT,
        display_folder="04 Pareto",
        description=(
            "How many zones are needed to reach 80% of driver pay.  The trailing "
            "+1 counts the zone that crosses the threshold."
        ),
    ),
    PbiMeasure(
        table="ZoneScores",
        name="Pareto 80/20 Flag",
        expression=(
            "IF (\n"
            "    [Cumulative Zone Revenue Share] <= 0.8,\n"
            "    \"Top 80% of revenue\",\n"
            "    \"Long tail\"\n"
            ")"
        ),
        format_string="",
        display_folder="04 Pareto",
        description="Labels each zone as part of the revenue core or the long tail.",
    ),
    # -- Platform take rate --------------------------------------------------
    PbiMeasure(
        table="PlatformEconomics",
        name="Avg Take Rate",
        expression=(
            "CALCULATE (\n"
            "    DIVIDE (\n"
            "        SUM ( 'PlatformEconomics'[platform_gross] )\n"
            "            - SUM ( 'PlatformEconomics'[driver_pay] ),\n"
            "        SUM ( 'PlatformEconomics'[platform_gross] )\n"
            "    ),\n"
            "    'PlatformEconomics'[service_type] = \"hvfhv\"\n"
            ")"
        ),
        format_string=FMT_RATE,
        display_folder="05 Platform",
        description=(
            "Commission retained by platforms, weighted by gross booking so it "
            "is not distorted by platform size."
        ),
    ),
    PbiMeasure(
        table="PlatformEconomics",
        name="Platform Gross Booking",
        expression=(
            "CALCULATE (\n"
            "    SUM ( 'PlatformEconomics'[platform_gross] ),\n"
            "    'PlatformEconomics'[service_type] = \"hvfhv\"\n"
            ")"
        ),
        format_string=FMT_CURRENCY_WHOLE,
        display_folder="05 Platform",
        description="Gross booking value behind the take-rate calculation.",
    ),
    # -- Time intelligence ---------------------------------------------------
    PbiMeasure(
        table="DailyDemand",
        name="Daily Trips",
        expression="SUM ( 'DailyDemand'[trips] )",
        format_string=FMT_COUNT,
        display_folder="06 Time Intelligence",
        description="Trips on the selected days; the base of all time intelligence.",
    ),
    PbiMeasure(
        table="DailyDemand",
        name="Avg Daily Trips",
        expression=(
            "AVERAGEX ( VALUES ( 'DailyDemand'[date_key] ), [Daily Trips] )"
        ),
        format_string=FMT_COUNT,
        display_folder="06 Time Intelligence",
        description="Mean trips per day with data, robust to missing calendar days.",
    ),
    PbiMeasure(
        table="DailyDemand",
        name="Trips MTD",
        expression="TOTALMTD ( [Daily Trips], 'Calendar'[Date] )",
        format_string=FMT_COUNT,
        display_folder="06 Time Intelligence",
        description=(
            "Month-to-date trips.  Accrues from the first day of the selected "
            "month in the date dimension."
        ),
    ),
    PbiMeasure(
        table="DailyDemand",
        name="Trips YoY %",
        expression=(
            "VAR CurrentTrips = [Daily Trips]\n"
            "VAR PriorTrips = CALCULATE ( [Daily Trips], SAMEPERIODLASTYEAR ( 'Calendar'[Date] ) )\n"
            "RETURN\n"
            "    DIVIDE ( CurrentTrips - PriorTrips, PriorTrips )"
        ),
        format_string=FMT_RATE,
        display_folder="06 Time Intelligence",
        description=(
            "Year-over-year change.  The dataset covers a single year, so this "
            "is expected to be blank until a second year is loaded."
        ),
    ),
    PbiMeasure(
        table="DailyDemand",
        name="Trips vs Prior Selected Month",
        expression=(
            "VAR CurrentMonth = MAX ( 'Calendar'[Month Start] )\n"
            "VAR PriorAvailable =\n"
            "    CALCULATE (\n"
            "        MAX ( 'Calendar'[Month Start] ),\n"
            "        REMOVEFILTERS ( 'Calendar' ),\n"
            "        'Calendar'[Is Data Month] = TRUE,\n"
            "        'Calendar'[Month Start] < CurrentMonth\n"
            "    )\n"
            "VAR CurrentTrips = [Daily Trips]\n"
            "VAR PriorTrips =\n"
            "    CALCULATE (\n"
            "        [Daily Trips],\n"
            "        REMOVEFILTERS ( 'Calendar' ),\n"
            "        'Calendar'[Month Start] = PriorAvailable\n"
            "    )\n"
            "RETURN\n"
            "    DIVIDE ( CurrentTrips - PriorTrips, PriorTrips )"
        ),
        format_string=FMT_RATE,
        display_folder="06 Time Intelligence",
        description=(
            "Change against the previous month present in the data.  The four "
            "sampled months are non-contiguous, so this compares Jan to Apr to "
            "Jul to Oct and never invents the missing months."
        ),
    ),
    PbiMeasure(
        table="DailyDemand",
        name="Months with Data",
        expression=(
            "CALCULATE (\n"
            "    DISTINCTCOUNT ( 'Calendar'[Month Start] ),\n"
            "    'Calendar'[Is Data Month] = TRUE\n"
            ")"
        ),
        format_string=FMT_COUNT,
        display_folder="06 Time Intelligence",
        description=(
            "Number of months that actually contain trips; makes the "
            "non-contiguous window explicit instead of hiding it."
        ),
    ),
    # -- Weather elasticity --------------------------------------------------
    PbiMeasure(
        table="DailyDemand",
        name="Avg Daily Revenue per Minute",
        expression="AVERAGE ( 'DailyDemand'[avg_revenue_per_min] )",
        format_string=FMT_DECIMAL4,
        display_folder="07 Weather Elasticity",
        description="Average revenue per minute per day across the selected period.",
    ),
    PbiMeasure(
        table="DailyDemand",
        name="Rain Trips Lift %",
        expression=(
            "VAR RainDays = CALCULATE ( [Avg Daily Trips], 'DailyDemand'[any_precipitation] = 1 )\n"
            "VAR DryDays = CALCULATE ( [Avg Daily Trips], 'DailyDemand'[any_precipitation] = 0 )\n"
            "RETURN\n"
            "    DIVIDE ( RainDays - DryDays, DryDays )"
        ),
        format_string=FMT_RATE,
        display_folder="07 Weather Elasticity",
        description=(
            "Average daily trips on wet days versus dry days.  Compares averages, "
            "not totals, so unequal day counts cannot bias it."
        ),
    ),
    PbiMeasure(
        table="DailyDemand",
        name="Rain Revenue Lift %",
        expression=(
            "VAR RainDays = CALCULATE ( [Avg Daily Revenue per Minute], 'DailyDemand'[any_precipitation] = 1 )\n"
            "VAR DryDays = CALCULATE ( [Avg Daily Revenue per Minute], 'DailyDemand'[any_precipitation] = 0 )\n"
            "RETURN\n"
            "    DIVIDE ( RainDays - DryDays, DryDays )"
        ),
        format_string=FMT_RATE,
        display_folder="07 Weather Elasticity",
        description=(
            "Revenue-per-minute lift on wet days; separates more trips from more "
            "valuable trips."
        ),
    ),
    PbiMeasure(
        table="DailyDemand",
        name="Weather Elasticity (trips per mm)",
        expression=(
            "VAR Regression =\n"
            "    LINESTX (\n"
            "        FILTER ( 'DailyDemand', NOT ISBLANK ( 'DailyDemand'[avg_precipitation_mm] ) ),\n"
            "        'DailyDemand'[trips],\n"
            "        'DailyDemand'[avg_precipitation_mm]\n"
            "    )\n"
            "RETURN\n"
            "    MAXX ( Regression, [Slope1] )"
        ),
        format_string=FMT_ONE_DECIMAL,
        display_folder="07 Weather Elasticity",
        description=(
            "Linear regression slope of daily trips on millimetres of "
            "precipitation: trips gained per extra millimetre of rain."
        ),
    ),
    # -- What-If take rate ---------------------------------------------------
    PbiMeasure(
        table="PlatformEconomics",
        name="HVFHV Driver Pay",
        expression=(
            "CALCULATE (\n"
            "    SUM ( 'PlatformEconomics'[driver_pay] ),\n"
            "    'PlatformEconomics'[service_type] = \"hvfhv\"\n"
            ")"
        ),
        format_string=FMT_CURRENCY_WHOLE,
        display_folder="05 Platform",
        description=(
            "Driver pay on high-volume for-hire trips only; the honest baseline "
            "for the take-rate scenario, because street-hail has no platform."
        ),
    ),
    PbiMeasure(
        table="Take Rate Scenario",
        name="Scenario Take Rate",
        expression=(
            "SELECTEDVALUE ( 'Take Rate Scenario'[Take Rate Scenario], 0.25 )"
        ),
        format_string=FMT_RATE,
        display_folder="08 What-If",
        description="Take rate currently selected on the What-If slicer (25% default).",
    ),
    PbiMeasure(
        table="PlatformEconomics",
        name="Scenario Driver Pay",
        expression=(
            "SUMX (\n"
            "    FILTER (\n"
            "        'PlatformEconomics',\n"
            "        'PlatformEconomics'[service_type] = \"hvfhv\"\n"
            "    ),\n"
            "    'PlatformEconomics'[platform_gross] * ( 1 - [Scenario Take Rate] )\n"
            ")"
        ),
        format_string=FMT_CURRENCY_WHOLE,
        display_folder="08 What-If",
        description=(
            "Driver pay recomputed as gross booking x (1 - scenario take rate); "
            "the counterfactual behind the take-rate policy debate."
        ),
    ),
    PbiMeasure(
        table="PlatformEconomics",
        name="Scenario Driver Pay Delta",
        expression="[Scenario Driver Pay] - [HVFHV Driver Pay]",
        format_string=FMT_CURRENCY_WHOLE,
        display_folder="08 What-If",
        description="USD change in driver pay between the scenario and the observed rate.",
    ),
    PbiMeasure(
        table="TakeRateSensitivity",
        name="Scenario Net Hourly",
        expression=(
            "VAR Rate = [Scenario Take Rate]\n"
            "VAR Utilisation = MEDIAN ( 'TakeRateSensitivity'[utilisation] )\n"
            "RETURN\n"
            "    AVERAGEX (\n"
            "        FILTER (\n"
            "            'TakeRateSensitivity',\n"
            "            ABS ( 'TakeRateSensitivity'[take_rate] - Rate ) < 0.005\n"
            "                && ABS ( 'TakeRateSensitivity'[utilisation] - Utilisation ) < 0.03\n"
            "        ),\n"
            "        'TakeRateSensitivity'[net_hourly_usd]\n"
            "    )"
        ),
        format_string=FMT_CURRENCY,
        display_folder="08 What-If",
        description=(
            "Net hourly driver income read off the real sensitivity surface at "
            "the selected take rate and median utilisation."
        ),
    ),
    PbiMeasure(
        table="TakeRateSensitivity",
        name="Net Hourly Spread",
        expression=(
            "MAX ( 'TakeRateSensitivity'[net_hourly_usd] )\n"
            "- MIN ( 'TakeRateSensitivity'[net_hourly_usd] )"
        ),
        format_string=FMT_CURRENCY,
        display_folder="08 What-If",
        description="Range of net hourly outcomes across the whole surface.",
    ),
    # -- Stated assumptions ---------------------------------------------------
    PbiMeasure(
        table="KpiTable",
        name="Measured Approach-Time Share (deadhead lower bound)",
        expression=(
            "CALCULATE (\n"
            "    SUM ( 'KpiTable'[value] ),\n"
            "    'KpiTable'[metric] = \"deadhead_share_of_working_time\"\n"
            ")"
        ),
        format_string=FMT_RATE,
        display_folder="09 Assumptions",
        description=(
            "Published share of working time spent on request-to-pickup approach. "
            "It is a lower bound on deadhead, not utilisation: 1 minus this value "
            "must never be used as a utilisation rate."
        ),
    ),
    PbiMeasure(
        table="KpiTable",
        name="Modelling Utilisation Assumption",
        expression=(
            "CALCULATE (\n"
            "    SUM ( 'KpiTable'[value] ),\n"
            "    'KpiTable'[metric] = \"utilisation_assumption_for_modelling\"\n"
            ")"
        ),
        format_string=FMT_RATE,
        display_folder="09 Assumptions",
        description=(
            "Utilisation used by the financial model and the sensitivity surface "
            "(62%). Use this, or the TLC's published 53.3% time utilisation, for "
            "any utilisation calculation."
        ),
    ),

    # -- Heatmap / borough ---------------------------------------------------
    PbiMeasure(
        table="HeatmapDowHour",
        name="Peak Cell Revenue per Minute",
        expression="MAX ( 'HeatmapDowHour'[avg_revenue_per_min] )",
        format_string=FMT_DECIMAL4,
        display_folder="01 Demand",
        description="Best day-hour cell by revenue per minute.",
    ),
    PbiMeasure(
        table="BoroughSummary",
        name="Borough Trips",
        expression="SUM ( 'BoroughSummary'[trips] )",
        format_string=FMT_COUNT,
        display_folder="01 Demand",
        description="Trips aggregated at borough grain.",
    ),
)

#: Tables that need a relationship into the date dimension.
PBI_RELATIONSHIPS: tuple[tuple[str, str, str, str], ...] = (
    # (from_table, from_column, to_table, to_column)
    ("DailyDemand", "date_key", "Calendar", "Date"),
)


# ---------------------------------------------------------------------------
# Semantic layer specification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SemanticMetric:
    """A tool-agnostic metric with explicit implementations per tool.

    ``implementations`` is what makes the semantic layer enforceable: the build
    asserts that every declared Power BI measure and Tableau field exists, so a
    contract cannot drift away from the artefacts.
    """

    name: str
    entity: str
    label_en: str
    label_es: str
    formula: str
    unit: str
    aggregation: str
    source_column: str
    description_en: str
    description_es: str
    implementations: Mapping[str, str] = field(default_factory=dict)


SEMANTIC_METRICS: tuple[SemanticMetric, ...] = (
    SemanticMetric(
        "total_trips",
        "fact_zone_score",
        "Total Trips",
        "Viajes totales",
        "SUM(total_trips)",
        "trips",
        "sum",
        "total_trips",
        "Trips completed with a pickup in the zone.",
        "Viajes completados con recogida en la zona.",
        {"powerbi": "Total Trips"},
    ),
    SemanticMetric(
        "total_driver_pay",
        "fact_zone_score",
        "Total Driver Pay",
        "Pago total al conductor",
        "SUM(driver_pay_total)",
        "USD",
        "sum",
        "driver_pay_total",
        "Driver pay net of platform commission.",
        "Pago al conductor neto de la comisión de la plataforma.",
        {"powerbi": "Total Driver Pay"},
    ),
    SemanticMetric(
        "total_tips",
        "fact_zone_score",
        "Total Tips",
        "Propinas totales",
        "SUM(tips_total)",
        "USD",
        "sum",
        "tips_total",
        "Tips recorded on the same trips.",
        "Propinas registradas en los mismos viajes.",
        {"powerbi": "Total Tips"},
    ),
    SemanticMetric(
        "earnings_per_working_hour",
        "fact_zone_score",
        "Earnings per Working Hour",
        "Ingreso por hora trabajada",
        (
            "SUM(driver_pay_total) / "
            "(SUM(trip_minutes_total) + SUM(expected_deadhead_mins * total_trips)) * 60"
        ),
        "USD/hour",
        "ratio",
        "driver_pay_total",
        "Driver pay per hour of working time, deadhead included.",
        "Pago por hora de trabajo, incluido el tiempo muerto.",
        {"powerbi": "Earnings per Working Hour"},
    ),
    SemanticMetric(
        "revenue_per_minute",
        "fact_zone_score",
        "Revenue per Minute",
        "Ingreso por minuto",
        "SUMX(avg_revenue_per_min * total_trips) / SUM(total_trips)",
        "USD/minute",
        "ratio",
        "driver_pay_total",
        "Driver pay per productive minute.",
        "Pago al conductor por minuto productivo.",
        {"powerbi": "Avg Revenue per Minute"},
    ),
    SemanticMetric(
        "revenue_per_mile",
        "fact_zone_score",
        "Revenue per Mile",
        "Ingreso por milla",
        "SUM(driver_pay_total) / SUM(trip_miles_total)",
        "USD/mile",
        "ratio",
        "driver_pay_total",
        "Driver pay per mile driven.",
        "Pago al conductor por milla recorrida.",
        {"powerbi": "Avg Revenue per Mile"},
    ),
    SemanticMetric(
        "avg_speed_mph",
        "fact_zone_score",
        "Average Speed",
        "Velocidad media",
        "SUMX(avg_speed_mph * total_trips) / SUM(total_trips)",
        "mph",
        "ratio",
        "trip_miles_total",
        "Distance-weighted average speed.",
        "Velocidad media ponderada por distancia.",
        {"powerbi": "Avg Speed MPH"},
    ),
    SemanticMetric(
        "avg_tip_ratio",
        "fact_zone_score",
        "Tip Ratio",
        "Ratio de propina",
        "SUMX(avg_tip_ratio * total_trips) / SUM(total_trips)",
        "ratio",
        "ratio",
        "avg_tip_ratio",
        "Tips divided by base fare.",
        "Propinas divididas entre la tarifa base.",
        {"powerbi": "Avg Tip Ratio"},
    ),
        SemanticMetric(
        "passenger_on_board_share_proxy",
        "fact_zone_score",
        "Passenger-On-Board Share (approach proxy)",
        "Proporci\u00f3n de tiempo con pasajero (proxy de aproximaci\u00f3n)",
        (
            "SUM(trip_minutes_total) / "
            "(SUM(trip_minutes_total) + SUM(expected_deadhead_mins * total_trips))"
        ),
        "ratio",
        "ratio",
        "trip_minutes_total",
        (
            "Productive minutes divided by productive plus measured approach "
            "minutes. Approach time is only a lower bound on deadhead, so this is "
            "an upper-bound proxy for passenger-on-board time, not utilisation."
        ),
        (
            "Minutos productivos divididos entre minutos productivos m\u00e1s los "
            "de aproximaci\u00f3n medidos. El tiempo de aproximaci\u00f3n es solo una "
            "cota inferior del deadhead, as\u00ed que es un proxy por exceso del "
            "tiempo con pasajero, no una utilizaci\u00f3n."
        ),
        {"tableau": "Passenger-On-Board Share (approach proxy)"},
    ),
        SemanticMetric(
        "expected_approach_wait",
        "fact_zone_score",
        "Expected Approach Wait (deadhead lower bound)",
        "Espera media hasta la pr\u00f3xima recogida (cota inferior del deadhead)",
        "AVG(expected_deadhead_mins)",
        "minutes",
        "avg",
        "expected_deadhead_mins",
        (
            "Expected minutes from the previous drop-off to the next pickup. It "
            "measures approach time only, so it is a lower bound on total deadhead "
            "(which also includes cruising and repositioning)."
        ),
        (
            "Minutos esperados desde el drop-off anterior hasta la pr\u00f3xima "
            "recogida. Mide solo el tiempo de aproximaci\u00f3n, por lo que es una "
            "cota inferior del deadhead total (que tambi\u00e9n incluye crucero y "
            "reposicionamiento)."
        ),
    ),
    SemanticMetric(
        "p90_approach_minutes",
        "fact_zone_score",
        "P90 Approach Time",
        "Tiempo de aproximación P90",
        "AVG(p90_approach_mins)",
        "minutes",
        "avg",
        "p90_approach_mins",
        "90th percentile approach time across zones.",
        "Percentil 90 del tiempo de aproximación entre zonas.",
    ),
    SemanticMetric(
        "composite_score",
        "fact_zone_score",
        "Composite Zone Score",
        "Puntuación compuesta de zona",
        "AVG(composite_score)",
        "score",
        "avg",
        "composite_score",
        "Weighted score of earnings, tips and demand density.",
        "Puntuación ponderada de ingresos, propinas y densidad de demanda.",
    ),
    SemanticMetric(
        "ranked_zones",
        "fact_zone_score",
        "Ranked Zones",
        "Zonas clasificadas",
        "COUNTROWS(FILTER(fact_zone_score, eligible_for_ranking))",
        "zones",
        "count",
        "eligible_for_ranking",
        "Zones that pass the TLC ranking-eligibility rule.",
        "Zonas que cumplen la regla de elegibilidad del ranking TLC.",
        {"powerbi": "Ranked Zones"},
    ),
    SemanticMetric(
        "zone_revenue_rank",
        "fact_zone_score",
        "Zone Revenue Rank",
        "Ranking de ingresos por zona",
        "RANKX(ALL(zone), SUM(driver_pay_total), DESC)",
        "rank",
        "rank",
        "driver_pay_total",
        "Dense rank of zones by driver pay.",
        "Ranking denso de zonas por pago al conductor.",
        {"powerbi": "Zone Revenue Rank", "tableau": "Zone Revenue Rank"},
    ),
    SemanticMetric(
        "cumulative_revenue_share",
        "fact_zone_score",
        "Cumulative Revenue Share",
        "Proporción acumulada de ingresos",
        "SUMX(zones_ranked_le_current, SUM(driver_pay_total)) / SUM(driver_pay_total)",
        "ratio",
        "cumulative",
        "driver_pay_total",
        "Running share of revenue from the top zone down.",
        "Proporción acumulada de ingresos desde la zona líder hacia abajo.",
        {
            "powerbi": "Cumulative Zone Revenue Share",
            "tableau": "Cumulative Revenue Share",
        },
    ),
    SemanticMetric(
        "zones_for_80pct_revenue",
        "fact_zone_score",
        "Zones for 80% of Revenue",
        "Zonas que generan el 80% de los ingresos",
        "COUNTROWS(FILTER(zones, cumulative_revenue_share <= 0.8)) + 1",
        "zones",
        "count",
        "driver_pay_total",
        "Pareto count: zones needed to reach 80% of driver pay.",
        "Conteo de Pareto: zonas necesarias para el 80% del pago.",
        {"powerbi": "Zones for 80% of Revenue"},
    ),
    SemanticMetric(
        "borough_revenue_share",
        "fact_zone_score",
        "Share of Borough Revenue",
        "Proporción de ingresos del borough",
        "SUM(driver_pay_total) / FIXED_SUM(driver_pay_total BY borough)",
        "ratio",
        "ratio",
        "driver_pay_total",
        "Zone revenue normalised against its borough.",
        "Ingresos de la zona normalizados contra su borough.",
        {"tableau": "Share of Borough Revenue"},
    ),
    SemanticMetric(
        "borough_pay_premium",
        "fact_zone_score",
        "Pay Premium vs Borough",
        "Prima salarial frente al borough",
        "avg_driver_pay / FIXED_AVG(avg_driver_pay BY borough)",
        "multiplier",
        "ratio",
        "avg_driver_pay",
        "Zone pay relative to the borough benchmark.",
        "Pago de la zona respecto a la referencia del borough.",
        {"tableau": "Pay Premium vs Borough"},
    ),
    SemanticMetric(
        "wage_gap",
        "fact_zone_score",
        "Wage Gap to Target",
        "Brecha salarial frente al objetivo",
        "earnings_per_working_hour - parameter('Minimum Hourly Wage')",
        "USD/hour",
        "difference",
        "earnings_per_working_hour",
        "Distance from the driver's reservation wage parameter.",
        "Distancia respecto al salario de reserva del conductor.",
        {"tableau": "Wage Gap to Target"},
    ),
    SemanticMetric(
        "avg_take_rate",
        "platform_economics",
        "Avg Take Rate",
        "Take-rate medio",
        "(SUM(platform_gross) - SUM(driver_pay)) / SUM(platform_gross) "
        "WHERE service_type = 'hvfhv'",
        "ratio",
        "ratio",
        "platform_gross",
        "Gross-booking-weighted platform commission.",
        "Comisión de plataforma ponderada por reserva bruta.",
        {"powerbi": "Avg Take Rate"},
    ),
    SemanticMetric(
        "platform_gross_booking",
        "platform_economics",
        "Platform Gross Booking",
        "Reserva bruta de la plataforma",
        "SUM(platform_gross) WHERE service_type = 'hvfhv'",
        "USD",
        "sum",
        "platform_gross",
        "Gross booking value before the platform commission.",
        "Valor bruto de la reserva antes de la comisión.",
        {"powerbi": "Platform Gross Booking"},
    ),
    SemanticMetric(
        "scenario_driver_pay",
        "platform_economics",
        "Scenario Driver Pay",
        "Pago al conductor en el escenario",
        "SUMX(platform_gross * (1 - scenario_take_rate)) "
        "WHERE service_type = 'hvfhv'",
        "USD",
        "sum",
        "platform_gross",
        "Driver pay under the What-If take-rate parameter.",
        "Pago al conductor bajo el parámetro de take-rate simulado.",
        {"powerbi": "Scenario Driver Pay"},
    ),
    SemanticMetric(
        "scenario_driver_pay_delta",
        "platform_economics",
        "Scenario Driver Pay Delta",
        "Variación del pago en el escenario",
        "scenario_driver_pay - hvfhv_driver_pay",
        "USD",
        "difference",
        "platform_gross",
        "USD change between the scenario and the observed take rate.",
        "Cambio en USD entre el escenario y el take-rate observado.",
        {"powerbi": "Scenario Driver Pay Delta"},
    ),
    SemanticMetric(
        "hvfhv_driver_pay",
        "platform_economics",
        "HVFHV Driver Pay",
        "Pago al conductor HVFHV",
        "SUM(driver_pay) WHERE service_type = 'hvfhv'",
        "USD",
        "sum",
        "driver_pay",
        "Driver pay on platform trips only, the take-rate scenario baseline.",
        "Pago al conductor solo en viajes de plataforma, base del escenario de take-rate.",
        {"powerbi": "HVFHV Driver Pay"},
    ),
    SemanticMetric(
        "scenario_net_hourly",
        "take_rate_sensitivity",
        "Scenario Net Hourly",
        "Ingreso neto horario en el escenario",
        "AVG(net_hourly_usd AT scenario_take_rate, median utilisation)",
        "USD/hour",
        "avg",
        "net_hourly_usd",
        "Net hourly income read from the sensitivity surface at the scenario rate.",
        "Ingreso neto horario leído de la superficie de sensibilidad al take-rate simulado.",
        {"powerbi": "Scenario Net Hourly"},
    ),
    SemanticMetric(
        "daily_trips",
        "daily_demand",
        "Daily Trips",
        "Viajes diarios",
        "SUM(trips)",
        "trips",
        "sum",
        "trips",
        "Trips per calendar day.",
        "Viajes por día natural.",
        {"powerbi": "Daily Trips"},
    ),
    SemanticMetric(
        "trips_mtd",
        "daily_demand",
        "Trips MTD",
        "Viajes del mes en curso",
        "TOTALMTD(SUM(trips), Calendar[Date])",
        "trips",
        "cumulative",
        "trips",
        "Month-to-date trips.",
        "Viajes acumulados del mes.",
        {"powerbi": "Trips MTD"},
    ),
    SemanticMetric(
        "trips_yoy_pct",
        "daily_demand",
        "Trips YoY %",
        "Variación interanual de viajes",
        (
            "DIVIDE(SUM(trips) - CALCULATE(SUM(trips), SAMEPERIODLASTYEAR(Calendar[Date])), "
            "CALCULATE(SUM(trips), SAMEPERIODLASTYEAR(Calendar[Date])))"
        ),
        "percent",
        "ratio",
        "trips",
        "Year-over-year change; blank while only one year is loaded.",
        "Variación interanual; vacío mientras solo haya un año cargado.",
        {"powerbi": "Trips YoY %"},
    ),
    SemanticMetric(
        "trips_vs_prior_month",
        "daily_demand",
        "Trips vs Prior Selected Month",
        "Viajes frente al mes anterior disponible",
        "DIVIDE(trips_current_month - trips_prior_available_month, trips_prior_available_month)",
        "percent",
        "ratio",
        "trips",
        (
            "Honest month-over-month change across the four non-contiguous "
            "sampled months."
        ),
        "Variación mensual honesta entre los cuatro meses no contiguos de la muestra.",
        {"powerbi": "Trips vs Prior Selected Month"},
    ),
    SemanticMetric(
        "months_with_data",
        "dim_date",
        "Months with Data",
        "Meses con datos",
        "DISTINCTCOUNT(Calendar[Month Start] WHERE Is Data Month)",
        "months",
        "count_distinct",
        "date_key",
        "Number of months that actually contain trips.",
        "Número de meses que realmente contienen viajes.",
        {"powerbi": "Months with Data"},
    ),
    SemanticMetric(
        "rain_trips_lift",
        "daily_demand",
        "Rain Trips Lift %",
        "Efecto de la lluvia en los viajes",
        (
            "DIVIDE(AVG(trips | any_precipitation = 1) - AVG(trips | any_precipitation = 0), "
            "AVG(trips | any_precipitation = 0))"
        ),
        "percent",
        "ratio",
        "trips",
        "Average daily trips on wet days vs dry days.",
        "Viajes diarios medios en días de lluvia frente a días secos.",
        {"powerbi": "Rain Trips Lift %"},
    ),
    SemanticMetric(
        "rain_revenue_lift",
        "daily_demand",
        "Rain Revenue Lift %",
        "Efecto de la lluvia en el ingreso",
        (
            "DIVIDE(AVG(avg_revenue_per_min | any_precipitation = 1) "
            "- AVG(avg_revenue_per_min | any_precipitation = 0), "
            "AVG(avg_revenue_per_min | any_precipitation = 0))"
        ),
        "percent",
        "ratio",
        "avg_revenue_per_min",
        "Revenue-per-minute lift on wet days.",
        "Aumento del ingreso por minuto en días de lluvia.",
        {"powerbi": "Rain Revenue Lift %"},
    ),
    SemanticMetric(
        "weather_elasticity",
        "daily_demand",
        "Weather Elasticity (trips per mm)",
        "Elasticidad climática (viajes por mm)",
        "SLOPE(trips ~ avg_precipitation_mm)",
        "trips/mm",
        "slope",
        "avg_precipitation_mm",
        "Linear regression slope of daily trips on precipitation.",
        "Pendiente de regresión lineal de los viajes diarios sobre la precipitación.",
        {"powerbi": "Weather Elasticity (trips per mm)"},
    ),
    SemanticMetric(
        "measured_approach_time_share",
        "kpi_table",
        "Measured Approach-Time Share (deadhead lower bound)",
        "Proporci\u00f3n medida de tiempo de aproximaci\u00f3n (cota inferior del deadhead)",
        "KPI('deadhead_share_of_working_time')",
        "ratio",
        "value",
        "value",
        (
            "Share of working time spent on request-to-pickup approach per the "
            "published KPI. It is a lower bound on deadhead, not utilisation: "
            "1 - 0.1699 must never be presented as a utilisation rate."
        ),
        (
            "Proporci\u00f3n del tiempo de trabajo dedicada a la aproximaci\u00f3n "
            "desde la solicitud hasta la recogida seg\u00fan el KPI publicado. Es una "
            "cota inferior del deadhead, no una utilizaci\u00f3n: 1 - 0,1699 nunca "
            "debe presentarse como tasa de utilizaci\u00f3n."
        ),
        {"powerbi": "Measured Approach-Time Share (deadhead lower bound)"},
    ),
    SemanticMetric(
        "modelling_utilisation_assumption",
        "kpi_table",
        "Modelling Utilisation Assumption",
        "Utilizaci\u00f3n asumida en el modelo",
        "KPI('utilisation_assumption_for_modelling')",
        "ratio",
        "value",
        "value",
        (
            "Utilisation used by the financial model and the sensitivity surface "
            "(62%). Cite this value, or the TLC's published 53.3% time "
            "utilisation, whenever a utilisation rate is required."
        ),
        (
            "Utilizaci\u00f3n usada por el modelo financiero y la superficie de "
            "sensibilidad (62%). Cita este valor, o el 53,3% de utilizaci\u00f3n "
            "temporal publicado por el TLC, siempre que se necesite una tasa de "
            "utilizaci\u00f3n."
        ),
        {
            "powerbi": "Modelling Utilisation Assumption",
            "superset_chart": "KPI - Modelling Utilisation Assumption",
        },
    ),
)

#: Bilingual labels for the dimensions that appear in artefacts.
DIMENSION_LABELS: Mapping[str, tuple[str, str]] = {
    "zone": ("Pickup zone", "Zona de recogida"),
    "borough": ("Borough", "Distrito"),
    "pu_location_id": ("Pickup location id", "Id de zona de recogida"),
    "do_location_id": ("Drop-off location id", "Id de zona de destino"),
    "location_id": ("TLC location id", "Id de ubicación TLC"),
    "service_type": ("Service type", "Tipo de servicio"),
    "platform": ("Platform", "Plataforma"),
    "service_zone": ("Service zone", "Zona de servicio"),
    "day_name": ("Day of week", "Día de la semana"),
    "month_name": ("Month", "Mes"),
    "pickup_hour": ("Hour of day", "Hora del día"),
    "pickup_dow": ("Day of week (0=Mon)", "Día de la semana (0=lun)"),
    "hour_of_day": ("Hour of day", "Hora del día"),
    "time_slot": ("Time slot", "Franja horaria"),
    "date_key": ("Date", "Fecha"),
    "metric": ("KPI name", "Nombre del KPI"),
    "unit": ("Unit", "Unidad"),
    "vehicle_code": ("Vehicle type", "Tipo de vehículo"),
    "weather_regime": ("Weather regime", "Régimen meteorológico"),
    "is_weekend": ("Weekend flag", "Indicador de fin de semana"),
    "is_peak": ("Peak-hour flag", "Indicador de hora punta"),
    "is_airport": ("Airport zone flag", "Indicador de zona de aeropuerto"),
    "is_manhattan": ("Manhattan flag", "Indicador de Manhattan"),
    "is_nyc_zone": ("NYC zone flag", "Indicador de zona de NYC"),
    "eligible_for_ranking": (
        "Ranking-eligible flag",
        "Indicador de elegibilidad del ranking",
    ),
    "label_en": ("English label", "Etiqueta en inglés"),
    "label_es": ("Spanish label", "Etiqueta en español"),
    "segment": ("Airport segment", "Segmento de aeropuerto"),
    "schedule": ("TLC pay schedule", "Tarifa TLC"),
    "vehicle_en": ("Vehicle (EN)", "Vehículo (EN)"),
    "vehicle_es": ("Vehicle (ES)", "Vehículo (ES)"),
    "period": ("Pay period regime", "Régimen de período de pago"),
}

#: DuckDB types mapped to semantic-layer dimension types.
_DUCK_TYPE_MAP: Mapping[str, str] = {
    "VARCHAR": "string",
    "BOOLEAN": "boolean",
    "DATE": "date",
    "TIMESTAMP": "timestamp",
    "SMALLINT": "integer",
    "INTEGER": "integer",
    "BIGINT": "integer",
    "HUGEINT": "integer",
    "TINYINT": "integer",
    "DOUBLE": "decimal",
    "REAL": "decimal",
    "DECIMAL": "decimal",
}

#: Entities exposed by the semantic layer, in warehouse order.
SEMANTIC_ENTITIES: tuple[tuple[str, str, str, str], ...] = (
    # (name, kind, grain, bilingual description "EN | ES")
    (
        "fact_trips",
        "fact",
        "one row per trip (5M-row stratified reservoir sample)",
        "Trip-level fact sample used for ad-hoc drill-down. | "
        "Muestra estratificada de viajes para exploración ad-hoc.",
    ),
    (
        "fact_zone_hour",
        "fact",
        "one row per pickup zone x date x hour",
        "Full-population demand and pay at zone-hour grain. | "
        "Demanda y pago de población completa con grano zona-hora.",
    ),
    (
        "fact_zone_dow_hour",
        "fact",
        "one row per pickup zone x day-of-week x hour",
        "Seasonal demand rhythm used by the 24x7 heatmaps. | "
        "Ritmo estacional de demanda usado por los mapas 24x7.",
    ),
    (
        "fact_platform_daily",
        "fact",
        "one row per platform x service x day",
        "Platform unit economics and take rate over time. | "
        "Economía unitaria y take-rate de plataformas en el tiempo.",
    ),
    (
        "fact_zone_score",
        "fact",
        "one row per TLC pickup zone",
        "Ranked zone scorecard: pay, deadhead risk and eligibility. | "
        "Ficha clasificada por zona: pago, riesgo de tiempo muerto y elegibilidad.",
    ),
    (
        "dim_zone",
        "dimension",
        "one row per TLC taxi zone",
        "Official 263-zone lookup with borough and airport flags. | "
        "Catálogo oficial de 263 zonas con distrito e indicadores de aeropuerto.",
    ),
    (
        "dim_hour",
        "dimension",
        "one row per hour of day (0-23)",
        "Hour-of-day attributes and peak-hour flag. | "
        "Atributos de hora del día e indicador de hora punta.",
    ),
    (
        "dim_date",
        "dimension",
        "one row per calendar date",
        "Calendar spine for time intelligence. | "
        "Calendario base para inteligencia temporal.",
    ),
    (
        "dim_platform",
        "dimension",
        "one row per platform x service",
        "Platform and service-type lookup. | "
        "Catálogo de plataformas y tipos de servicio.",
    ),
    (
        "dim_weather",
        "dimension",
        "one row per hourly Central Park observation",
        "Weather observations joined to demand. | "
        "Observaciones meteorológicas unidas a la demanda.",
    ),
)


#: CSV-mart entities that are model outputs rather than warehouse tables.
#: They need to be first-class entities because several metrics (take rate,
#: scenario pay, daily demand) are defined on them.
SEMANTIC_MARTS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "platform_economics",
        "fact",
        "one row per platform x service type",
        "Platform unit economics from the mart: gross booking, take rate, tips and "
        "approach time. | "
        "Economía unitaria por plataforma del mart: reserva bruta, take-rate, "
        "propinas y tiempo de aproximación.",
        "platform_economics.csv",
    ),
    (
        "take_rate_sensitivity",
        "fact",
        "one row per take rate x utilisation cell",
        "Net driver income surface used by the What-If analyses. | "
        "Superficie de ingreso neto del conductor usada en los análisis What-If.",
        "take_rate_sensitivity.csv",
    ),
    (
        "daily_demand",
        "fact",
        "one row per calendar day with trips",
        "Daily demand joined to Central Park weather. | "
        "Demanda diaria unida al clima de Central Park.",
        "daily_demand.csv",
    ),
    (
        "kpi_table",
        "reference",
        "one row per published headline KPI",
        "Bilingual KPI table, including the modelling utilisation assumption and "
        "the measured approach-time share (a deadhead lower bound). | "
        "Tabla KPI bilingüe, incluida la utilización asumida en el modelo y la "
        "proporción medida de tiempo de aproximación (cota inferior del deadhead).",
        "kpi_table.csv",
    ),
)


# ---------------------------------------------------------------------------
# Live contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveContract:
    """Everything the generators need, read from disk exactly once."""

    readiness: MartReadiness
    generated_at: str
    mart_columns: Mapping[str, tuple[str, ...]]
    mart_samples: Mapping[str, Mapping[str, str]]
    warehouse: Mapping[str, tuple[str, ...]]
    warehouse_types: Mapping[str, Mapping[str, str]]
    kpi_snapshot: Mapping[str, Any]
    calendar_year: int
    calendar_months: tuple[int, ...]

    def columns(self, mart: str) -> tuple[str, ...]:
        """Columns of a mart, with a clear error when the mart is unknown."""
        try:
            return self.mart_columns[mart]
        except KeyError as exc:
            raise ContractError(
                f"mart {mart!r} is not listed in the manifest; "
                f"known marts: {', '.join(sorted(self.mart_columns))}"
            ) from exc

    def warehouse_columns(self, table: str) -> tuple[str, ...]:
        """Physical columns of a warehouse table."""
        try:
            return self.warehouse[table]
        except KeyError as exc:
            raise ContractError(
                f"warehouse table {table!r} does not exist; "
                f"known tables: {', '.join(sorted(self.warehouse))}"
            ) from exc


def _read_sample(path: Path) -> Mapping[str, str]:
    """Read the first data row so uncurated columns can be typed."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return {}
        try:
            row = next(reader)
        except StopIteration:
            row = []
    return {
        name.strip(): (row[index].strip() if index < len(row) else "")
        for index, name in enumerate(header)
    }


def _infer_type(value: str) -> str:
    """Infer a coarse SQL type from one raw CSV cell."""
    if value.lower() in {"true", "false"}:
        return "BOOLEAN"
    try:
        int(value)
    except ValueError:
        pass
    else:
        return "BIGINT"
    try:
        float(value)
    except ValueError:
        return "VARCHAR"
    return "DOUBLE"


def _calendar_scope(mart_columns: Mapping[str, tuple[str, ...]]) -> tuple[int, tuple[int, ...]]:
    """Derive the analysis year and the months that actually carry trips.

    The TLC sample covers four non-contiguous months of one year.  Rather than
    hard-coding ``2025`` / ``(1, 4, 7, 10)``, read ``daily_demand.csv`` and keep
    the year with the most trips and the months contributing at least 1% of that
    year.  Dirty timestamps (a handful of 2009/2024 rows in the raw data) are
    therefore impossible to promote into the calendar.
    """
    path = MARTS_DIR / "daily_demand.csv"
    if "daily_demand.csv" not in mart_columns or not path.exists():
        return 2025, (1, 4, 7, 10)
    year_totals: dict[int, float] = {}
    month_totals: dict[tuple[int, int], float] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            raw_date = (row.get("date_key") or "").strip()
            try:
                year, month = int(raw_date[0:4]), int(raw_date[5:7])
                trips = float(row.get("trips") or 0.0)
            except (ValueError, TypeError):
                continue
            year_totals[year] = year_totals.get(year, 0.0) + trips
            month_totals[(year, month)] = month_totals.get((year, month), 0.0) + trips
    if not year_totals:
        return 2025, (1, 4, 7, 10)
    year = max(year_totals, key=lambda key: year_totals[key])
    threshold = 0.01 * year_totals[year]
    months = tuple(
        sorted(
            month
            for (row_year, month), trips in month_totals.items()
            if row_year == year and trips >= threshold
        )
    )
    return year, months or (1, 4, 7, 10)


def _warehouse_type_map() -> Mapping[str, Mapping[str, str]]:
    """Read physical DuckDB column types for semantic-layer typing.

    Names alone are not enough: ``pickup_hour`` and ``platform`` are both
    dimensions but need different types, and the semantic layer promises a type
    for every dimension.
    """
    import duckdb

    with duckdb.connect(str(WAREHOUSE_PATH), read_only=True) as con:
        rows = con.execute(
            "SELECT table_name, column_name, data_type "
            "FROM information_schema.columns ORDER BY table_name, ordinal_position"
        ).fetchall()
    types: dict[str, dict[str, str]] = {}
    for table, column, data_type in rows:
        types.setdefault(str(table), {})[str(column)] = str(data_type)
    return {table: dict(sorted(columns.items())) for table, columns in types.items()}


def _newest_stamp(*stamps: str) -> str:
    """Return the newest ISO-8601 timestamp, ignoring unparseable values."""
    parsed: list[tuple[datetime, str]] = []
    for stamp in stamps:
        if not stamp:
            continue
        try:
            parsed.append((datetime.fromisoformat(stamp.replace("Z", "+00:00")), stamp))
        except ValueError:
            continue
    if not parsed:
        return ""
    return max(parsed, key=lambda item: item[0])[1]


def load_contract(readiness: MartReadiness) -> LiveContract:
    """Assemble and sanity-check the live contract.

    ``generated_at`` is the newest of the manifest and KPI-snapshot timestamps:
    the KPI table can be refreshed independently of the marts, and the stamp
    must reflect the contract actually read.
    """
    generated_at = _newest_stamp(
        readiness.manifest_generated_at,
        str(readiness.kpi_snapshot.get("generated_at", "")),
    )
    if not generated_at:
        raise ContractError(
            "no generated_at in marts_manifest.json or kpi_snapshot.json; "
            "cannot stamp artefacts"
        )
    samples = {
        name: _read_sample(MARTS_DIR / name) for name in readiness.mart_columns
    }
    for table in PBI_MART_TABLES.values():
        if table not in readiness.mart_columns:
            raise ContractError(f"Power BI mart not present in the manifest: {table}")
    calendar_year, calendar_months = _calendar_scope(readiness.mart_columns)
    return LiveContract(
        readiness=readiness,
        generated_at=generated_at,
        mart_columns=readiness.mart_columns,
        mart_samples=samples,
        warehouse=readiness.warehouse_schema,
        warehouse_types=_warehouse_type_map(),
        kpi_snapshot=readiness.kpi_snapshot,
        calendar_year=calendar_year,
        calendar_months=calendar_months,
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

_DAX_TABLE_REF = re.compile(r"'([^']+)'\[([^\]]+)\]")
_BRACKET_REF = re.compile(r"\[([^\]\[]+)\]")
_LOD_REF = re.compile(r"\{\s*(FIXED|INCLUDE|EXCLUDE)\b([^}]*)\}")


def _pbi_column_index() -> dict[str, set[str]]:
    return {table.name: {column.name for column in table.columns} for table in PBI_TABLES}


def _table_mart_index() -> dict[str, str]:
    return {table.name: table.mart for table in PBI_TABLES if table.mart is not None}


def validate_powerbi(contract: LiveContract) -> None:
    """Assert every TMDL column and DAX reference exists in its mart."""
    problems: list[str] = []
    mart_of = _table_mart_index()
    for table in PBI_TABLES:
        if table.mart is None:
            continue
        live = set(contract.columns(table.mart))
        for column in table.columns:
            if column.name not in live:
                problems.append(
                    f"TMDL table {table.name} references missing column "
                    f"{table.mart}::{column.name}"
                )
    known_columns = _pbi_column_index()
    measure_names = {measure.name for measure in PBI_MEASURES}
    for measure in PBI_MEASURES:
        if measure.table not in known_columns:
            problems.append(
                f"DAX measure [{measure.name}] is attached to unknown table "
                f"{measure.table}"
            )
        for table_name, column in _DAX_TABLE_REF.findall(measure.expression):
            if column in measure_names:
                # 'Table'[Measure] is a qualified measure reference, not a column.
                continue
            if table_name not in known_columns:
                problems.append(
                    f"DAX measure [{measure.name}] references unknown table "
                    f"{table_name}"
                )
                continue
            if column not in known_columns[table_name]:
                problems.append(
                    f"DAX measure [{measure.name}] references missing column "
                    f"{table_name}[{column}]"
                )
        # Mart existence is checked separately so the error names the file.
        _ = mart_of
    if problems:
        raise ContractError(
            "Power BI model is out of sync with the marts:\n  - "
            + "\n  - ".join(sorted(set(problems)))
        )


def validate_semantic_layer(contract: LiveContract) -> None:
    """Assert metrics point at real columns and declared implementations exist."""
    problems: list[str] = []
    measure_names = {measure.name for measure in PBI_MEASURES}
    tableau_fields = {field.caption for field in build_tableau_assets.CALC_FIELDS}
    superset_charts = {chart["slice_name"] for chart in init_superset.CHARTS}
    entity_columns = {
        "fact_zone_score": set(contract.columns("zone_scores.csv")),
        "fact_platform_daily": set(contract.warehouse_columns("fact_platform_daily")),
        "daily_demand": set(contract.columns("daily_demand.csv")),
        "take_rate_sensitivity": set(contract.columns("take_rate_sensitivity.csv")),
        "dim_date": set(contract.warehouse_columns("dim_date")),
        "platform_economics": set(contract.columns("platform_economics.csv")),
        "kpi_table": set(contract.columns("kpi_table.csv")),
    }
    entity_names = {entity[0] for entity in SEMANTIC_ENTITIES} | {
        entity[0] for entity in SEMANTIC_MARTS
    }
    for metric in SEMANTIC_METRICS:
        if metric.entity not in entity_names:
            problems.append(
                f"metric {metric.name} points at entity {metric.entity}, which is "
                "not declared in the semantic layer"
            )
        if metric.entity not in entity_columns:
            problems.append(
                f"metric {metric.name} points at unknown entity {metric.entity}"
            )
            continue
        if metric.source_column not in entity_columns[metric.entity]:
            problems.append(
                f"metric {metric.name} source_column {metric.source_column!r} "
                f"does not exist in {metric.entity}"
            )
        dax = metric.implementations.get("powerbi")
        if dax and dax not in measure_names:
            problems.append(
                f"metric {metric.name} declares Power BI measure {dax!r}, "
                "which is not in the DAX catalogue"
            )
        tab = metric.implementations.get("tableau")
        if tab and tab not in tableau_fields:
            problems.append(
                f"metric {metric.name} declares Tableau field {tab!r}, "
                "which is not in the Tableau workbook"
            )
        sup = metric.implementations.get("superset_chart")
        if sup and sup not in superset_charts:
            problems.append(
                f"metric {metric.name} declares Superset chart {sup!r}, "
                "which is not in the chart catalogue"
            )
    if problems:
        raise ContractError(
            "semantic layer validation failed:\n  - " + "\n  - ".join(problems)
        )


def validate_tableau(contract: LiveContract) -> None:
    """Assert every Tableau calculated formula only uses live columns."""
    problems: list[str] = []
    specs = {spec.key: spec for spec in build_tableau_assets.DATASETS}
    calc_names = {
        field.internal_name
        for field in build_tableau_assets.CALC_FIELDS
        if field.kind != "parameter"
    }
    parameter_names = {
        f"[{field.caption}]"
        for field in build_tableau_assets.CALC_FIELDS
        if field.kind == "parameter"
    }
    for field in build_tableau_assets.CALC_FIELDS:
        if field.kind == "parameter":
            continue
        spec = specs[field.datasource_key]
        live = set(contract.columns(spec.csv_name))
        for token in _BRACKET_REF.findall(field.formula):
            name = token.strip()
            if not name or name.startswith("Calculation_"):
                continue
            if f"[{name}]" in calc_names or f"[{name}]" in parameter_names:
                continue
            if name not in live:
                problems.append(
                    f"Tableau field {field.caption!r} references missing column "
                    f"{spec.csv_name}::{name}"
                )
        if field.kind.startswith("lod") and not _LOD_REF.search(field.formula):
            problems.append(
                f"Tableau field {field.caption!r} is tagged {field.kind} but its "
                "formula has no LOD expression"
            )
        if field.kind == "table-calc" and not re.search(
            r"\b(RANK|RUNNING_SUM|TOTAL|WINDOW_\w+)\s*\(", field.formula
        ):
            problems.append(
                f"Tableau field {field.caption!r} is tagged table-calc but uses "
                "no table calculation"
            )
    # Cross-check the semantic-layer mapping, then the structural minimums.
    if len(build_tableau_assets.WORKSHEETS) != 4:
        problems.append("Tableau workbook must define exactly 4 worksheets")
    if len(build_tableau_assets.CALC_FIELDS) - len(parameter_names) < 8:
        problems.append("Tableau workbook must define at least 8 calculated fields")
    if problems:
        raise ContractError(
            "Tableau assets are out of sync with the marts:\n  - "
            + "\n  - ".join(problems)
        )


def validate_superset(contract: LiveContract) -> None:
    """Assert every Superset dataset/table/column reference resolves."""
    problems: list[str] = []
    dataset_columns: dict[str, set[str]] = {}
    for dataset in init_superset.DATASETS:
        sql = str(dataset["sql"])
        name = str(dataset["table_name"])
        from_match = re.search(r"\bFROM\s+([A-Za-z_][\w.]*)", sql, re.IGNORECASE)
        if "read_csv_auto" not in sql and from_match:
            table = from_match.group(1).split(".")[-1]
            if table not in contract.warehouse:
                problems.append(
                    f"Superset dataset {name} selects from missing warehouse "
                    f"table {table}"
                )
                dataset_columns[name] = set()
                continue
            dataset_columns[name] = set(contract.warehouse_columns(table))
            if name == "tlc_zone_dow_hour":
                dataset_columns[name] |= {"day_name"}
                required = {
                    "pickup_dow",
                    "pickup_hour",
                    "trips",
                    "driver_pay",
                    "avg_revenue_per_min",
                    "avg_speed_mph",
                }
                missing = required - dataset_columns[name]
                if missing:
                    problems.append(
                        f"Superset dataset {name} uses missing warehouse "
                        f"columns: {', '.join(sorted(missing))}"
                    )
        else:
            mart_match = re.search(r"marts/([A-Za-z0-9_.]+\.csv)", sql)
            if mart_match:
                mart = mart_match.group(1)
                dataset_columns[name] = set(contract.columns(mart))
            else:
                dataset_columns[name] = set()

    def check_column(dataset_name: str, column: str, context: str) -> None:
        columns = dataset_columns.get(dataset_name)
        if columns is None:
            problems.append(
                f"Superset chart {context} uses unknown dataset {dataset_name}"
            )
            return
        if column not in columns:
            problems.append(
                f"Superset chart {context} references missing column "
                f"{dataset_name}.{column}"
            )

    for chart in init_superset.CHARTS:
        dataset_name = str(chart["dataset"])
        params = chart["params"]
        for key in ("x_axis", "granularity_sqla"):
            value = params.get(key)
            if isinstance(value, str) and value:
                check_column(dataset_name, value, str(chart["slice_name"]))
        for key in ("groupby",):
            value = params.get(key)
            if isinstance(value, str):
                check_column(dataset_name, value, str(chart["slice_name"]))
            elif isinstance(value, list):
                for item in value:
                    check_column(dataset_name, str(item), str(chart["slice_name"]))
        metrics = list(params.get("metrics", []))
        if isinstance(params.get("metric"), dict):
            metrics.append(params["metric"])
        for metric in metrics:
            column = (metric.get("column") or {}).get("column_name")
            if column:
                check_column(dataset_name, str(column), str(chart["slice_name"]))
        for entry in params.get("adhoc_filters", []):
            subject = entry.get("subject")
            if subject:
                check_column(dataset_name, str(subject), str(chart["slice_name"]))
    if problems:
        raise ContractError(
            "Superset spec is out of sync with the data:\n  - "
            + "\n  - ".join(sorted(set(problems)))
        )


def validate_contract(readiness: MartReadiness) -> LiveContract:
    """Load the live contract and run every cross-tool validation."""
    contract = load_contract(readiness)
    validate_powerbi(contract)
    validate_semantic_layer(contract)
    validate_tableau(contract)
    validate_superset(contract)
    if len(SEMANTIC_METRICS) < 20:
        raise ContractError("semantic layer is suspiciously small")
    return contract


# ---------------------------------------------------------------------------
# Deterministic helpers
# ---------------------------------------------------------------------------


def _stable_uuid(seed: str) -> str:
    """Deterministic uuid5 used for TMDL lineage tags and Superset uuids."""
    return str(uuid.uuid5(UUID_NAMESPACE, seed))


def _write_text(path: Path, text: str) -> bool:
    """Write UTF-8 text with LF endings; return True when bytes changed."""
    data = text.encode("utf-8")
    if path.exists() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


# ---------------------------------------------------------------------------
# Semantic layer generation
# ---------------------------------------------------------------------------


def _dimension_type(duck_type: str) -> str:
    """Map a DuckDB type to the semantic-layer dimension vocabulary."""
    return _DUCK_TYPE_MAP.get(duck_type.upper().split("(")[0], "string")


def _is_dimension(name: str, duck_type: str, measure_columns: set[str]) -> bool:
    """Decide whether a physical column is a dimension or a measure column.

    Keys, text, booleans and dates are dimensions.  Numeric columns that a
    metric aggregates are measures and are therefore *not* repeated as
    dimensions.
    """
    if name in measure_columns:
        return False
    if name.endswith("_id") or name.endswith("_key") or name == "id":
        return True
    return _dimension_type(duck_type) in {"string", "boolean", "date", "timestamp"}


def build_semantic_layer(contract: LiveContract) -> dict[str, Any]:
    """Build the tool-agnostic contract from the live warehouse schema.

    Column lists and types come from ``information_schema.columns``, so the
    contract describes what the warehouse actually stores rather than what a
    previous pipeline version used to store.
    """
    measure_columns = {metric.source_column for metric in SEMANTIC_METRICS}
    entities: list[dict[str, Any]] = []
    dimensions: list[dict[str, Any]] = []
    for name, kind, grain, description in SEMANTIC_ENTITIES:
        columns = contract.warehouse.get(name)
        type_map = contract.warehouse_types.get(name, {})
        if not columns:
            continue
        column_map = {
            column: _dimension_type(type_map.get(column, "VARCHAR"))
            for column in columns
        }
        description_en, description_es = [
            part.strip() for part in description.split(" | ", maxsplit=1)
        ]
        entities.append(
            {
                "name": name,
                "kind": kind,
                "grain": grain,
                "description_en": description_en,
                "description_es": description_es,
                "columns": column_map,
            }
        )
        for column, semantic_type in column_map.items():
            duck_type = type_map.get(column, "VARCHAR")
            if not _is_dimension(column, duck_type, measure_columns):
                continue
            labels = DIMENSION_LABELS.get(column)
            entry: dict[str, Any] = {
                "name": column,
                "entity": name,
                "column": column,
                "type": semantic_type,
                "role": "key" if column.endswith(("_id", "_key")) else "attribute",
            }
            if labels:
                entry["label_en"], entry["label_es"] = labels
            dimensions.append(entry)

    for name, kind, grain, description, mart in SEMANTIC_MARTS:
        columns = contract.mart_columns.get(mart)
        if not columns:
            raise ContractError(f"semantic mart entity missing from manifest: {mart}")
        sample = contract.mart_samples.get(mart, {})
        column_map = {
            column: _dimension_type(_infer_type(sample.get(column, "")))
            for column in columns
        }
        description_en, description_es = [
            part.strip() for part in description.split(" | ", maxsplit=1)
        ]
        entities.append(
            {
                "name": name,
                "kind": kind,
                "grain": grain,
                "description_en": description_en,
                "description_es": description_es,
                "source_file": f"data/processed/marts/{mart}",
                "columns": column_map,
            }
        )
        for column, semantic_type in column_map.items():
            duck_type = _infer_type(sample.get(column, ""))
            if not _is_dimension(column, duck_type, measure_columns):
                continue
            labels = DIMENSION_LABELS.get(column)
            entry = {
                "name": column,
                "entity": name,
                "column": column,
                "type": semantic_type,
                "role": "key" if column.endswith(("_id", "_key")) else "attribute",
            }
            if labels:
                entry["label_en"], entry["label_es"] = labels
            dimensions.append(entry)

    metrics: list[dict[str, Any]] = []
    for metric in SEMANTIC_METRICS:
        entry = {
            "name": metric.name,
            "entity": metric.entity,
            "label_en": metric.label_en,
            "label_es": metric.label_es,
            "formula": metric.formula,
            "unit": metric.unit,
            "aggregation": metric.aggregation,
            "source_column": metric.source_column,
            "description_en": metric.description_en,
            "description_es": metric.description_es,
        }
        if metric.implementations:
            entry["implementations"] = dict(sorted(metric.implementations.items()))
        metrics.append(entry)

    return {
        "version": "1.0.0",
        "contract": "nyc-tlc-semantic-layer",
        "generated_at": contract.generated_at,
        "source_of_truth": (
            "data/warehouse/nyc_tlc_dw.duckdb + data/processed/marts/*.csv"
        ),
        "notes": [
            "Every metric lists the Power BI measure and/or Tableau calculated "
            "field that implements it; the build fails if an implementation is "
            "missing.",
            "Formulas are tool-agnostic pseudo-SQL: FIXED_* marks a Tableau LOD "
            "and parameter(...) marks a Tableau What-If parameter.",
            "Utilisation is never derived from the measured approach-time share: "
            "use modelling_utilisation_assumption (0.62) or the TLC's published "
            "53.3% time utilisation.",
        ],
        "entities": entities,
        "dimensions": dimensions,
        "metrics": metrics,
    }


def write_semantic_layer(contract: LiveContract) -> Path:
    """Serialise the semantic layer with a stable key order."""
    payload = build_semantic_layer(contract)
    text = yaml.safe_dump(
        payload,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        width=1000,
    )
    _write_text(SEMANTIC_LAYER_PATH, text)
    return SEMANTIC_LAYER_PATH


# ---------------------------------------------------------------------------
# DAX catalogue
# ---------------------------------------------------------------------------


def _indent_expression(expression: str, prefix: str) -> str:
    """Indent continuation lines of a multi-line DAX/M expression."""
    lines = expression.splitlines()
    if len(lines) == 1:
        return expression
    return lines[0] + "\n" + "\n".join(prefix + line for line in lines[1:])


def build_dax_catalogue() -> str:
    """Render ``dax_measures.dax`` grouped by display folder."""
    folders: dict[str, list[PbiMeasure]] = {}
    for measure in PBI_MEASURES:
        folders.setdefault(measure.display_folder, []).append(measure)
    lines: list[str] = [
        "// =====================================================================",
        "//  NYC TLC -- DAX measure catalogue",
        "// ---------------------------------------------------------------------",
        "//  Generated by bi_analytics/build_bi_assets.py from the live marts.",
        "//  Every measure carries a /// description so it shows up in the",
        "//  Power BI field list and in IntelliSense.",
        "//",
        "//  Model: NYC_TLC_SemanticModel (TMDL)",
        "//  Dates: Calendar[Date] -> DailyDemand[date_key]",
        "//  What-If: 'Take Rate Scenario' = GENERATESERIES(0.15, 0.45, 0.01)",
        "// =====================================================================",
        "",
    ]
    for folder in sorted(folders):
        lines.append(f"// -- {folder} " + "-" * max(0, 60 - len(folder)))
        lines.append("")
        for measure in folders[folder]:
            lines.append(f"/// {measure.description}")
            lines.append(f"/// Format: {measure.format_string or 'text'}")
            expression = _indent_expression(measure.expression, "    ")
            lines.append(
                f"MEASURE '{measure.table}'[{measure.name}] = {expression}"
            )
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_dax_catalogue() -> Path:
    """Write the ``.dax`` catalogue."""
    _write_text(DAX_PATH, build_dax_catalogue())
    return DAX_PATH


def build_dax_tmdl() -> str:
    """Render ``dax_measures.tmdl`` as one valid TMDL catalogue table.

    The file lives *outside* the semantic-model folder: it is a reviewable,
    copy-paste-friendly catalogue of the same measures that the model embeds in
    ``tables/*.tmdl``.  Putting them in a single ``Measures`` table keeps the
    TMDL structurally valid (TMDL forbids duplicate table definitions) without
    changing how the model itself is organised.
    """
    lines: list[str] = [
        "// NYC TLC -- DAX measures as TMDL",
        "// Generated by bi_analytics/build_bi_assets.py.",
        "// Reference catalogue only: the semantic model embeds these measures in",
        "// NYC_TLC_SemanticModel/tables/<Table>.tmdl next to their columns.",
        "",
        "table Measures",
        f"\tlineageTag: {_stable_uuid('table:MeasuresCatalogue')}",
        "\tdescription: Review catalogue of every DAX measure in the NYC TLC model.",
        "",
    ]
    for measure in PBI_MEASURES:
        expression = _indent_expression(measure.expression, "\t\t\t")
        lines.append(f"\tmeasure '{measure.name}' = {expression}")
        if measure.format_string:
            lines.append(f"\t\tformatString: {measure.format_string}")
        lines.append(f"\t\tdisplayFolder: {measure.display_folder}")
        lines.append(f"\t\tlineageTag: {_stable_uuid('measure:' + measure.name)}")
        lines.append(f"\t\tdescription: {measure.description}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_dax_tmdl() -> Path:
    """Write the ``.tmdl`` measure catalogue."""
    _write_text(DAX_TMDL_PATH, build_dax_tmdl())
    return DAX_TMDL_PATH


# ---------------------------------------------------------------------------
# TMDL model generation
# ---------------------------------------------------------------------------


_M_TYPE: Mapping[str, str] = {
    "int64": "Int64.Type",
    "double": "type number",
    "string": "type text",
    "boolean": "type logical",
    "dateTime": "type date",
}


def _tmdl_name(name: str) -> str:
    """Quote a TMDL object name when it is not a plain identifier.

    TMDL accepts unquoted identifiers matching ``[A-Za-z_][A-Za-z0-9_]*`` and
    requires single quotes for anything else (``Month Start``,
    ``Take Rate Scenario``).  Quoting only when necessary keeps the files
    readable without risking a parse error.
    """
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return name
    return "'" + name.replace("'", "''") + "'"


def _calendar_partition(contract: LiveContract) -> str:
    """M expression building the date dimension for the sampled year."""
    months = ", ".join(str(month) for month in contract.calendar_months)
    year = contract.calendar_year
    return (
        "let\n"
        f"    StartDate = #date({year}, 1, 1),\n"
        f"    EndDate = #date({year}, 12, 31),\n"
        "    DayCount = Duration.Days(EndDate - StartDate) + 1,\n"
        "    DateList = List.Dates(StartDate, DayCount, #duration(1, 0, 0, 0)),\n"
        "    BaseTable = Table.FromList(DateList, Splitter.SplitByNothing(), {\"Date\"}),\n"
        "    TypedDate = Table.TransformColumnTypes(BaseTable, {{\"Date\", type date}}),\n"
        "    WithYear = Table.AddColumn(TypedDate, \"Year\", each Date.Year([Date]), Int64.Type),\n"
        "    WithMonth = Table.AddColumn(WithYear, \"Month Number\", each Date.Month([Date]), Int64.Type),\n"
        "    WithMonthStart = Table.AddColumn(\n"
        "        WithMonth,\n"
        "        \"Month Start\",\n"
        "        each Date.StartOfMonth([Date]),\n"
        "        type date\n"
        "    ),\n"
        "    WithMonthName = Table.AddColumn(WithMonthStart, \"Month Name\", each Date.MonthName([Date]), type text),\n"
        "    WithDayName = Table.AddColumn(WithMonthName, \"Day Name\", each Date.DayOfWeekName([Date]), type text),\n"
        "    WithWeekend = Table.AddColumn(\n"
        "        WithDayName,\n"
        "        \"Is Weekend\",\n"
        "        each Date.DayOfWeek([Date], Day.Monday) >= 5,\n"
        "        type logical\n"
        "    ),\n"
        f"    DataMonths = {{{months}}},\n"
        "    WithDataMonth = Table.AddColumn(\n"
        "        WithWeekend,\n"
        "        \"Is Data Month\",\n"
        "        each List.Contains(DataMonths, Date.Month([Date])),\n"
        "        type logical\n"
        "    )\n"
        "in\n"
        "    WithDataMonth"
    )


def _m_partition(mart: str, table: PbiTable) -> str:
    """M expression loading one CSV mart and applying explicit column types."""
    typed_pairs = ",\n".join(
        f"        {column.name} = {_M_TYPE[column.data_type]}"
        for column in table.columns
    )
    schema = "[\n" + typed_pairs + "\n    ]"
    return (
        "let\n"
        f"    Source = fnGetMart(\"{mart}\"),\n"
        "    Typed = fnApplySchema(\n"
        "        Source,\n"
        f"        {schema}\n"
        "    )\n"
        "in\n"
        "    Typed"
    )


def _partition_block(table: PbiTable, contract: LiveContract) -> str:
    """Render the TMDL partition for one table."""
    if table.partition == "calculated":
        return (
            f"\tpartition {_tmdl_name(table.name)} = calculated\n"
            "\t\tmode: import\n"
            "\t\tsource =\n"
            "\t\t\t\tSELECTCOLUMNS (\n"
            "\t\t\t\t    GENERATESERIES ( 0.15, 0.45, 0.01 ),\n"
            f"\t\t\t\t    \"{table.columns[0].name}\", [Value]\n"
            "\t\t\t\t)"
        )
    expression = (
        _calendar_partition(contract)
        if table.name == "Calendar"
        else _m_partition(str(table.mart), table)
    )
    body = "\n".join("\t\t\t\t" + line for line in expression.splitlines())
    return (
        f"\tpartition {_tmdl_name(table.name)} = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        f"{body}"
    )


def build_table_tmdl(table: PbiTable, contract: LiveContract) -> str:
    """Render one ``tables/<Name>.tmdl`` file."""
    lines: list[str] = [
        f"table {_tmdl_name(table.name)}",
        f"\tlineageTag: {_stable_uuid('table:' + table.name)}",
        f"\tdescription: {table.description}",
        "",
    ]
    for column in table.columns:
        lines.append(f"\tcolumn {_tmdl_name(column.name)}")
        lines.append(f"\t\tdataType: {column.data_type}")
        if column.format_string:
            lines.append(f"\t\tformatString: {column.format_string}")
        lines.append(f"\t\tlineageTag: {_stable_uuid(f'column:{table.name}.{column.name}')}")
        lines.append(f"\t\tsummarizeBy: {column.summarize_by}")
        if table.partition == "calculated":
            lines.append(f"\t\tsourceColumn: {_tmdl_name(column.name)}")
        else:
            lines.append(f"\t\tsourceColumn: {_tmdl_name(column.name)}")
        if column.description:
            lines.append(f"\t\tdescription: {column.description}")
        lines.append("")
        lines.append("\t\tannotation SummarizationSetBy = Automatic")
        lines.append("")
    for measure in PBI_MEASURES:
        if measure.table != table.name:
            continue
        expression = _indent_expression(measure.expression, "\t\t\t")
        lines.append(f"\tmeasure '{measure.name}' = {expression}")
        if measure.format_string:
            lines.append(f"\t\tformatString: {measure.format_string}")
        lines.append(f"\t\tdisplayFolder: {measure.display_folder}")
        lines.append(f"\t\tlineageTag: {_stable_uuid('measure:' + measure.name)}")
        lines.append(f"\t\tdescription: {measure.description}")
        lines.append("")
    lines.append(_partition_block(table, contract))
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def build_model_tmdl() -> str:
    """Render ``model.tmdl`` with the culture and the table references."""
    lines: list[str] = [
        "model Model",
        "\tculture: en-US",
        "\tdefaultPowerBIDataSourceVersion: powerBI_V3",
        "\tdiscourageImplicitMeasures",
        "\tsourceQueryCulture: en-US",
        "",
    ]
    for table in PBI_TABLES:
        lines.append(f"ref table {_tmdl_name(table.name)}")
    return "\n".join(lines) + "\n"


def build_expressions_tmdl(contract: LiveContract) -> str:
    """Render ``expressions.tmdl``: the DataRoot parameter and M functions."""
    data_root = str(PROJECT_ROOT / "data")
    lines: list[str] = [
        "expression DataRoot = "
        f"\"{data_root}\" meta [IsParameterQuery = true, Type = \"Text\", "
        "IsParameterQueryRequired = true]",
        f"\tlineageTag: {_stable_uuid('expression:DataRoot')}",
        "",
        "expression MartRoot = DataRoot & \"\\processed\\marts\"",
        f"\tlineageTag: {_stable_uuid('expression:MartRoot')}",
        "",
        "expression WarehousePath = DataRoot & \"\\warehouse\\nyc_tlc_dw.duckdb\"",
        f"\tlineageTag: {_stable_uuid('expression:WarehousePath')}",
        "",
        "expression fnGetMart = (fileName as text) as table =>",
        "\t\tlet",
        "\t\t\tfullPath = MartRoot & \"\\\" & fileName,",
        "\t\t\textension = Text.Lower(",
        "\t\t\t\tText.AfterDelimiter(fileName, \".\", {0, RelativePosition.FromEnd})",
        "\t\t\t),",
        "\t\t\traw = if extension = \"csv\" then",
        "\t\t\t\tCsv.Document(",
        "\t\t\t\t\tFile.Contents(fullPath),",
        "\t\t\t\t\t[Delimiter = \",\", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]",
        "\t\t\t\t)",
        "\t\t\telse if extension = \"parquet\" then",
        "\t\t\t\tParquet.Contents(File.Contents(fullPath))",
        "\t\t\telse",
        "\t\t\t\terror Error.Record(",
        "\t\t\t\t\t\"UnsupportedMartFormat\",",
        "\t\t\t\t\t\"Only .csv and .parquet marts are supported\",",
        "\t\t\t\t\tfileName",
        "\t\t\t\t),",
        "\t\t\tpromoted = Table.PromoteHeaders(raw, [PromoteAllScalars = true])",
        "\t\tin",
        "\t\t\tpromoted",
        f"\tlineageTag: {_stable_uuid('expression:fnGetMart')}",
        "",
        "expression fnApplySchema = (source as table, schema as record) as table =>",
        "\t\tlet",
        "\t\t\tpairs = List.Transform(",
        "\t\t\t\tRecord.FieldNames(schema),",
        "\t\t\t\teach {_, Record.Field(schema, _)}",
        "\t\t\t),",
        "\t\t\tknown = List.Select(",
        "\t\t\t\tpairs,",
        "\t\t\t\teach List.Contains(Table.ColumnNames(source), _{0})",
        "\t\t\t),",
        "\t\t\ttyped = Table.TransformColumnTypes(source, known, \"en-US\")",
        "\t\tin",
        "\t\t\ttyped",
        f"\tlineageTag: {_stable_uuid('expression:fnApplySchema')}",
        "",
        "expression fnDuckDbQuery = (sql as text) as table =>",
        "\t\tlet",
        "\t\t\tconnectionString = \"Driver={DuckDB Driver};Database=\" & WarehousePath & \";\",",
        "\t\t\tresult = Odbc.Query(connectionString, sql)",
        "\t\tin",
        "\t\t\tresult",
        f"\tlineageTag: {_stable_uuid('expression:fnDuckDbQuery')}",
        "",
    ]
    return "\n".join(lines) + "\n"


def build_relationships_tmdl() -> str:
    """Render ``relationships.tmdl`` with the date-dimension links."""
    lines: list[str] = ["// Generated relationships; one per date-filtered fact."]
    for from_table, from_column, to_table, to_column in PBI_RELATIONSHIPS:
        lines.extend(
            [
                "",
                f"relationship {_stable_uuid(f'relationship:{from_table}.{from_column}')}",
                f"\tfromColumn: {from_table}.{from_column}",
                f"\ttoColumn: {to_table}.{to_column}",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def build_pbidataset() -> str:
    """Minimal ``definition.pbidataset`` so the folder is a PBIP dataset item."""
    payload = {
        "version": "1.0",
        "settings": {},
    }
    return json.dumps(payload, indent=2) + "\n"


def write_tmdl_model(contract: LiveContract) -> list[Path]:
    """Write the full TMDL model folder and return the paths written."""
    written: list[Path] = []
    TMDL_TABLES_DIR.mkdir(parents=True, exist_ok=True)
    # Remove stale table files so a renamed table cannot linger.
    expected = {f"{table.name}.tmdl" for table in PBI_TABLES}
    for existing in TMDL_TABLES_DIR.glob("*.tmdl"):
        if existing.name not in expected:
            existing.unlink()

    targets = {
        TMDL_MODEL_DIR / "model.tmdl": build_model_tmdl(),
        TMDL_MODEL_DIR / "expressions.tmdl": build_expressions_tmdl(contract),
        TMDL_MODEL_DIR / "relationships.tmdl": build_relationships_tmdl(),
        TMDL_MODEL_DIR / "definition.pbidataset": build_pbidataset(),
    }
    for table in PBI_TABLES:
        targets[TMDL_TABLES_DIR / f"{table.name}.tmdl"] = build_table_tmdl(table, contract)
    for path, text in targets.items():
        _write_text(path, text)
        written.append(path)
    return written


# ---------------------------------------------------------------------------
# Superset export bundle
# ---------------------------------------------------------------------------


def _superset_column_type(duck_type: str) -> str:
    """Map a DuckDB/CSV type to the type strings Superset exports."""
    normalized = duck_type.upper().split("(")[0]
    if normalized in {"BIGINT", "INTEGER", "SMALLINT", "TINYINT", "HUGEINT"}:
        return "BIGINT"
    if normalized in {"DOUBLE", "REAL", "DECIMAL", "NUMERIC"}:
        return "DOUBLE"
    if normalized in {"BOOLEAN"}:
        return "BOOLEAN"
    if normalized in {"DATE"}:
        return "DATE"
    if normalized.startswith("TIMESTAMP"):
        return "TIMESTAMP"
    return "VARCHAR"


def _dataset_export_columns(contract: LiveContract, dataset_name: str) -> list[dict[str, Any]]:
    """Column metadata for a dataset in the export shape."""
    spec = next(
        dataset
        for dataset in init_superset.DATASETS
        if dataset["table_name"] == dataset_name
    )
    sql = str(spec["sql"])
    if "read_csv_auto" in sql:
        match = re.search(r"marts/([A-Za-z0-9_.]+\.csv)", sql)
        if not match:
            return []
        mart = match.group(1)
        return [
            {
                "column_name": column,
                "verbose_name": None,
                "is_dttm": column in {"date_key", "pickup_date"},
                "type": _infer_type(contract.mart_samples.get(mart, {}).get(column, "")),
            }
            for column in contract.columns(mart)
        ]
    from_match = re.search(r"\bFROM\s+([A-Za-z_][\w.]*)", sql, re.IGNORECASE)
    if not from_match:
        return []
    table = from_match.group(1).split(".")[-1]
    if table not in contract.warehouse:
        return []
    if dataset_name == "tlc_zone_dow_hour":
        columns = [
            ("pickup_dow", "BIGINT"),
            ("day_name", "VARCHAR"),
            ("pickup_hour", "BIGINT"),
            ("trips", "BIGINT"),
            ("driver_pay", "DOUBLE"),
            ("avg_revenue_per_min", "DOUBLE"),
            ("avg_speed_mph", "DOUBLE"),
        ]
        return [
            {
                "column_name": column,
                "verbose_name": None,
                "is_dttm": False,
                "type": column_type,
            }
            for column, column_type in columns
        ]
    types = contract.warehouse_types.get(table, {})
    return [
        {
            "column_name": column,
            "verbose_name": None,
            "is_dttm": column
            in {
                "pickup_date",
                "date_key",
                "request_datetime",
                "pickup_datetime",
                "dropoff_datetime",
                "on_scene_datetime",
            },
            "type": _superset_column_type(types.get(column, "VARCHAR")),
        }
        for column in contract.warehouse_columns(table)
    ]


def _chart_export_object(chart: Mapping[str, Any]) -> dict[str, Any]:
    """Shape one chart like a Superset export, without server ids."""
    params = {key: value for key, value in chart["params"].items() if key != "datasource"}
    return {
        "slice_name": chart["slice_name"],
        "description": chart.get("description", ""),
        "viz_type": chart["viz_type"],
        "datasource_name": chart["dataset"],
        "datasource_type": "table",
        "params": params,
        "query_context": None,
        "cache_timeout": None,
        "uuid": _stable_uuid(f"chart:{chart['slice_name']}"),
    }


def build_superset_bundle(
    contract: LiveContract, dashboard: Mapping[str, Any]
) -> dict[str, Any]:
    """Build one import-ready ``{dashboards, charts, datasets, databases}`` bundle."""
    chart_by_name = {chart["slice_name"]: chart for chart in init_superset.CHARTS}
    dataset_by_name = {
        dataset["table_name"]: dataset for dataset in init_superset.DATASETS
    }
    charts = [chart_by_name[name] for name in dashboard["charts"]]
    dataset_names = sorted({chart["dataset"] for chart in charts})
    chart_pairs = [
        (index, chart["slice_name"]) for index, chart in enumerate(charts, start=1)
    ]
    position = init_superset.build_position(chart_pairs, str(dashboard["dashboard_title"]))
    dashboard_object = {
        "dashboard_title": dashboard["dashboard_title"],
        "slug": dashboard["slug"],
        "description": dashboard.get("description", ""),
        "published": True,
        "position": position,
        "metadata": dict(init_superset.DASHBOARD_METADATA),
        "charts": [chart["slice_name"] for chart in charts],
        "uuid": _stable_uuid(f"dashboard:{dashboard['slug']}"),
    }
    datasets = []
    for name in dataset_names:
        spec = dataset_by_name[name]
        datasets.append(
            {
                "table_name": spec["table_name"],
                "schema": None,
                "sql": spec["sql"],
                "description": spec.get("description", ""),
                "database_name": init_superset.DATABASE_NAME,
                "columns": _dataset_export_columns(contract, name),
                "uuid": _stable_uuid(f"dataset:{name}"),
            }
        )
    database = {
        "database_name": init_superset.DATABASE_NAME,
        "sqlalchemy_uri": init_superset.DATABASE_URI,
        "expose_in_sqllab": True,
        "uuid": _stable_uuid(f"database:{init_superset.DATABASE_NAME}"),
    }
    return {
        "dashboards": [dashboard_object],
        "charts": [_chart_export_object(chart) for chart in charts],
        "datasets": datasets,
        "databases": [database],
    }


def write_superset_export(contract: LiveContract) -> Path:
    """Write ``dashboard_export.zip`` deterministically and reopen it.

    The zip mirrors Superset's own export layout: ``metadata.yaml`` at the root
    plus one JSON bundle per dashboard.  Members are sorted and carry a fixed
    timestamp so the archive is byte-identical across rebuilds.
    """
    metadata = {
        "version": "1.0.0",
        "type": "Dashboard",
        "timestamp": contract.generated_at,
    }
    members: list[tuple[str, bytes]] = [
        (
            "metadata.yaml",
            yaml.safe_dump(metadata, sort_keys=False).encode("utf-8"),
        )
    ]
    for dashboard in init_superset.DASHBOARDS:
        bundle = build_superset_bundle(contract, dashboard)
        payload = json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False)
        members.append(
            (f"dashboards/{dashboard['slug']}.json", (payload + "\n").encode("utf-8"))
        )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(members):
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    SUPERSET_ZIP_PATH.parent.mkdir(parents=True, exist_ok=True)
    SUPERSET_ZIP_PATH.write_bytes(buffer.getvalue())

    # Reopen and validate: a zip that cannot be read is worse than no zip.
    with zipfile.ZipFile(SUPERSET_ZIP_PATH) as archive:
        names = archive.namelist()
        expected = ["metadata.yaml"] + [
            f"dashboards/{dashboard['slug']}.json"
            for dashboard in init_superset.DASHBOARDS
        ]
        missing = [name for name in expected if name not in names]
        if missing:
            raise ContractError(
                f"Superset export zip is missing members: {', '.join(missing)}"
            )
        for name in expected:
            data = archive.read(name)
            if name.endswith(".json"):
                payload = json.loads(data.decode("utf-8"))
                for key in ("dashboards", "charts", "datasets", "databases"):
                    if key not in payload:
                        raise ContractError(
                            f"Superset export {name} lacks the {key!r} key"
                        )
            elif not data.strip():
                raise ContractError(f"Superset export member {name} is empty")
    return SUPERSET_ZIP_PATH


# ---------------------------------------------------------------------------
# Power BI project files
# ---------------------------------------------------------------------------


def write_pbip_skeleton() -> list[Path]:
    """Write the ``.pbip`` project, report skeleton and report metadata."""
    written: list[Path] = []
    project_path = POWERBI_DIR / "NYC_TLC_SemanticModel.pbip"
    project = {
        "$schema": (
            "https://developer.microsoft.com/json-schemas/fabric/item/pbip/"
            "definitionProperties/1.0.0/schema.json"
        ),
        "version": "1.0",
        "artifacts": [
            {"report": {"path": "NYC_TLC_Report"}},
        ],
        "settings": {"enableAutoRecovery": True},
    }
    _write_text(project_path, json.dumps(project, indent=2) + "\n")
    written.append(project_path)

    report_dir = POWERBI_DIR / "NYC_TLC_Report"
    report_dir.mkdir(parents=True, exist_ok=True)
    definition_pbir = {
        "version": "1.0",
        "datasetReference": {
            "byPath": {"path": "../NYC_TLC_SemanticModel"},
        },
    }
    _write_text(
        report_dir / "definition.pbir", json.dumps(definition_pbir, indent=2) + "\n"
    )
    written.append(report_dir / "definition.pbir")

    report = {
        "$schema": (
            "https://developer.microsoft.com/json-schemas/fabric/item/report/"
            "definitionProperties/1.0.0/schema.json"
        ),
        "theme": {"name": "CY24SU10", "version": "5.61.0"},
        "layoutOptimization": "None",
        "sections": [
            {
                "name": "ExecutiveOverview",
                "displayName": "Executive Mobility Overview",
                "visualContainers": [],
            }
        ],
    }
    _write_text(report_dir / "report.json", json.dumps(report, indent=2) + "\n")
    written.append(report_dir / "report.json")
    return written


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Artefact:
    """One written file, for the final summary table."""

    path: Path
    kind: str

    @property
    def size(self) -> int:
        return self.path.stat().st_size

    @property
    def relative(self) -> str:
        return str(self.path.relative_to(PROJECT_ROOT))


def _print_summary(artefacts: Sequence[Artefact], contract: LiveContract) -> None:
    """Print the artefact table and the headline counts."""
    width = max(len(artefact.relative) for artefact in artefacts)
    print("\n" + "=" * 78)
    print("  BI ARTEFACTS")
    print("=" * 78)
    print(f"  {'ARTEFACT'.ljust(width)}  {'BYTES':>12}  KIND")
    print(f"  {'-' * width}  {'-' * 12}  {'-' * 24}")
    total = 0
    for artefact in sorted(artefacts, key=lambda item: item.relative):
        size = artefact.size
        total += size
        print(f"  {artefact.relative.ljust(width)}  {size:>12,}  {artefact.kind}")
    print(f"  {'-' * width}  {'-' * 12}")
    print(f"  {'TOTAL'.ljust(width)}  {total:>12,}")
    print("=" * 78)
    print(
        f"  Mart vintage: {contract.generated_at} | "
        f"{len(contract.mart_columns)} marts | "
        f"{len(contract.warehouse)} warehouse tables"
    )
    print(
        f"  Tableau: {len(build_tableau_assets.WORKSHEETS)} worksheets, "
        f"{sum(1 for f in build_tableau_assets.CALC_FIELDS if f.kind != 'parameter')} "
        "calculated fields, 1 dashboard"
    )
    print(
        f"  Superset: {len(init_superset.DASHBOARDS)} dashboards, "
        f"{len(init_superset.CHARTS)} charts, {len(init_superset.DATASETS)} datasets"
    )
    print(
        f"  Power BI: {len(PBI_TABLES)} tables, {len(PBI_MEASURES)} DAX measures | "
        f"Semantic layer: {len(SEMANTIC_METRICS)} metrics"
    )
    print("=" * 78 + "\n")


def build_all(*, timeout_s: float = 1500.0, echo: bool = True) -> list[Artefact]:
    """Run the whole build and return the written artefacts.

    Exposed as a function (not only a CLI) so tests and ``run_pipeline.py`` can
    call it in-process and inspect what was produced.
    """
    readiness = wait_for_fresh_marts(timeout_s=timeout_s, echo=echo)
    contract = validate_contract(readiness)

    artefacts: list[Artefact] = []

    tableau_path = build_tableau_assets.build_workbook(
        generated_at=contract.generated_at
    )
    artefacts.append(Artefact(tableau_path, "tableau workbook"))
    artefacts.append(Artefact(build_tableau_assets.GEOJSON_COPY, "tableau geojson copy"))
    artefacts.append(Artefact(LOD_DOC_PATH, "tableau LOD docs"))

    artefacts.append(Artefact(write_semantic_layer(contract), "semantic layer"))
    artefacts.append(Artefact(write_dax_catalogue(), "DAX catalogue"))
    artefacts.append(Artefact(write_dax_tmdl(), "DAX measures TMDL"))
    for path in write_tmdl_model(contract):
        artefacts.append(Artefact(path, "TMDL model"))
    for path in write_pbip_skeleton():
        artefacts.append(Artefact(path, "Power BI project"))

    artefacts.append(Artefact(write_superset_export(contract), "superset export zip"))
    if init_superset.DATABASE_URI:
        artefacts.append(
            Artefact(SUPERSET_DIR / "docker-compose.superset.yml", "superset stack")
        )
        artefacts.append(
            Artefact(SUPERSET_DIR / "Dockerfile.superset", "superset image")
        )
        artefacts.append(
            Artefact(SUPERSET_DIR / "init_superset.py", "superset bootstrap")
        )
        artefacts.append(
            Artefact(SUPERSET_DIR / "superset_config.py", "superset runtime config")
        )
    artefacts.append(Artefact(SUPERSET_DIR / "README.md", "superset docs"))
    artefacts.append(Artefact(POWERBI_DIR / "README.md", "power bi docs"))
    artefacts.append(Artefact(POWERBI_DIR / "queries.m", "power query"))
    artefacts.append(Artefact(BI_ROOT / "tableau" / "README.md", "tableau docs"))

    if echo:
        _print_summary(artefacts, contract)
    return artefacts


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; exits non-zero on any contract or write failure."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--timeout",
        type=float,
        default=1500.0,
        help="Seconds to wait for the marts/warehouse to become final.",
    )
    parser.add_argument(
        "--quiet", action="store_true", help="Suppress progress output."
    )
    args = parser.parse_args(argv)
    try:
        build_all(timeout_s=args.timeout, echo=not args.quiet)
    except MartReadinessError as exc:
        print(f"[build_bi_assets] data not ready:\n{exc}", file=sys.stderr)
        return 1
    except ContractError as exc:
        print(f"[build_bi_assets] contract error:\n{exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as exc:
        print(
            f"[build_bi_assets] {exc.__class__.__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via python -m
    raise SystemExit(main())
