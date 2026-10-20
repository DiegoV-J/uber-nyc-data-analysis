"""Build ``nyc_tlc_analytics_workbook.xlsx`` from the validated TLC marts.

Why: the driver-economics workbook is a model; this workbook is the analytical
companion that lets a reader inspect the distributions behind the model. It
keeps the descriptive cuts -- platforms, zones, hour-of-week, boroughs, deadhead,
Pareto, weather and pay percentiles -- in one auditable place, with every number
traced to a CSV mart.

Run with::

    python -m excel_models.build_analytics_excel
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import Reference
from openpyxl.chart.data_source import AxDataSource, NumData, NumDataSource, NumVal
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.legend import Legend
from openpyxl.chart.marker import Marker
from openpyxl.chart.series import DataPoint, Series as ChartSeries, SeriesLabel
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.drawing.line import LineProperties
from openpyxl.styles import Alignment, Border, Font
from openpyxl.worksheet.worksheet import Worksheet

from excel_models import excel_style as st
from excel_models._wait import DataContractError, MartsNotReadyError, wait_for_fresh_marts

PACKAGE_DIR: Path = Path(__file__).resolve().parent
PROJECT_ROOT: Path = PACKAGE_DIR.parent
MARTS_DIR: Path = PROJECT_ROOT / "data" / "processed" / "marts"
KPI_PATH: Path = PROJECT_ROOT / "data" / "processed" / "kpi_snapshot.json"
OUTPUT_PATH: Path = PACKAGE_DIR / "nyc_tlc_analytics_workbook.xlsx"

SHEET_NAMES: tuple[str, ...] = (
    "README",
    "KPI Summary",
    "Platform Economics",
    "Zone Performance",
    "Hour-of-Week",
    "Boroughs",
    "Deadhead Risk",
    "Pareto",
    "Weather",
    "Pay Distribution",
)

SHEET_INDEX: tuple[tuple[str, str], ...] = (
    ("KPI Summary", "All headline metrics with English and Spanish labels."),
    ("Platform Economics", "Platform and service blocks plus implied hourly pay."),
    ("Zone Performance", "Every zone with at least 250 trips, filterable."),
    ("Hour-of-Week", "24x7 grids of implied hourly income and average speed."),
    ("Boroughs", "Borough totals and the five-borough trip split."),
    ("Deadhead Risk", "Zone wait risk with a pickups-per-hour scatter."),
    ("Pareto", "Cumulative driver pay against cumulative zones, 80/20 crossing."),
    ("Weather", "Weather regimes and daily trips against precipitation."),
    ("Pay Distribution", "Percentile pay by service and peak / off-peak."),
)

PROVENANCE: tuple[tuple[str, str, str], ...] = (
    (
        "NYC TLC Yellow Taxi Trip Records",
        "Yellow medallion fares, tips and driver pay.",
        "https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page",
    ),
    (
        "NYC TLC HVFHV Trip Records",
        "High-volume for-hire trips, platform and approach fields.",
        "https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page",
    ),
    (
        "NYC TLC Taxi Zone Lookup + Shapefile",
        "Zone, borough and spatial attribution.",
        "https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv",
    ),
    (
        "Open-Meteo ERA5 Archive",
        "Hourly precipitation and temperature covariates.",
        "https://open-meteo.com/en/docs/historical-weather-api",
    ),
)

DAY_ORDER: tuple[str, ...] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)

SERVICE_LABELS: dict[str, str] = {"hvfhv": "HVFHV", "yellow": "Yellow"}

KPI_KEYS: tuple[str, ...] = (
    "pipeline_version",
    "run_id",
    "total_trips",
    "analysis_window_start",
    "analysis_window_end",
)


# ---------------------------------------------------------------------------
# Data access
# ---------------------------------------------------------------------------


def _read_mart(filename: str, required: Sequence[str]) -> pd.DataFrame:
    """Read one mart and fail immediately if its contract has drifted."""
    path = MARTS_DIR / filename
    if not path.is_file():
        raise DataContractError(f"required mart not found: {path}")
    frame = pd.read_csv(path)
    missing = [column for column in required if column not in frame.columns]
    if missing:
        raise DataContractError(
            f"{filename} is missing required columns: {', '.join(missing)}"
        )
    if frame.empty:
        raise DataContractError(f"{filename} contains no rows")
    return frame


def _load_kpi() -> dict[str, Any]:
    """Load the KPI snapshot used for README metadata."""
    if not KPI_PATH.is_file():
        raise DataContractError(f"KPI snapshot not found: {KPI_PATH}")
    with KPI_PATH.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    missing = [key for key in KPI_KEYS if key not in payload]
    if missing:
        raise DataContractError(
            "kpi_snapshot.json is missing required keys: " + ", ".join(missing)
        )
    return payload


# ---------------------------------------------------------------------------
# Small presentation helpers
# ---------------------------------------------------------------------------


def _short_date(value: Any) -> str:
    """Render an ISO-ish timestamp as its calendar date."""
    return str(value)[:10]


def _kpi_format(unit: str, value: float) -> str:
    """Pick a display format from the unit in kpi_table.csv."""
    if unit == "%":
        return '0.0"%"'
    if unit == "ratio":
        return st.FMT_PCT
    if unit == "count":
        return st.FMT_INT
    if unit == "USD/h":
        return st.FMT_USD
    if unit == "USD":
        return st.FMT_USD_LARGE if abs(value) >= 1_000_000 else st.FMT_USD
    return st.FMT_DEC2


def _rank_column(series: pd.Series) -> pd.Series:
    """Convert a nullable integer rank into an Excel-safe object column."""
    numeric = pd.to_numeric(series, errors="coerce")
    return numeric.astype("Int64").astype(object).where(numeric.notna(), None)


def _cell_format(
    ws: Worksheet,
    bounds: st.TableBounds,
    column: str,
    number_format: str,
) -> None:
    """Apply a number format to one table column."""
    index = bounds.column_index(column)
    for row in range(bounds.first_row, bounds.last_row + 1):
        ws.cell(row=row, column=index).number_format = number_format


# ---------------------------------------------------------------------------
# Sheet builders
# ---------------------------------------------------------------------------


def _build_readme(ws: Worksheet, kpi: dict[str, Any], generated_label: str) -> None:
    """README: purpose, generation, provenance, refresh and sheet index."""
    for column, width in {"A": 2, "B": 27, "C": 62, "D": 52}.items():
        ws.column_dimensions[column].width = width

    row = st.title_block(
        ws,
        "NYC TLC Analytics Workbook",
        "Descriptive companion to the driver-economics model: platforms, zones, "
        "hour-of-week, deadhead, concentration, weather and pay distributions.",
        start_row=2,
        start_col=2,
        end_col=4,
        eyebrow="",
    )

    row = st.section_header(ws, row, "WHAT THIS WORKBOOK IS", start_col=2, end_col=4)
    st.merge_write(
        ws,
        row,
        2,
        row + 2,
        4,
        "Ten sheets built from the validated data marts of the NYC TLC analytics "
        f"platform. The analysis window is {_short_date(kpi['analysis_window_start'])} "
        f"to {_short_date(kpi['analysis_window_end'])} and covers "
        f"{int(kpi['total_trips']):,} cleaned trips. The workbook is descriptive: it "
        "reports what the data shows and leaves the causal and scenario work to "
        "the driver-economics model.",
        font=st.body_font(10, color=st.INK),
        fill=st.solid(st.LIGHT_GREY),
        alignment=Alignment(vertical="top", wrap_text=True, indent=1),
    )
    for offset in range(3):
        ws.row_dimensions[row + offset].height = 26
    st.box_border(ws, row, 2, row + 2, 4)
    row += 4

    row = st.section_header(ws, row, "HOW IT WAS GENERATED", start_col=2, end_col=4)
    st.merge_write(
        ws,
        row,
        2,
        row,
        4,
        "python -m excel_models.build_analytics_excel",
        font=Font(name=st.MONO_FONT, size=11, bold=True, color=st.NAVY),
        fill=st.solid(st.INPUT_BLUE),
        alignment=Alignment(horizontal="left", vertical="center", indent=1),
    )
    ws.row_dimensions[row].height = 24
    row += 1
    st.merge_write(
        ws,
        row,
        2,
        row + 1,
        4,
        "The builder waits for the fresh marts, reads every CSV from "
        "data/processed/marts plus kpi_snapshot.json, and writes this workbook. "
        "No value in any sheet is typed by hand. The generated stamp lives in the "
        "metadata below and in every sheet footer.",
        font=st.body_font(9, color=st.INK),
        alignment=Alignment(vertical="top", wrap_text=True, indent=1),
    )
    ws.row_dimensions[row].height = 24
    ws.row_dimensions[row + 1].height = 24
    row += 3

    row = st.section_header(ws, row, "DATA PROVENANCE", start_col=2, end_col=4)
    st.write_header_row(ws, row, ("Source", "What it contributes", "Reference"), start_col=2)
    row += 1
    for source, role, link in PROVENANCE:
        ws.cell(row=row, column=2, value=source).font = st.body_font(
            9, bold=True, color=st.NAVY
        )
        ws.cell(row=row, column=3, value=role).font = st.body_font(9, color=st.INK)
        link_cell = ws.cell(row=row, column=4, value=link)
        link_cell.font = st.body_font(8, color=st.NAVY, underline="single")
        link_cell.hyperlink = link
        for column in range(2, 5):
            ws.cell(row=row, column=column).alignment = Alignment(
                vertical="top", wrap_text=True
            )
            ws.cell(row=row, column=column).border = st.thin_side(st.BORDER_GREY, "hair")
        ws.row_dimensions[row].height = 30
        row += 1
    row += 1

    row = st.section_header(ws, row, "SHEET INDEX", start_col=2, end_col=4)
    for sheet_name, description in SHEET_INDEX:
        link_cell = ws.cell(row=row, column=2, value=sheet_name)
        st.hyperlink_sheet(link_cell, sheet_name)
        st.merge_write(
            ws,
            row,
            3,
            row,
            4,
            description,
            font=st.body_font(9, color=st.INK),
            alignment=Alignment(vertical="center", wrap_text=True),
        )
        st.box_border(ws, row, 2, row, 4)
        ws.row_dimensions[row].height = 20
        row += 1
    row += 1

    row = st.section_header(ws, row, "REFRESH", start_col=2, end_col=4)
    steps = (
        "1. Rebuild the marts: python run_pipeline.py",
        "2. Rebuild this workbook: python -m excel_models.build_analytics_excel",
        "3. Rebuild the model: python -m excel_models.build_excel_model",
    )
    for step in steps:
        st.merge_write(
            ws,
            row,
            2,
            row,
            4,
            step,
            font=st.body_font(9, color=st.INK),
            alignment=Alignment(vertical="center", wrap_text=True, indent=1),
        )
        ws.row_dimensions[row].height = 18
        row += 1
    row += 1

    st.merge_write(
        ws,
        row,
        2,
        row + 1,
        4,
        f"Pipeline {kpi['pipeline_version']} (run {kpi.get('run_id', 'n/a')}); "
        f"generated {generated_label}. The workbook opens with formulas marked "
        "for full recalculation; the descriptive sheets are value-only by design.",
        font=st.body_font(8, color=st.MUTED, italic=True),
        alignment=Alignment(vertical="top", wrap_text=True),
    )


def _build_kpi_summary(ws: Worksheet, kpi_table: pd.DataFrame) -> None:
    """Every headline KPI with bilingual labels."""
    row = st.title_block(
        ws,
        "KPI Summary",
        "The complete headline metric table, including the Spanish label used by "
        "the public site.",
        end_col=5,
    )
    row = st.write_note(
        ws,
        row,
        "Source: data/processed/marts/kpi_table.csv. Units are preserved; percent "
        "metrics are already expressed in percentage points.",
        end_col=5,
        color=st.SLATE,
    )

    table = kpi_table[["metric", "label_en", "label_es", "value", "unit"]].copy()
    table.columns = ("Metric", "Label (EN)", "Label (ES)", "Value", "Unit")
    table["Label (EN)"] = table["Label (EN)"].fillna("")
    table["Label (ES)"] = table["Label (ES)"].fillna("")
    bounds = st.write_data_sheet(
        ws,
        table,
        7,
        formats={"Value": st.FMT_DEC2},
        widths={
            "Metric": 34,
            "Label (EN)": 38,
            "Label (ES)": 38,
            "Value": 18,
            "Unit": 10,
        },
        wrap_columns=("Label (EN)", "Label (ES)"),
        row_height=24,
    )
    for excel_row in range(bounds.first_row, bounds.last_row + 1):
        unit = str(ws.cell(row=excel_row, column=5).value)
        value = float(ws.cell(row=excel_row, column=4).value)
        ws.cell(row=excel_row, column=4).number_format = _kpi_format(unit, value)
        ws.cell(row=excel_row, column=5).alignment = Alignment(
            horizontal="center", vertical="center"
        )

    st.write_note(
        ws,
        bounds.last_row + 2,
        "The Spanish label is the published translation; it is not an English "
        "string translated inside this workbook.",
        end_col=5,
    )


def _build_platform(ws: Worksheet, platform: pd.DataFrame, services: pd.DataFrame) -> None:
    """Platform and service blocks with an implied-hourly bar chart."""
    for column in range(1, 17):
        ws.column_dimensions[st.column_letter(column)].width = 14.0

    row = st.title_block(
        ws,
        "Platform Economics",
        "Who captures the fare, what the platform keeps and how the two service "
        "classes compare on a per-minute basis.",
        end_col=16,
    )
    row = st.write_note(
        ws,
        row,
        "Two labelled blocks follow. A blank take rate means the service is "
        "rate-regulated rather than platform-priced.",
        end_col=16,
        color=st.SLATE,
    )
    row = st.section_header(
        ws,
        row,
        "PLATFORM ECONOMICS - HVFHV PLATFORMS AND YELLOW MEDALLION",
        end_col=16,
    )
    platform = platform.rename(
        columns={
            "platform": "Platform",
            "service_type": "Service",
            "trips": "Trips",
            "base_fare": "Base fare",
            "tips": "Tips",
            "driver_pay": "Driver pay",
            "platform_gross": "Platform gross",
            "take_rate": "Take rate",
            "avg_revenue_per_min": "Revenue / min",
            "implied_hourly_usd": "Implied hourly",
            "avg_duration_mins": "Duration (min)",
            "avg_distance_miles": "Distance (mi)",
            "avg_tip_ratio": "Tip ratio",
            "avg_approach_minutes": "Approach (min)",
        }
    )
    platform["Service"] = (
        platform["Service"].map(SERVICE_LABELS).fillna(platform["Service"])
    )
    platform_formats = {
        "Trips": st.FMT_INT,
        "Base fare": st.FMT_USD_LARGE,
        "Tips": st.FMT_USD_LARGE,
        "Driver pay": st.FMT_USD_LARGE,
        "Platform gross": st.FMT_USD_LARGE,
        "Take rate": st.FMT_PCT,
        "Revenue / min": st.FMT_USD,
        "Implied hourly": st.FMT_USD,
        "Duration (min)": st.FMT_DEC1,
        "Distance (mi)": st.FMT_DEC2,
        "Tip ratio": st.FMT_PCT,
        "Approach (min)": st.FMT_DEC2,
    }
    platform_bounds = st.write_data_sheet(
        ws,
        platform,
        row,
        formats=platform_formats,
        widths={
            "Platform": 18,
            "Service": 12,
            "Trips": 13,
            "Base fare": 16,
            "Tips": 14,
            "Driver pay": 16,
            "Platform gross": 17,
            "Take rate": 11,
            "Revenue / min": 15,
            "Implied hourly": 15,
            "Duration (min)": 14,
            "Distance (mi)": 14,
            "Tip ratio": 12,
            "Approach (min)": 16,
        },
        wrap_columns=(),
        row_height=20,
        autofilter=False,
        freeze=False,
    )

    row = platform_bounds.last_row + 2
    row = st.section_header(
        ws,
        row,
        "SERVICE COMPARISON - YELLOW VS HVFHV",
        end_col=16,
    )
    services = services.copy()
    services["service_type"] = (
        services["service_type"].map(SERVICE_LABELS).fillna(services["service_type"])
    )
    services = services.rename(
        columns={
            "service_type": "Service",
            "trips": "Trips",
            "driver_pay": "Driver pay",
            "avg_fare": "Avg fare",
            "avg_driver_pay": "Avg driver pay",
            "avg_tip": "Avg tip",
            "avg_tip_ratio": "Tip ratio",
            "avg_duration_mins": "Duration (min)",
            "avg_distance_miles": "Distance (mi)",
            "avg_speed_mph": "Speed (mph)",
            "avg_revenue_per_min": "Revenue / min",
            "implied_hourly_usd": "Implied hourly",
            "pct_rush_hour": "Rush hour",
            "pct_weekend": "Weekend",
            "pct_airport": "Airport",
            "pct_manhattan": "Manhattan",
        }
    )
    service_formats = {
        "Trips": st.FMT_INT,
        "Driver pay": st.FMT_USD_LARGE,
        "Avg fare": st.FMT_USD,
        "Avg driver pay": st.FMT_USD,
        "Avg tip": st.FMT_USD,
        "Tip ratio": st.FMT_PCT,
        "Duration (min)": st.FMT_DEC1,
        "Distance (mi)": st.FMT_DEC2,
        "Speed (mph)": st.FMT_DEC2,
        "Revenue / min": st.FMT_USD,
        "Implied hourly": st.FMT_USD,
        "Rush hour": st.FMT_PCT,
        "Weekend": st.FMT_PCT,
        "Airport": st.FMT_PCT,
        "Manhattan": st.FMT_PCT,
    }
    service_bounds = st.write_data_sheet(
        ws,
        services,
        row,
        formats=service_formats,
        widths={
            "Service": 14,
            "Trips": 13,
            "Driver pay": 16,
            "Avg fare": 12,
            "Avg driver pay": 14,
            "Avg tip": 11,
            "Tip ratio": 12,
            "Duration (min)": 14,
            "Distance (mi)": 14,
            "Speed (mph)": 12,
            "Revenue / min": 15,
            "Implied hourly": 15,
            "Rush hour": 12,
            "Weekend": 12,
            "Airport": 11,
            "Manhattan": 12,
        },
        row_height=20,
        autofilter=False,
        freeze=False,
    )

    chart_values = Reference(
        ws,
        min_col=platform_bounds.column_index("Implied hourly"),
        min_row=platform_bounds.first_row,
        max_row=platform_bounds.last_row,
    )
    chart_categories = Reference(
        ws,
        min_col=platform_bounds.column_index("Platform"),
        min_row=platform_bounds.first_row,
        max_row=platform_bounds.last_row,
    )
    st.add_native_chart(
        ws,
        "bar",
        "Implied hourly driver income by platform (USD/h)",
        "A19",
        values=chart_values,
        categories=chart_categories,
        series_title="Implied hourly USD",
        y_title="",
        color=st.NAVY,
        number_format=st.FMT_USD,
        width=18.0,
        height=9.0,
    )
    st.write_note(
        ws,
        service_bounds.last_row + 2,
        "Implied hourly income is revenue per minute x 60, not a net wage: it "
        "excludes vehicle costs and deadhead time. Yellow shows no platform take "
        "rate because its fare is regulated.",
        end_col=16,
    )


def _build_zone_performance(ws: Worksheet, zones: pd.DataFrame) -> None:
    """All zones with at least 250 trips."""
    row = st.title_block(
        ws,
        "Zone Performance",
        "Every TLC pickup zone with at least 250 trips in the analysis window, "
        "not only the ranked top 40.",
        end_col=10,
    )
    eligible = zones[zones["total_trips"] >= 250].copy()
    eligible = eligible.sort_values("total_trips", ascending=False)
    row = st.write_note(
        ws,
        row,
        f"{len(eligible)} zones pass the 250-trip threshold. Rank is the "
        "five-borough composite rank; zones below the threshold, including "
        "Newark (EWR), are excluded from this table.",
        end_col=10,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "ZONE PERFORMANCE", end_col=10)

    table = pd.DataFrame(
        {
            "Zone": eligible["zone"],
            "Borough": eligible["borough"],
            "Trips": eligible["total_trips"].astype(int),
            "Driver pay": eligible["driver_pay_total"].astype(float),
            "Avg fare": eligible["avg_fare"].astype(float),
            "Avg driver pay": eligible["avg_driver_pay"].astype(float),
            "Earnings / working hour": eligible["earnings_per_working_hour"].astype(
                float
            ),
            "Expected deadhead (min)": eligible["expected_deadhead_mins"].astype(float),
            "Composite score": eligible["composite_score"].astype(float),
            "Rank": _rank_column(eligible["rank_eligible"]),
        }
    )
    bounds = st.write_data_sheet(
        ws,
        table,
        row,
        formats={
            "Trips": st.FMT_INT,
            "Driver pay": st.FMT_USD_LARGE,
            "Avg fare": st.FMT_USD,
            "Avg driver pay": st.FMT_USD,
            "Earnings / working hour": st.FMT_USD,
            "Expected deadhead (min)": st.FMT_DEC2,
            "Composite score": st.FMT_SCORE,
            "Rank": st.FMT_INT,
        },
        widths={
            "Zone": 34,
            "Borough": 14,
            "Trips": 13,
            "Driver pay": 17,
            "Avg fare": 12,
            "Avg driver pay": 14,
            "Earnings / working hour": 17,
            "Expected deadhead (min)": 18,
            "Composite score": 14,
            "Rank": 8,
        },
    )
    st.add_color_scale(
        ws,
        f"I{bounds.first_row}:I{bounds.last_row}",
        start_color=st.NEGATIVE_RED,
        mid_color=st.PALE_GOLD,
        end_color=st.POSITIVE_GREEN,
    )
    st.write_note(
        ws,
        bounds.last_row + 2,
        "Composite score combines earnings, tip propensity and demand density; "
        "the colour scale is descriptive, not a threshold for action.",
        end_col=10,
    )


def _build_hour_of_week(ws: Worksheet, heatmap: pd.DataFrame) -> None:
    """Two 24x7 grids: implied hourly income and average speed."""
    ws.column_dimensions["A"].width = 15
    for column in range(2, 26):
        ws.column_dimensions[st.column_letter(column)].width = 6.3

    row = st.title_block(
        ws,
        "Hour-of-Week",
        "The citywide weekly rhythm: when a working hour pays best and when "
        "traffic slows it down.",
        end_col=25,
    )
    row = st.write_note(
        ws,
        row,
        "Rows are Monday to Sunday; columns are pickup hours 00 to 23. Values are "
        "the trip-weighted average for all services in the analysis window.",
        end_col=25,
        color=st.SLATE,
    )

    def write_grid(
        frame: pd.DataFrame,
        value_column: str,
        title: str,
        top_row: int,
        number_format: str,
    ) -> int:
        st.merge_write(
            ws,
            top_row,
            1,
            top_row,
            25,
            title,
            font=st.body_font(10, bold=True, color=st.WHITE),
            fill=st.solid(st.SLATE),
            alignment=Alignment(vertical="center", indent=1),
        )
        ws.row_dimensions[top_row].height = 20
        header_row = top_row + 1
        headers = ("Day",) + tuple(range(24))
        st.write_header_row(ws, header_row, headers, height=22)
        for offset in range(1, 25):
            ws.cell(row=header_row, column=1 + offset).number_format = "00"
        pivot = frame.pivot(
            index="day_name",
            columns="pickup_hour",
            values=value_column,
        ).reindex(index=DAY_ORDER, columns=range(24))
        first_data_row = header_row + 1
        for day_offset, day in enumerate(DAY_ORDER):
            excel_row = first_data_row + day_offset
            label = ws.cell(row=excel_row, column=1, value=day)
            label.font = st.body_font(9, bold=True, color=st.NAVY)
            label.fill = st.solid(st.LIGHT_GREY)
            label.alignment = Alignment(vertical="center")
            for hour in range(24):
                cell = ws.cell(row=excel_row, column=2 + hour, value=pivot.loc[day, hour])
                cell.number_format = number_format
                cell.font = st.body_font(8, color=st.INK)
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.border = Border(
                    left=st.thin_side(st.BORDER_GREY, "hair"),
                    right=st.thin_side(st.BORDER_GREY, "hair"),
                    top=st.thin_side(st.BORDER_GREY, "hair"),
                    bottom=st.thin_side(st.BORDER_GREY, "hair"),
                )
            ws.row_dimensions[excel_row].height = 18
        last_row = first_data_row + len(DAY_ORDER) - 1
        st.add_color_scale(ws, f"B{first_data_row}:Y{last_row}")
        st.box_border(ws, header_row, 1, last_row, 25)
        return last_row + 2

    row = write_grid(
        heatmap,
        "implied_hourly_usd",
        "IMPLIED HOURLY DRIVER INCOME (USD/H)",
        row,
        st.FMT_USD,
    )
    row += 1
    row = write_grid(
        heatmap,
        "avg_speed_mph",
        "AVERAGE SPEED (MPH)",
        row,
        st.FMT_DEC1,
    )
    st.write_note(
        ws,
        row,
        "Implied hourly income is revenue per minute x 60 before vehicle costs and "
        "deadhead. The speed grid uses the same trip weights, so it can be read "
        "against the income grid directly.",
        end_col=25,
    )


def _build_boroughs(ws: Worksheet, boroughs: pd.DataFrame) -> None:
    """Borough summary with a five-borough trip-share pie."""
    row = st.title_block(
        ws,
        "Boroughs",
        "Trip volume, driver pay and service quality across the five boroughs.",
        end_col=10,
    )
    row = st.write_note(
        ws,
        row,
        "Unknown and EWR rows are retained in the table because they are real "
        "records, but excluded from the pie: EWR has 190 trips and would be "
        "invisible at scale.",
        end_col=10,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "BOROUGH SUMMARY", end_col=10)

    table = boroughs[
        [
            "borough",
            "trips",
            "driver_pay",
            "tips",
            "avg_revenue_per_min",
            "avg_speed_mph",
            "avg_distance_miles",
            "avg_duration_mins",
            "avg_tip_ratio",
        ]
    ].copy()
    table.columns = (
        "Borough",
        "Trips",
        "Driver pay",
        "Tips",
        "Avg revenue / min",
        "Avg speed (mph)",
        "Avg distance (mi)",
        "Avg duration (min)",
        "Tip ratio",
    )
    table["Share of trips"] = None
    bounds = st.write_data_sheet(
        ws,
        table,
        row,
        formats={
            "Trips": st.FMT_INT,
            "Driver pay": st.FMT_USD_LARGE,
            "Tips": st.FMT_USD_LARGE,
            "Avg revenue / min": st.FMT_USD,
            "Avg speed (mph)": st.FMT_DEC2,
            "Avg distance (mi)": st.FMT_DEC2,
            "Avg duration (min)": st.FMT_DEC2,
            "Tip ratio": st.FMT_PCT,
            "Share of trips": st.FMT_PCT,
        },
        widths={
            "Borough": 18,
            "Trips": 13,
            "Driver pay": 17,
            "Tips": 15,
            "Avg revenue / min": 15,
            "Avg speed (mph)": 14,
            "Avg distance (mi)": 15,
            "Avg duration (min)": 15,
            "Tip ratio": 11,
            "Share of trips": 13,
        },
    )
    for excel_row in range(bounds.first_row, bounds.last_row + 1):
        share = ws.cell(row=excel_row, column=10)
        share.value = (
            f"=B{excel_row}/SUM($B${bounds.first_row}:$B${bounds.last_row})"
        )
        share.number_format = st.FMT_PCT

    five_borough_rows = min(5, len(table))
    pie_values = Reference(
        ws,
        min_col=bounds.column_index("Trips"),
        min_row=bounds.first_row,
        max_row=bounds.first_row + five_borough_rows - 1,
    )
    pie_categories = Reference(
        ws,
        min_col=bounds.column_index("Borough"),
        min_row=bounds.first_row,
        max_row=bounds.first_row + five_borough_rows - 1,
    )
    chart = st.add_native_chart(
        ws,
        "pie",
        "Trip share by borough",
        "A20",
        values=pie_values,
        categories=pie_categories,
        series_title="Trips",
        color=st.NAVY,
        width=16.0,
        height=9.5,
        show_percent=True,
    )
    chart.title = None
    st.section_header(ws, 19, "TRIP SHARE BY BOROUGH", end_col=10)
    chart.dataLabels.showCatName = True
    chart.dataLabels.showVal = False
    chart.dataLabels.showSerName = False
    chart.dataLabels.showPercent = True
    chart.dataLabels.position = "outEnd"
    pie_colors = (
        st.NAVY,
        st.GOLD,
        st.SLATE,
        st.POSITIVE_GREEN,
        "8C9AAF",
    )
    series = chart.series[0]
    for index, color in enumerate(pie_colors[:five_borough_rows]):
        point = DataPoint(idx=index)
        point.graphicalProperties = GraphicalProperties(solidFill=color)
        series.data_points.append(point)
    st.write_note(
        ws,
        bounds.last_row + 2,
        "Share of trips is a live formula over the visible table. The pie uses the "
        "first five rows, which are the five boroughs after sorting by trip volume.",
        end_col=10,
    )


def _build_deadhead(ws: Worksheet, deadhead: pd.DataFrame) -> None:
    """Zone deadhead risk, sorted, with a pickups-vs-wait scatter."""
    row = st.title_block(
        ws,
        "Deadhead Risk",
        "Where a driver waits longest for the next trip, and how that wait relates "
        "to pickup density.",
        end_col=12,
    )
    ordered = deadhead.sort_values(
        ["deadhead_risk_decile", "expected_deadhead_mins"],
        ascending=[False, False],
    ).copy()
    row = st.write_note(
        ws,
        row,
        "Sorted by risk decile (10 = highest) and then expected deadhead minutes. "
        "Each scatter point is a TLC zone.",
        end_col=12,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "ZONE DEADHEAD RISK", end_col=12)

    table = ordered[
        [
            "deadhead_risk_decile",
            "zone",
            "borough",
            "trips",
            "hvfhv_trips",
            "mean_approach_mins",
            "median_approach_mins",
            "p90_approach_mins",
            "pct_approach_over_10min",
            "pickups_per_hour",
            "expected_deadhead_mins",
            "wait_rank",
        ]
    ].copy()
    table.columns = (
        "Risk decile",
        "Zone",
        "Borough",
        "Trips",
        "HVFHV trips",
        "Mean approach (min)",
        "Median approach (min)",
        "P90 approach (min)",
        "% over 10 min",
        "Pickups / hour",
        "Expected deadhead (min)",
        "Wait rank",
    )
    bounds = st.write_data_sheet(
        ws,
        table,
        row,
        formats={
            "Risk decile": st.FMT_INT,
            "Trips": st.FMT_INT,
            "HVFHV trips": st.FMT_INT,
            "Mean approach (min)": st.FMT_DEC2,
            "Median approach (min)": st.FMT_DEC2,
            "P90 approach (min)": st.FMT_DEC2,
            "% over 10 min": st.FMT_PCT,
            "Pickups / hour": st.FMT_DEC2,
            "Expected deadhead (min)": st.FMT_DEC2,
            "Wait rank": st.FMT_INT,
        },
        widths={
            "Risk decile": 11,
            "Zone": 34,
            "Borough": 14,
            "Trips": 12,
            "HVFHV trips": 13,
            "Mean approach (min)": 16,
            "Median approach (min)": 18,
            "P90 approach (min)": 16,
            "% over 10 min": 13,
            "Pickups / hour": 13,
            "Expected deadhead (min)": 18,
            "Wait rank": 10,
        },
    )
    x_values = bounds.reference(ws, "Pickups / hour")
    y_values = bounds.reference(ws, "Expected deadhead (min)")
    st.add_scatter_chart(
        ws,
        "Pickup density vs expected deadhead",
        "N6",
        x_values=x_values,
        y_values=y_values,
        series_title="Zones",
        x_title="Pickups per hour",
        y_title="Expected deadhead (min)",
        color=st.NAVY,
        number_format=st.FMT_DEC1,
        x_number_format=st.FMT_INT,
        width=17.0,
        height=9.5,
    )
    st.write_note(
        ws,
        bounds.last_row + 2,
        "Pickups per hour is measured from the same trip records; expected "
        "deadhead blends measured approach time with demand density. Decile 10 is "
        "the highest-risk group.",
        end_col=12,
    )


def _build_pareto(ws: Worksheet, pareto: pd.DataFrame) -> None:
    """Cumulative-pay Pareto curve with the 80% crossing marked."""
    row = st.title_block(
        ws,
        "Pareto",
        "How concentrated is driver pay across pickup zones? The curve answers the "
        "80/20 question with observed revenue rather than a rule of thumb.",
        end_col=7,
    )
    cumulative_pay = pareto["cumulative_share"].to_numpy(dtype=float)
    cumulative_zones = pareto["cumulative_zone_share"].to_numpy(dtype=float)
    crossing_position = len(cumulative_pay) - 1
    for index in range(1, len(cumulative_pay)):
        if cumulative_pay[index] >= 0.8:
            low_pay, high_pay = cumulative_pay[index - 1], cumulative_pay[index]
            low_zone, high_zone = cumulative_zones[index - 1], cumulative_zones[index]
            span = high_pay - low_pay
            fraction = 0.0 if span == 0 else (0.8 - low_pay) / span
            crossing_position = low_zone + fraction * (high_zone - low_zone)
            break
    zone_count = int(math.ceil(crossing_position * len(pareto)))
    crossing_share = crossing_position
    row = st.write_note(
        ws,
        row,
        f"80% of driver pay is reached with {crossing_share:.1%} of zones "
        f"({zone_count} of {len(pareto)}). The gold diamond marks that crossing.",
        end_col=7,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "CUMULATIVE DRIVER PAY BY ZONE", end_col=7)

    table = pareto[
        [
            "revenue_rank",
            "zone",
            "borough",
            "trips",
            "driver_pay",
            "cumulative_share",
            "cumulative_zone_share",
        ]
    ].copy()
    table.columns = (
        "Revenue rank",
        "Zone",
        "Borough",
        "Trips",
        "Driver pay",
        "Cumulative pay share",
        "Cumulative zone share",
    )
    bounds = st.write_data_sheet(
        ws,
        table,
        row,
        formats={
            "Revenue rank": st.FMT_INT,
            "Trips": st.FMT_INT,
            "Driver pay": st.FMT_USD_LARGE,
            "Cumulative pay share": st.FMT_PCT,
            "Cumulative zone share": st.FMT_PCT,
        },
        widths={
            "Revenue rank": 11,
            "Zone": 34,
            "Borough": 14,
            "Trips": 13,
            "Driver pay": 17,
            "Cumulative pay share": 16,
            "Cumulative zone share": 17,
        },
    )

    # Chart-only series carry literal values, so no helper cells are needed and
    # Excel cannot drop them for living in a hidden column.
    x_values = bounds.reference(ws, "Cumulative zone share")
    y_values = bounds.reference(ws, "Cumulative pay share")
    chart = st.add_scatter_chart(
        ws,
        "Pareto curve: driver pay vs zones",
        "I6",
        x_values=x_values,
        y_values=y_values,
        series_title="Observed zones",
        x_title="",
        y_title="",
        color=st.NAVY,
        number_format=st.FMT_PCT,
        x_number_format=st.FMT_PCT,
        width=17.0,
        height=10.0,
        with_line=True,
        marker_size=4,
    )
    level_x = AxDataSource(
        numLit=NumData(
            formatCode="General",
            ptCount=2,
            pt=[NumVal(idx=0, v=0.0), NumVal(idx=1, v=1.0)],
        )
    )
    level_y = NumDataSource(
        numLit=NumData(
            formatCode="General",
            ptCount=2,
            pt=[NumVal(idx=0, v=0.8), NumVal(idx=1, v=0.8)],
        )
    )
    level_series = ChartSeries(yVal=level_y, xVal=level_x)
    level_series.tx = SeriesLabel(v="80% level")
    level_series.marker = Marker(symbol="none")
    level_series.graphicalProperties = GraphicalProperties()
    level_series.graphicalProperties.line = LineProperties(
        solidFill=st.GOLD,
        w=12000,
        prstDash="dash",
    )
    chart.series.append(level_series)

    crossing_x = AxDataSource(
        numLit=NumData(
            formatCode="General",
            ptCount=1,
            pt=[NumVal(idx=0, v=crossing_position)],
        )
    )
    crossing_y = NumDataSource(
        numLit=NumData(
            formatCode="General",
            ptCount=1,
            pt=[NumVal(idx=0, v=0.8)],
        )
    )
    crossing_series = ChartSeries(yVal=crossing_y, xVal=crossing_x)
    crossing_series.tx = SeriesLabel(v="80% crossing")
    crossing_series.marker = Marker(symbol="diamond", size=14)
    crossing_series.graphicalProperties = GraphicalProperties()
    crossing_series.graphicalProperties.line = LineProperties(noFill=True)
    crossing_series.marker.graphicalProperties = GraphicalProperties(
        solidFill=st.GOLD
    )
    crossing_series.dLbls = DataLabelList()
    crossing_series.dLbls.showSerName = True
    crossing_series.dLbls.showVal = False
    chart.series.append(crossing_series)
    chart.legend = None
    chart.x_axis.scaling.min = 0.0
    chart.x_axis.scaling.max = 1.0
    chart.y_axis.scaling.min = 0.0
    chart.y_axis.scaling.max = 1.0
    chart.x_axis.majorUnit = 0.2
    chart.y_axis.majorUnit = 0.2

    st.write_note(
        ws,
        bounds.last_row + 2,
        "The 80% crossing is interpolated between the two observed zones that "
        "straddle the threshold. The table is not truncated at the crossing so a "
        "reader can audit the whole curve.",
        end_col=7,
    )


def _build_weather(
    ws: Worksheet,
    weather: pd.DataFrame,
    daily: pd.DataFrame,
) -> None:
    """Weather regimes and a daily trips-versus-precipitation combo chart."""
    row = st.title_block(
        ws,
        "Weather",
        "Do trips fall when it rains? The regime table shows the composition; the "
        "daily panel shows the time-series relationship.",
        end_col=8,
    )
    weather = weather.copy()
    weather["weather_regime"] = weather["weather_regime"].fillna("Unknown")
    row = st.write_note(
        ws,
        row,
        "Weather joins are hourly ERA5 observations. Five hours have no matched "
        "regime and are shown as Unknown rather than dropped.",
        end_col=8,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "WEATHER REGIME SUMMARY", end_col=6)

    weather_table = weather[
        [
            "weather_regime",
            "hourly_observations",
            "trips",
            "share_of_trips",
            "avg_precipitation_mm",
            "avg_temperature_c",
        ]
    ].copy()
    weather_table.columns = (
        "Weather regime",
        "Hours observed",
        "Trips",
        "Share of trips",
        "Avg precipitation (mm)",
        "Avg temperature (C)",
    )
    weather_bounds = st.write_data_sheet(
        ws,
        weather_table,
        row,
        formats={
            "Hours observed": st.FMT_INT,
            "Trips": st.FMT_INT,
            "Share of trips": st.FMT_PCT,
            "Avg precipitation (mm)": st.FMT_DEC2,
            "Avg temperature (C)": st.FMT_DEC1,
        },
        widths={
            "Weather regime": 20,
            "Hours observed": 14,
            "Trips": 14,
            "Share of trips": 13,
            "Avg precipitation (mm)": 17,
            "Avg temperature (C)": 17,
        },
        row_height=18,
    )

    row = weather_bounds.last_row + 2
    row = st.section_header(ws, row, "DAILY DEMAND AND PRECIPITATION", end_col=9)
    daily_table = daily[
        [
            "date_key",
            "trips",
            "driver_pay",
            "avg_revenue_per_min",
            "avg_speed_mph",
            "avg_precipitation_mm",
            "avg_temperature_c",
            "any_precipitation",
            "is_weekend",
        ]
    ].copy()
    daily_table.columns = (
        "Date",
        "Trips",
        "Driver pay",
        "Avg revenue / min",
        "Avg speed (mph)",
        "Precipitation (mm)",
        "Temperature (C)",
        "Any precipitation",
        "Weekend",
    )
    daily_bounds = st.write_data_sheet(
        ws,
        daily_table,
        row,
        formats={
            "Trips": st.FMT_INT,
            "Driver pay": st.FMT_USD_LARGE,
            "Avg revenue / min": st.FMT_USD,
            "Avg speed (mph)": st.FMT_DEC2,
            "Precipitation (mm)": st.FMT_DEC2,
            "Temperature (C)": st.FMT_DEC1,
            "Any precipitation": st.FMT_INT,
            "Weekend": st.FMT_INT,
        },
        widths={
            "Date": 12,
            "Trips": 13,
            "Driver pay": 16,
            "Avg revenue / min": 15,
            "Avg speed (mph)": 13,
            "Precipitation (mm)": 16,
            "Temperature (C)": 14,
            "Any precipitation": 15,
            "Weekend": 10,
        },
        row_height=17,
    )

    bar_values = Reference(
        ws,
        min_col=daily_bounds.column_index("Trips"),
        min_row=daily_bounds.header_row,
        max_row=daily_bounds.last_row,
    )
    line_values = Reference(
        ws,
        min_col=daily_bounds.column_index("Precipitation (mm)"),
        min_row=daily_bounds.header_row,
        max_row=daily_bounds.last_row,
    )
    categories = Reference(
        ws,
        min_col=daily_bounds.column_index("Date"),
        min_row=daily_bounds.first_row,
        max_row=daily_bounds.last_row,
    )
    chart = st.add_combo_chart(
        ws,
        "Daily trips (columns) vs precipitation (line)",
        "K6",
        bar_values=bar_values,
        bar_categories=categories,
        bar_title="Daily trips",
        line_values=line_values,
        line_title="Precipitation (mm)",
        x_title="",
        left_y_title="",
        right_y_title="Precipitation (mm)",
        left_format=st.FMT_INT,
        right_format=st.FMT_DEC1,
        right_min=0.0,
        right_max=15.0,
        right_major_unit=3.0,
        width=20.0,
        height=10.5,
    )
    chart.x_axis.tickLblSkip = 45
    chart.x_axis.tickMarkSkip = 45

    st.write_note(
        ws,
        daily_bounds.last_row + 2,
        "Early boundary days have no matched precipitation and are left blank, "
        "never filled with zero. The line uses a secondary axis; bar height and "
        "line height are therefore independent.",
        end_col=9,
    )


def _build_pay_distribution(ws: Worksheet, pay_stats: pd.DataFrame) -> None:
    """Percentile pay by service and peak / off-peak."""
    row = st.title_block(
        ws,
        "Pay Distribution",
        "The spread behind the average: percentile hourly income for each service "
        "and peak regime.",
        end_col=11,
    )
    row = st.write_note(
        ws,
        row,
        "Percentiles are computed by the pipeline over trip-level implied hourly "
        "income. The peak flag follows the pipeline's rush-hour definition.",
        end_col=11,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "PERCENTILE TABLE", end_col=11)

    table = pay_stats[
        [
            "service_type",
            "period",
            "n",
            "p10",
            "p25",
            "p50",
            "p75",
            "p90",
            "p99",
            "mean",
            "sd",
        ]
    ].copy()
    table.columns = (
        "Service",
        "Period",
        "n",
        "p10",
        "p25",
        "p50",
        "p75",
        "p90",
        "p99",
        "Mean",
        "SD",
    )
    table["Service"] = (
        table["Service"].map(SERVICE_LABELS).fillna(table["Service"])
    )
    bounds = st.write_data_sheet(
        ws,
        table,
        row,
        formats={
            "n": st.FMT_INT,
            "p10": st.FMT_USD,
            "p25": st.FMT_USD,
            "p50": st.FMT_USD,
            "p75": st.FMT_USD,
            "p90": st.FMT_USD,
            "p99": st.FMT_USD,
            "Mean": st.FMT_USD,
            "SD": st.FMT_USD,
        },
        widths={
            "Service": 13,
            "Period": 13,
            "n": 13,
            "p10": 11,
            "p25": 11,
            "p50": 11,
            "p75": 11,
            "p90": 11,
            "p99": 11,
            "Mean": 12,
            "SD": 11,
        },
        row_height=20,
    )

    row = bounds.last_row + 3
    st.write_note(
        ws,
        row,
        "CHART DATA - transposed so each service/period is a chart series.",
        end_col=6,
        color=st.SLATE,
        italic=False,
    )
    row += 1
    percentiles = ("p10", "p25", "p50", "p75", "p90", "p99")
    chart_frame = pd.DataFrame({"Percentile": list(percentiles)})
    ordered_stats = pay_stats.copy()
    ordered_stats["series_label"] = ordered_stats.apply(
        lambda record: (
            f"{SERVICE_LABELS.get(str(record['service_type']), str(record['service_type']))}"
            f" - {record['period']}"
        ),
        axis=1,
    )
    for _, record in ordered_stats.iterrows():
        chart_frame[str(record["series_label"])] = [
            float(record[percentile]) for percentile in percentiles
        ]
    chart_bounds = st.write_data_sheet(
        ws,
        chart_frame,
        row,
        formats={
            column: st.FMT_USD
            for column in chart_frame.columns
            if column != "Percentile"
        },
        widths={
            "Percentile": 12,
            **{column: 15 for column in chart_frame.columns if column != "Percentile"},
        },
        autofilter=False,
        freeze=False,
        banded=False,
        header_height=28,
    )

    chart = st.new_chart(
        "column",
        "Implied hourly income by percentile, service and peak regime (USD/h)",
        x_title="",
        y_title="",
        width=19.0,
        height=9.5,
        number_format=st.FMT_USD,
    )
    colors = (st.NAVY, st.GOLD, st.SLATE, st.POSITIVE_GREEN)
    for offset, column in enumerate(chart_frame.columns[1:]):
        values = Reference(
            ws,
            min_col=chart_bounds.column_index(column),
            min_row=chart_bounds.first_row,
            max_row=chart_bounds.last_row,
        )
        st.add_series(
            chart,
            values,
            None,
            column,
            color=colors[offset % len(colors)],
        )
    categories = Reference(
        ws,
        min_col=chart_bounds.column_index("Percentile"),
        min_row=chart_bounds.first_row,
        max_row=chart_bounds.last_row,
    )
    chart.set_categories(categories)
    chart.legend = Legend()
    chart.legend.position = "t"
    ws.add_chart(chart, f"A{chart_bounds.last_row + 2}")

    st.write_note(
        ws,
        chart_bounds.last_row + 22,
        "The group bars make dispersion visible: the median is a better central "
        "case than the mean for a right-skewed pay distribution. n is the number "
        "of trips behind each percentile.",
        end_col=11,
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def build_workbook(
    kpi: dict[str, Any],
    marts: dict[str, pd.DataFrame],
    generated_at: datetime,
) -> Workbook:
    """Build the analytics workbook in memory in the required sheet order."""
    generated_label = generated_at.strftime("%Y-%m-%d %H:%M UTC")
    run_date = generated_at.strftime("%Y-%m-%d")
    pipeline_version = str(kpi["pipeline_version"])

    workbook = Workbook()
    workbook.remove(workbook.active)

    readme = workbook.create_sheet("README")
    st.configure_sheet(readme, tab_color=st.GOLD, zoom=100)
    _build_readme(readme, kpi, generated_label)
    st.apply_footer(readme, pipeline_version, run_date)

    kpi_sheet = workbook.create_sheet("KPI Summary")
    st.configure_sheet(kpi_sheet)
    kpi_sheet.page_setup.fitToHeight = 1
    _build_kpi_summary(kpi_sheet, marts["kpi_table"])
    st.apply_footer(kpi_sheet, pipeline_version, run_date)

    platform_sheet = workbook.create_sheet("Platform Economics")
    st.configure_sheet(platform_sheet)
    _build_platform(
        platform_sheet,
        marts["platform_economics"],
        marts["service_comparison"],
    )
    st.apply_footer(platform_sheet, pipeline_version, run_date)

    zone_sheet = workbook.create_sheet("Zone Performance")
    st.configure_sheet(zone_sheet)
    _build_zone_performance(zone_sheet, marts["zone_scores"])
    st.apply_footer(zone_sheet, pipeline_version, run_date)

    heatmap_sheet = workbook.create_sheet("Hour-of-Week")
    st.configure_sheet(heatmap_sheet)
    _build_hour_of_week(heatmap_sheet, marts["heatmap_dow_hour"])
    st.apply_footer(heatmap_sheet, pipeline_version, run_date)

    borough_sheet = workbook.create_sheet("Boroughs")
    st.configure_sheet(borough_sheet)
    borough_sheet.page_setup.fitToHeight = 1
    _build_boroughs(borough_sheet, marts["borough_summary"])
    st.apply_footer(borough_sheet, pipeline_version, run_date)

    deadhead_sheet = workbook.create_sheet("Deadhead Risk")
    st.configure_sheet(deadhead_sheet)
    _build_deadhead(deadhead_sheet, marts["zone_deadhead_risk"])
    st.apply_footer(deadhead_sheet, pipeline_version, run_date)

    pareto_sheet = workbook.create_sheet("Pareto")
    st.configure_sheet(pareto_sheet)
    _build_pareto(pareto_sheet, marts["pareto_zones"])
    st.apply_footer(pareto_sheet, pipeline_version, run_date)

    weather_sheet = workbook.create_sheet("Weather")
    st.configure_sheet(weather_sheet)
    _build_weather(
        weather_sheet,
        marts["weather_impact"],
        marts["daily_demand"],
    )
    st.apply_footer(weather_sheet, pipeline_version, run_date)

    pay_sheet = workbook.create_sheet("Pay Distribution")
    st.configure_sheet(pay_sheet)
    pay_sheet.page_setup.fitToHeight = 1
    _build_pay_distribution(pay_sheet, marts["pay_stats"])
    st.apply_footer(pay_sheet, pipeline_version, run_date)

    st.document_properties(
        workbook,
        title="NYC TLC Analytics Workbook",
        subject="Descriptive analytics across platforms, zones, time and weather",
        description=(
            "Ten-sheet analytical workbook built from the NYC TLC marts. "
            f"Pipeline {pipeline_version}."
        ),
    )
    if tuple(workbook.sheetnames) != SHEET_NAMES:
        raise RuntimeError(
            f"sheet order drifted: expected {SHEET_NAMES}, got {tuple(workbook.sheetnames)}"
        )
    st.enable_formula_recalculation(workbook)
    return workbook


def _print_summary(workbook: Workbook, path: Path) -> None:
    """Print sheet names, row counts and formula-cell counts."""
    print(f"Wrote {path}")
    for sheet in workbook.worksheets:
        formulas = sum(
            1
            for row in sheet.iter_rows()
            for cell in row
            if isinstance(cell.value, str) and cell.value.startswith("=")
        )
        print(
            f"  {sheet.title:<24} {sheet.max_row:>4} rows "
            f"{sheet.max_column:>2} cols {formulas:>4} formulas"
        )


def main() -> int:
    """Entry point used by ``python -m excel_models.build_analytics_excel``."""
    try:
        wait_for_fresh_marts(base_dir=PROJECT_ROOT)
        kpi = _load_kpi()
        marts = {
            "kpi_table": _read_mart(
                "kpi_table.csv",
                ("metric", "label_en", "label_es", "value", "unit"),
            ),
            "platform_economics": _read_mart(
                "platform_economics.csv",
                (
                    "platform",
                    "service_type",
                    "trips",
                    "base_fare",
                    "tips",
                    "driver_pay",
                    "platform_gross",
                    "take_rate",
                    "avg_revenue_per_min",
                    "implied_hourly_usd",
                    "avg_duration_mins",
                    "avg_distance_miles",
                    "avg_tip_ratio",
                    "avg_approach_minutes",
                ),
            ),
            "service_comparison": _read_mart(
                "service_comparison.csv",
                (
                    "service_type",
                    "trips",
                    "driver_pay",
                    "avg_fare",
                    "avg_driver_pay",
                    "avg_tip",
                    "avg_tip_ratio",
                    "avg_duration_mins",
                    "avg_distance_miles",
                    "avg_speed_mph",
                    "avg_revenue_per_min",
                    "implied_hourly_usd",
                    "pct_rush_hour",
                    "pct_weekend",
                    "pct_airport",
                    "pct_manhattan",
                ),
            ),
            "zone_scores": _read_mart(
                "zone_scores.csv",
                (
                    "zone",
                    "borough",
                    "total_trips",
                    "driver_pay_total",
                    "avg_fare",
                    "avg_driver_pay",
                    "earnings_per_working_hour",
                    "expected_deadhead_mins",
                    "composite_score",
                    "rank_eligible",
                    "is_nyc_zone",
                ),
            ),
            "heatmap_dow_hour": _read_mart(
                "heatmap_dow_hour.csv",
                (
                    "day_name",
                    "pickup_hour",
                    "implied_hourly_usd",
                    "avg_speed_mph",
                ),
            ),
            "borough_summary": _read_mart(
                "borough_summary.csv",
                (
                    "borough",
                    "trips",
                    "driver_pay",
                    "tips",
                    "avg_revenue_per_min",
                    "avg_speed_mph",
                    "avg_distance_miles",
                    "avg_duration_mins",
                    "avg_tip_ratio",
                ),
            ),
            "zone_deadhead_risk": _read_mart(
                "zone_deadhead_risk.csv",
                (
                    "deadhead_risk_decile",
                    "zone",
                    "borough",
                    "trips",
                    "hvfhv_trips",
                    "mean_approach_mins",
                    "median_approach_mins",
                    "p90_approach_mins",
                    "pct_approach_over_10min",
                    "pickups_per_hour",
                    "expected_deadhead_mins",
                    "wait_rank",
                ),
            ),
            "pareto_zones": _read_mart(
                "pareto_zones.csv",
                (
                    "revenue_rank",
                    "zone",
                    "borough",
                    "trips",
                    "driver_pay",
                    "cumulative_share",
                    "cumulative_zone_share",
                ),
            ),
            "weather_impact": _read_mart(
                "weather_impact.csv",
                (
                    "weather_regime",
                    "hourly_observations",
                    "trips",
                    "share_of_trips",
                    "avg_precipitation_mm",
                    "avg_temperature_c",
                ),
            ),
            "daily_demand": _read_mart(
                "daily_demand.csv",
                (
                    "date_key",
                    "trips",
                    "driver_pay",
                    "avg_revenue_per_min",
                    "avg_speed_mph",
                    "avg_precipitation_mm",
                    "avg_temperature_c",
                    "any_precipitation",
                    "is_weekend",
                ),
            ),
            "pay_stats": _read_mart(
                "pay_stats.csv",
                (
                    "service_type",
                    "period",
                    "n",
                    "p10",
                    "p25",
                    "p50",
                    "p75",
                    "p90",
                    "p99",
                    "mean",
                    "sd",
                ),
            ),
        }
    except (MartsNotReadyError, DataContractError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    generated_at = datetime.now(timezone.utc)
    workbook = build_workbook(kpi, marts, generated_at)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(OUTPUT_PATH)
    _print_summary(workbook, OUTPUT_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
