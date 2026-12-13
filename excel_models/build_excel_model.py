"""Build ``driver_economics_model.xlsx`` from the validated TLC marts.

Why: this is the decision workbook. It answers three questions for a driver or
an operator -- what does an hour actually net, how sensitive is that number to
the platform take rate, and does the TLC minimum-pay floor cover a typical trip.
Every input is read from ``data/processed``; every derived cell that a user may
want to flex is a live Excel formula, so the workbook can be re-run by changing
an input rather than by re-running the pipeline.

Run with::

    python -m excel_models.build_excel_model
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import Reference
from openpyxl.styles import Alignment, Border, Font
from openpyxl.worksheet.pagebreak import Break
from openpyxl.worksheet.worksheet import Worksheet

from excel_models import excel_style as st
from excel_models._wait import DataContractError, MartsNotReadyError, wait_for_fresh_marts

PACKAGE_DIR: Path = Path(__file__).resolve().parent
PROJECT_ROOT: Path = PACKAGE_DIR.parent
MARTS_DIR: Path = PROJECT_ROOT / "data" / "processed" / "marts"
KPI_PATH: Path = PROJECT_ROOT / "data" / "processed" / "kpi_snapshot.json"
AUDIT_PATH: Path = PROJECT_ROOT / "data" / "processed" / "data_quality_audit.json"
OUTPUT_PATH: Path = PACKAGE_DIR / "driver_economics_model.xlsx"

SHEET_NAMES: tuple[str, ...] = (
    "Cover",
    "Executive Dashboard",
    "Unit Economics",
    "Take-Rate Matrix",
    "TLC Min Pay",
    "Zone Ranking",
    "Data Quality",
    "Assumptions & Sources",
)

KPI_KEYS: tuple[str, ...] = (
    "pipeline_version",
    "run_id",
    "total_trips",
    "total_driver_pay_usd",
    "avg_fare_usd",
    "avg_driver_pay_usd",
    "avg_tip_usd",
    "avg_duration_mins",
    "avg_distance_miles",
    "avg_speed_mph",
    "overall_tip_ratio",
    "hvfhv_take_rate",
    "avg_approach_minutes",
    "deadhead_share_of_working_time",
    "analysis_window_start",
    "analysis_window_end",
    "earnings_per_working_hour_usd",
    "earnings_per_productive_hour_usd",
    "miles_per_hour",
    "tlc_min_pay_compliance_rate",
    "tlc_min_pay_rate_per_minute",
    "tlc_min_pay_rate_per_mile",
    "tlc_min_pay_note",
    "utilisation_assumption_for_modelling",
)

PROVENANCE: tuple[tuple[str, str, str], ...] = (
    (
        "NYC TLC Yellow Taxi Trip Records",
        "Yellow medallion fares, tips, driver pay and trip timing.",
        "https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page",
    ),
    (
        "NYC TLC HVFHV Trip Records",
        "Uber / Lyft trips, platform take and measured approach times.",
        "https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page",
    ),
    (
        "NYC TLC Taxi Zone Lookup + Shapefile",
        "Zone names, borough attribution and spatial joins for 263 zones.",
        "https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv",
    ),
    (
        "Open-Meteo ERA5 Archive",
        "Hourly precipitation and temperature covariates for weather cuts.",
        "https://open-meteo.com/en/docs/historical-weather-api",
    ),
)

SHEET_INDEX: tuple[tuple[str, str], ...] = (
    ("Executive Dashboard", "Headline KPIs, platform pay and vehicle net income charts."),
    ("Unit Economics", "ICE / EV / TLC lease blocks at 20-60 weekly hours with live formulas."),
    ("Take-Rate Matrix", "2-D net hourly income grid plus a +5 pp take-rate shock."),
    ("TLC Min Pay", "Published rate schedules and a hypothetical floor calculator."),
    ("Zone Ranking", "Top 40 eligible NYC zones with composite score data bars."),
    ("Data Quality", "Rows in/out, retention and the cleaning rejection waterfall."),
    ("Assumptions & Sources", "Every model assumption with unit, evidence class and source."),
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
    """Load the KPI snapshot and verify the keys this workbook relies on."""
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


def _load_audit() -> dict[str, Any]:
    """Load the data-quality audit and verify the waterfall contract."""
    if not AUDIT_PATH.is_file():
        raise DataContractError(f"data quality audit not found: {AUDIT_PATH}")
    with AUDIT_PATH.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    cleaning = payload.get("cleaning")
    if not isinstance(cleaning, dict):
        raise DataContractError("data_quality_audit.json has no 'cleaning' object")
    waterfall = cleaning.get("waterfall")
    if not isinstance(waterfall, list) or not waterfall:
        raise DataContractError("data_quality_audit.json has no cleaning.waterfall list")
    required = {"reason", "rows", "share", "description"}
    for entry in waterfall:
        missing = required.difference(entry)
        if missing:
            raise DataContractError(
                "waterfall entry is missing: " + ", ".join(sorted(missing))
            )
    return payload


# ---------------------------------------------------------------------------
# Small presentation helpers
# ---------------------------------------------------------------------------


def _short_date(value: Any) -> str:
    """Render an ISO-ish timestamp as its calendar date."""
    return str(value)[:10]


def _vehicle_short(vehicle_code: str) -> str:
    """Map the mart's vehicle code to a chart-friendly label."""
    return {"ICE": "ICE sedan", "EV": "EV", "LEASE": "TLC lease"}.get(
        vehicle_code, vehicle_code
    )


def _write_meta_row(
    ws: Worksheet,
    row: int,
    label: str,
    value: str,
    *,
    label_col: int = 2,
    value_col: int = 3,
    end_col: int = 4,
) -> None:
    """Write one label/value metadata row on the cover."""
    label_cell = ws.cell(row=row, column=label_col, value=label)
    label_cell.font = st.body_font(9, bold=True, color=st.MUTED)
    label_cell.alignment = Alignment(vertical="top")
    st.merge_write(
        ws,
        row,
        value_col,
        row,
        end_col,
        value,
        font=st.body_font(10, color=st.INK),
        alignment=Alignment(vertical="top", wrap_text=True),
    )


def _fixed_weekly(unit_frame: pd.DataFrame, vehicle_code: str) -> int:
    """Recover the fixed weekly cost implied by the 40-hour model block."""
    row = unit_frame[
        (unit_frame["vehicle_code"] == vehicle_code)
        & (unit_frame["weekly_hours"] == 40)
    ]
    if row.empty:
        raise DataContractError(f"unit_economics.csv lacks a 40h row for {vehicle_code}")
    return int(round(float(row.iloc[0]["fixed_cost_per_hour_usd"]) * 40.0))


def _schedule_row(tlc_frame: pd.DataFrame, needle: str) -> pd.Series:
    """Return the TLC schedule whose name contains ``needle``."""
    match = tlc_frame[
        tlc_frame["schedule"].str.contains(needle, case=False, regex=False)
    ]
    if match.empty:
        raise DataContractError(f"tlc_min_pay_sensitivity.csv lacks schedule {needle!r}")
    return match.iloc[0]


# ---------------------------------------------------------------------------
# Sheet builders
# ---------------------------------------------------------------------------


def _build_cover(
    ws: Worksheet,
    kpi: dict[str, Any],
    audit: dict[str, Any],
    generated_label: str,
) -> None:
    """Cover: identity, provenance, governance and navigation."""
    for column, width in {"A": 2, "B": 27, "C": 48, "D": 50, "E": 28}.items():
        ws.column_dimensions[column].width = width

    st.merge_write(
        ws,
        2,
        2,
        2,
        5,
        "NYC TLC ANALYTICS PLATFORM",
        font=st.body_font(9, bold=True, color=st.GOLD),
    )
    st.merge_write(
        ws,
        3,
        2,
        3,
        5,
        "Driver Economics Model",
        font=Font(name=st.TITLE_FONT, size=30, bold=True, color=st.NAVY),
    )
    st.merge_write(
        ws,
        4,
        2,
        4,
        5,
        "Unit economics, take-rate sensitivity and minimum-pay coverage for the "
        "New York for-hire market.",
        font=st.body_font(11, color=st.SLATE, italic=True),
        alignment=Alignment(wrap_text=True, vertical="center"),
    )
    ws.row_dimensions[4].height = 30
    for column in range(2, 6):
        ws.cell(row=6, column=column).fill = st.solid(st.GOLD)
    ws.row_dimensions[6].height = 3

    analysis_window = audit.get("analysis_window", {})
    months = analysis_window.get("months", [])
    month_text = ", ".join(str(month) for month in months) if months else "n/a"
    analysis_text = f"{analysis_window.get('year', 'n/a')} (months {month_text})"

    metadata = (
        ("Prepared by", "Financial Modelling, NYC TLC Analytics Platform"),
        (
            "Data window",
            f"{_short_date(kpi['analysis_window_start'])} to "
            f"{_short_date(kpi['analysis_window_end'])}",
        ),
        ("Analysis window", analysis_text),
        ("Generated", generated_label),
        (
            "Pipeline version",
            f"{kpi['pipeline_version']} (run {kpi.get('run_id', 'n/a')})",
        ),
    )
    row = 8
    for label, value in metadata:
        _write_meta_row(ws, row, label, value)
        ws.row_dimensions[row].height = 20
        row += 1

    row = 15
    row = st.section_header(ws, row, "DATA PROVENANCE", start_col=2, end_col=5)
    st.write_header_row(ws, row, ("Source", "What it contributes", "Reference"), start_col=2)
    ws.merge_cells(start_row=row, start_column=4, end_row=row, end_column=5)
    row += 1
    first_source_row = row
    for source, role, link in PROVENANCE:
        st.merge_write(
            ws,
            row,
            2,
            row,
            2,
            source,
            font=st.body_font(9, bold=True, color=st.NAVY),
            alignment=Alignment(vertical="top", wrap_text=True),
        )
        st.merge_write(
            ws,
            row,
            3,
            row,
            3,
            role,
            font=st.body_font(9, color=st.INK),
            alignment=Alignment(vertical="top", wrap_text=True),
        )
        cell = st.merge_write(
            ws,
            row,
            4,
            row,
            5,
            link,
            font=st.body_font(8, color=st.NAVY, underline="single"),
            alignment=Alignment(vertical="top", wrap_text=True),
        )
        cell.hyperlink = link
        st.box_border(ws, row, 2, row, 5)
        ws.row_dimensions[row].height = 34
        row += 1

    row += 1
    row = st.section_header(ws, row, "NAVIGATION", start_col=2, end_col=5)
    st.write_header_row(ws, row, ("Sheet", "Contents"), start_col=2)
    ws.merge_cells(start_row=row, start_column=3, end_row=row, end_column=5)
    row += 1
    for sheet_name, description in SHEET_INDEX:
        link_cell = ws.cell(row=row, column=2, value=sheet_name)
        st.hyperlink_sheet(link_cell, sheet_name)
        st.merge_write(
            ws,
            row,
            3,
            row,
            5,
            description,
            font=st.body_font(9, color=st.INK),
            alignment=Alignment(vertical="center", wrap_text=True),
        )
        st.box_border(ws, row, 2, row, 5)
        ws.row_dimensions[row].height = 20
        row += 1

    row += 1
    st.write_note(
        ws,
        row,
        "All figures in this workbook are derived from the marts listed above. "
        "No KPI is typed by hand; the only editable cells are the light-blue inputs.",
        end_col=5,
        start_col=2,
    )


def _build_dashboard(
    ws: Worksheet,
    kpi: dict[str, Any],
    platform: pd.DataFrame,
    unit_frame: pd.DataFrame,
) -> None:
    """Executive dashboard: ten KPI tiles and two native charts."""
    for column in range(1, 16):
        ws.column_dimensions[st.column_letter(column)].width = 11.0

    row = st.title_block(
        ws,
        "Executive Dashboard",
        "What a working hour earns, who captures the fare, and how the vehicle "
        "choice changes the answer.",
        end_col=15,
    )
    row = st.section_header(ws, row, "HEADLINE KPIs", end_col=15)

    tiles = (
        st.KpiTile("Total trips", kpi["total_trips"], st.FMT_INT, "Cleaned trips, all services"),
        st.KpiTile(
            "Total driver pay",
            kpi["total_driver_pay_usd"],
            st.FMT_USD_LARGE,
            "Driver compensation, all services",
        ),
        st.KpiTile(
            "Avg driver pay / trip",
            kpi["avg_driver_pay_usd"],
            st.FMT_USD,
            "Including tips",
        ),
        st.KpiTile(
            "Earnings / working hour",
            kpi["earnings_per_working_hour_usd"],
            st.FMT_USD,
            "Deadhead-aware",
        ),
        st.KpiTile(
            "HVFHV take rate",
            kpi["hvfhv_take_rate"],
            st.FMT_PCT,
            "Platform gross retained",
        ),
        st.KpiTile("Avg fare", kpi["avg_fare_usd"], st.FMT_USD, "Base passenger fare"),
        st.KpiTile(
            "Avg trip duration",
            kpi["avg_duration_mins"],
            st.FMT_DEC1,
            "Minutes",
        ),
        st.KpiTile(
            "Avg trip distance",
            kpi["avg_distance_miles"],
            st.FMT_DEC2,
            "Miles",
        ),
        st.KpiTile(
            "Tip ratio",
            kpi["overall_tip_ratio"],
            st.FMT_PCT,
            "Tips / base fare",
        ),
        st.KpiTile(
            "TLC floor coverage",
            kpi["tlc_min_pay_compliance_rate"],
            st.FMT_PCT,
            "HVFHV trips at or above floor",
        ),
    )
    row = st.kpi_tile_grid(ws, tiles, row, columns=5, tile_width=3)
    row = st.write_note(
        ws,
        row,
        f"Source: data/processed/kpi_snapshot.json, pipeline {kpi['pipeline_version']} "
        f"(run {kpi.get('run_id', 'n/a')}).",
        end_col=15,
    )
    row += 1
    row = st.section_header(
        ws,
        row,
        "MARKET STRUCTURE AND VEHICLE ECONOMICS",
        end_col=15,
    )

    platform_chart_data = platform[["platform", "driver_pay"]].copy()
    platform_chart_data.columns = ["Platform", "Driver pay (USD)"]
    platform_bounds = st.write_data_sheet(
        ws,
        platform_chart_data,
        39,
        formats={"Driver pay (USD)": st.FMT_USD_LARGE},
        widths={"Platform": 18, "Driver pay (USD)": 18},
        autofilter=False,
        freeze=False,
        banded=False,
        header_height=24,
    )

    unit_chart_data = unit_frame[unit_frame["weekly_hours"] == 40][
        ["vehicle_code", "net_hourly_usd"]
    ].copy()
    unit_chart_data["Vehicle"] = unit_chart_data["vehicle_code"].map(_vehicle_short)
    unit_chart_data = unit_chart_data[["Vehicle", "net_hourly_usd"]]
    unit_chart_data.columns = ["Vehicle", "Net hourly (USD/h)"]
    unit_bounds = st.write_data_sheet(
        ws,
        unit_chart_data,
        39,
        start_col=9,
        formats={"Net hourly (USD/h)": st.FMT_USD},
        widths={"Vehicle": 18, "Net hourly (USD/h)": 18},
        autofilter=False,
        freeze=False,
        banded=False,
        header_height=24,
    )

    platform_values = Reference(
        ws,
        min_col=platform_bounds.column_index("Driver pay (USD)"),
        min_row=platform_bounds.first_row,
        max_row=platform_bounds.last_row,
    )
    platform_categories = Reference(
        ws,
        min_col=platform_bounds.column_index("Platform"),
        min_row=platform_bounds.first_row,
        max_row=platform_bounds.last_row,
    )
    st.add_native_chart(
        ws,
        "bar",
        "Driver pay by platform (USD)",
        "A18",
        values=platform_values,
        categories=platform_categories,
        series_title="Driver pay",
        y_title="",
        color=st.NAVY,
        number_format=st.FMT_USD_LARGE,
        width=17.0,
        height=8.8,
    )

    unit_values = Reference(
        ws,
        min_col=unit_bounds.column_index("Net hourly (USD/h)"),
        min_row=unit_bounds.first_row,
        max_row=unit_bounds.last_row,
    )
    unit_categories = Reference(
        ws,
        min_col=unit_bounds.column_index("Vehicle"),
        min_row=unit_bounds.first_row,
        max_row=unit_bounds.last_row,
    )
    st.add_native_chart(
        ws,
        "column",
        "Net hourly income at 40 h/week (USD/h)",
        "I18",
        values=unit_values,
        categories=unit_categories,
        series_title="Net hourly",
        y_title="",
        color=st.GOLD,
        number_format=st.FMT_USD_LARGE,
        width=17.0,
        height=8.8,
    ).y_axis.majorUnit = 1.0

    st.write_note(
        ws,
        35,
        "Driver pay includes tips and is shown at total-USD scale. Net hourly income "
        "uses the ICE / EV / TLC-lease cost model on the Unit Economics sheet.",
        end_col=15,
    )
    st.write_note(
        ws,
        38,
        "CHART INPUTS - read directly from the marts above; no value is typed by hand.",
        end_col=15,
        color=st.SLATE,
        italic=False,
    )


def _build_unit_economics(ws: Worksheet, unit_frame: pd.DataFrame) -> None:
    """One block per weekly-hours level, with live net-income formulas."""
    widths = {
        "A": 30,
        "B": 14,
        "C": 16,
        "D": 15,
        "E": 14,
        "F": 16,
        "G": 17,
        "H": 14,
        "I": 12,
    }
    for column, width in widths.items():
        ws.column_dimensions[column].width = width

    row = st.title_block(
        ws,
        "Unit Economics",
        "ICE owner-operator, EV owner-operator and TLC lease at five weekly-hours "
        "levels. Net income is a formula, not a pasted value.",
        end_col=9,
    )
    row = st.write_note(
        ws,
        row,
        "Formula chain: net / h = gross / h - variable / h - fixed / h; "
        "net / week = net / h x weekly hours; net / year = net / week x 50 weeks. "
        "Edit the blue hours cell in any block to re-drive that block.",
        end_col=9,
        color=st.SLATE,
    )

    headers = (
        "Vehicle",
        "Gross / h",
        "Variable cost / h",
        "Fixed cost / h",
        "Net / h",
        "Net / week",
        "Net / year",
        "Cost / mile",
        "Miles / h",
    )
    for weekly_hours in (20, 30, 40, 50, 60):
        row = st.section_header(
            ws,
            row,
            f"{weekly_hours} hours per week",
            end_col=9,
        )
        hours_row = row
        ws.cell(row=hours_row, column=1, value="Weekly hours (input)").font = st.body_font(
            9, bold=True, color=st.NAVY
        )
        input_cell = ws.cell(row=hours_row, column=2, value=weekly_hours)
        st.style_input_cell(input_cell)
        input_cell.number_format = st.FMT_INT
        st.merge_write(
            ws,
            hours_row,
            3,
            hours_row,
            9,
            "Blue cell is an input. Weekly and annual net income recalculate from it.",
            font=st.body_font(8, color=st.MUTED, italic=True),
            alignment=Alignment(vertical="center", indent=1),
        )
        ws.row_dimensions[hours_row].height = 20
        row += 1

        header_row = row
        st.write_header_row(ws, header_row, headers)
        row += 1

        block = unit_frame[unit_frame["weekly_hours"] == weekly_hours].copy()
        block = block.set_index("vehicle_code").reindex(["ICE", "EV", "LEASE"])
        if block["gross_hourly_usd"].isna().any():
            raise DataContractError(
                f"unit_economics.csv lacks ICE/EV/LEASE rows at {weekly_hours}h"
            )
        for vehicle_code in ("ICE", "EV", "LEASE"):
            record = block.loc[vehicle_code]
            ws.cell(row=row, column=1, value=record["vehicle_en"]).font = st.body_font(
                9, bold=True, color=st.INK
            )
            gross = ws.cell(row=row, column=2, value=float(record["gross_hourly_usd"]))
            variable = ws.cell(
                row=row,
                column=3,
                value=float(record["variable_cost_per_hour_usd"]),
            )
            fixed = ws.cell(
                row=row,
                column=4,
                value=float(record["fixed_cost_per_hour_usd"]),
            )
            net = ws.cell(row=row, column=5, value=f"=B{row}-C{row}-D{row}")
            weekly = ws.cell(row=row, column=6, value=f"=E{row}*$B${hours_row}")
            annual = ws.cell(row=row, column=7, value=f"=F{row}*50")
            cost_mile = ws.cell(
                row=row,
                column=8,
                value=float(record["variable_cost_per_mile_usd"]),
            )
            miles = ws.cell(row=row, column=9, value=float(record["miles_per_hour"]))
            for cell in (gross, variable, fixed, net):
                cell.number_format = st.FMT_USD
            weekly.number_format = st.FMT_USD
            annual.number_format = st.FMT_USD_LARGE
            cost_mile.number_format = st.FMT_USD_4
            miles.number_format = st.FMT_DEC2
            for column in range(1, 10):
                cell = ws.cell(row=row, column=column)
                if column != 1:
                    cell.font = st.body_font(9, color=st.INK)
                cell.border = Border(bottom=st.thin_side(st.BORDER_GREY, "hair"))
            net.font = st.body_font(9, bold=True, color=st.POSITIVE_GREEN)
            ws.row_dimensions[row].height = 18
            row += 1

        st.box_border(ws, header_row, 1, row - 1, 9)
        row += 1

    st.write_note(
        ws,
        row,
        "Cost per mile is the sum of fuel or energy, maintenance, commercial "
        "insurance and depreciation. The TLC lease prices maintenance, insurance "
        "and depreciation into the weekly rent, so only fuel remains variable. "
        "Inputs are published to cents, so formula weekly and annual net income "
        "can differ by a few cents from the mart's unrounded values.",
        end_col=9,
    )


def _build_take_rate_matrix(
    ws: Worksheet,
    sensitivity: pd.DataFrame,
    kpi: dict[str, Any],
    unit_frame: pd.DataFrame,
) -> None:
    """2-D take-rate / utilisation surface plus a +5 pp shock."""
    widths = {"A": 34, "B": 13, "C": 13, "D": 13, "E": 13, "F": 13, "G": 13, "H": 13}
    for column, width in widths.items():
        ws.column_dimensions[column].width = width

    row = st.title_block(
        ws,
        "Take-Rate Matrix",
        "Net hourly driver income across the platform take rate and working-time "
        "utilisation. The grid is the mart surface; the shock block is live.",
        end_col=8,
    )
    row = st.write_note(
        ws,
        row,
        "Rows: platform take rate. Columns: utilisation (productive share of a "
        "working hour). Cells: net hourly income in USD after vehicle variable cost.",
        end_col=8,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "NET HOURLY INCOME SURFACE (USD/H)", end_col=8)

    pivot = sensitivity.pivot(
        index="take_rate",
        columns="utilisation",
        values="net_hourly_usd",
    ).sort_index(axis=0).sort_index(axis=1)
    take_rates = [float(value) for value in pivot.index]
    utilisations = [float(value) for value in pivot.columns]

    header_row = row
    st.write_header_row(
        ws,
        header_row,
        ("Take rate \\ utilisation",) + tuple(f"{value:.0%}" for value in utilisations),
    )
    for offset, utilisation in enumerate(utilisations):
        ws.cell(row=header_row, column=2 + offset).number_format = st.FMT_PCT

    first_data_row = header_row + 1
    for row_offset, take_rate in enumerate(take_rates):
        excel_row = first_data_row + row_offset
        label = ws.cell(row=excel_row, column=1, value=take_rate)
        label.number_format = st.FMT_PCT
        label.font = st.body_font(10, bold=True, color=st.NAVY)
        label.fill = st.solid(st.LIGHT_GREY)
        label.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        for column_offset, utilisation in enumerate(utilisations):
            cell = ws.cell(
                row=excel_row,
                column=2 + column_offset,
                value=float(pivot.loc[take_rate, utilisation]),
            )
            cell.number_format = st.FMT_USD
            cell.font = st.body_font(10, color=st.INK)
            cell.alignment = Alignment(horizontal="right", vertical="center")
            cell.border = Border(
                left=st.thin_side(st.BORDER_GREY, "hair"),
                right=st.thin_side(st.BORDER_GREY, "hair"),
                top=st.thin_side(st.BORDER_GREY, "hair"),
                bottom=st.thin_side(st.BORDER_GREY, "hair"),
            )
        ws.row_dimensions[excel_row].height = 20

    last_data_row = first_data_row + len(take_rates) - 1
    last_col_letter = st.column_letter(1 + len(utilisations))
    st.add_color_scale(
        ws,
        f"B{first_data_row}:{last_col_letter}{last_data_row}",
        mid_type="num",
        mid_value=25.0,
    )
    st.box_border(ws, header_row, 1, last_data_row, 1 + len(utilisations))

    row = last_data_row + 2
    row = st.write_note(
        ws,
        row,
        "Cells are read from take_rate_sensitivity.csv. The colour scale is fixed "
        "at USD 25/h as the mid-point, a transparent reference for a full-time "
        "living wage rather than a data-driven midpoint.",
        end_col=8,
    )
    row += 1
    row = st.section_header(
        ws,
        row,
        "SHOCK: +5 PERCENTAGE POINTS ON TAKE RATE AT OBSERVED UTILISATION",
        end_col=8,
    )

    ice_40 = unit_frame[
        (unit_frame["vehicle_code"] == "ICE") & (unit_frame["weekly_hours"] == 40)
    ]
    if ice_40.empty:
        raise DataContractError("unit_economics.csv lacks the ICE 40h row")
    variable_per_mile = float(ice_40.iloc[0]["variable_cost_per_mile_usd"])

    observed_take_row = row
    observed_util_row = row + 1
    productive_row = row + 2
    gross_hour_row = row + 3
    variable_mile_row = row + 4
    miles_hour_row = row + 5
    variable_hour_row = row + 6
    net_base_row = row + 7
    net_shock_row = row + 8
    impact_row = row + 9
    weekly_row = row + 10
    annual_row = row + 11

    shock_rows: tuple[tuple[int, str, Any, str, str], ...] = (
        (
            observed_take_row,
            "Observed HVFHV take rate",
            float(kpi["hvfhv_take_rate"]),
            st.FMT_PCT,
            "kpi_snapshot.hvfhv_take_rate (measured)",
        ),
        (
            observed_util_row,
            "Observed utilisation",
            float(kpi["utilisation_assumption_for_modelling"]),
            st.FMT_PCT,
            "kpi_snapshot.utilisation_assumption_for_modelling",
        ),
        (
            productive_row,
            "Gross bookable revenue / productive hour",
            float(kpi["earnings_per_productive_hour_usd"]),
            st.FMT_USD,
            "kpi_snapshot.earnings_per_productive_hour_usd",
        ),
        (
            gross_hour_row,
            "Gross booking / working hour",
            f"=B{productive_row}*B{observed_util_row}",
            st.FMT_USD,
            "Productive hourly revenue x utilisation",
        ),
        (
            variable_mile_row,
            "Vehicle variable cost / mile (ICE)",
            variable_per_mile,
            st.FMT_USD_4,
            "unit_economics.csv, ICE variable_cost_per_mile_usd",
        ),
        (
            miles_hour_row,
            "Miles / working hour",
            float(kpi["miles_per_hour"]),
            st.FMT_DEC2,
            "kpi_snapshot.miles_per_hour",
        ),
        (
            variable_hour_row,
            "Vehicle variable cost / working hour",
            f"=B{variable_mile_row}*B{miles_hour_row}*B{observed_util_row}",
            st.FMT_USD,
            "Cost / mile x miles / hour x utilisation",
        ),
        (
            net_base_row,
            "Net hourly at observed take rate",
            f"=(1-B{observed_take_row})*B{gross_hour_row}-B{variable_hour_row}",
            st.FMT_USD,
            "Driver keeps (1 - take rate) of gross booking",
        ),
        (
            net_shock_row,
            "Net hourly at take rate + 5 pp",
            f"=(1-B{observed_take_row}-0.05)*B{gross_hour_row}-B{variable_hour_row}",
            st.FMT_USD,
            "Same gross booking, 5 pp less to the driver",
        ),
        (
            impact_row,
            "Net hourly impact of +5 pp",
            f"=B{net_shock_row}-B{net_base_row}",
            st.FMT_USD,
            "Shock minus base",
        ),
        (
            weekly_row,
            "Net weekly impact (40 h)",
            f"=B{impact_row}*40",
            st.FMT_USD,
            "Hourly impact x 40",
        ),
        (
            annual_row,
            "Net annual impact (50 weeks)",
            f"=B{weekly_row}*50",
            st.FMT_USD,
            "Weekly impact x 50",
        ),
    )

    for excel_row, label, value, number_format, note in shock_rows:
        label_cell = ws.cell(row=excel_row, column=1, value=label)
        label_cell.font = st.body_font(9, color=st.INK)
        label_cell.alignment = Alignment(vertical="center")
        value_cell = ws.cell(row=excel_row, column=2, value=value)
        value_cell.number_format = number_format
        value_cell.font = st.body_font(10, bold=True, color=st.NAVY)
        value_cell.alignment = Alignment(horizontal="right", vertical="center")
        st.merge_write(
            ws,
            excel_row,
            3,
            excel_row,
            8,
            note,
            font=st.body_font(8, color=st.MUTED, italic=True),
            alignment=Alignment(vertical="center", indent=1),
        )
        st.box_border(ws, excel_row, 1, excel_row, 2)
        ws.row_dimensions[excel_row].height = 18

    for excel_row in (impact_row, weekly_row, annual_row):
        ws.cell(row=excel_row, column=2).font = st.body_font(
            10, bold=True, color=st.NEGATIVE_RED
        )


def _build_tlc_min_pay(
    ws: Worksheet,
    tlc: pd.DataFrame,
    kpi: dict[str, Any],
) -> None:
    """Published rate schedules plus a live hypothetical-rate calculator."""
    widths = {
        "A": 44,
        "B": 12,
        "C": 12,
        "D": 15,
        "E": 13,
        "F": 19,
        "G": 14,
        "H": 17,
    }
    for column, width in widths.items():
        ws.column_dimensions[column].width = width

    row = st.title_block(
        ws,
        "TLC Min Pay",
        "The New York City minimum driver-pay rule for high-volume for-hire "
        "vehicles, applied to a typical citywide trip.",
        end_col=8,
    )
    st.merge_write(
        ws,
        row,
        1,
        row,
        8,
        "floor = per_minute * trip_time + per_mile * trip_miles",
        font=Font(name=st.MONO_FONT, size=13, bold=True, color=st.NAVY),
        fill=st.solid(st.LIGHT_GREY),
        alignment=Alignment(horizontal="center", vertical="center"),
    )
    ws.row_dimensions[row].height = 32
    row += 2

    row = st.section_header(ws, row, "PUBLISHED RATE SCHEDULES", end_col=8)
    schedule_headers = (
        "Schedule",
        "Per minute",
        "Per mile",
        "Trips tested",
        "Coverage rate",
        "Avg driver pay net tolls",
        "Avg floor",
        "Floor on typical trip",
    )
    schedule_frame = tlc[
        [
            "schedule",
            "per_minute",
            "per_mile",
            "trips",
            "coverage_rate",
            "avg_driver_pay_net_tolls",
            "avg_floor_usd",
        ]
    ].copy()
    schedule_frame.columns = (
        "Schedule",
        "Per minute",
        "Per mile",
        "Trips tested",
        "Coverage rate",
        "Avg driver pay net tolls",
        "Avg floor",
    )
    schedule_frame["Floor on typical trip"] = None
    schedule_bounds = st.write_data_sheet(
        ws,
        schedule_frame,
        row,
        formats={
            "Per minute": st.FMT_USD_4,
            "Per mile": st.FMT_USD_4,
            "Trips tested": st.FMT_INT,
            "Coverage rate": st.FMT_PCT,
            "Avg driver pay net tolls": st.FMT_USD,
            "Avg floor": st.FMT_USD,
            "Floor on typical trip": st.FMT_USD,
        },
        widths={
            "Schedule": 44,
            "Per minute": 12,
            "Per mile": 12,
            "Trips tested": 15,
            "Coverage rate": 13,
            "Avg driver pay net tolls": 19,
            "Avg floor": 14,
            "Floor on typical trip": 17,
        },
        autofilter=False,
        freeze=False,
        banded=True,
    )
    row = schedule_bounds.last_row + 1
    row = st.write_note(
        ws,
        row,
        "Coverage rate is the share of HVFHV trips whose driver pay net of tolls "
        "meets that schedule's floor. It is a coverage indicator, not a legal "
        "compliance finding.",
        end_col=8,
    )
    row += 1
    row = st.section_header(ws, row, "HYPOTHETICAL RATE CALCULATOR", end_col=8)

    per_minute_row = row
    per_mile_row = row + 1
    input_note = (
        "Input cells: type a hypothetical rate. The calculator updates the implied "
        "floor and headroom below; source data is never overwritten."
    )
    for excel_row, label, value, number_format in (
        (
            per_minute_row,
            "Hypothetical per-minute rate (USD)",
            float(kpi["tlc_min_pay_rate_per_minute"]),
            st.FMT_USD,
        ),
        (
            per_mile_row,
            "Hypothetical per-mile rate (USD)",
            float(kpi["tlc_min_pay_rate_per_mile"]),
            st.FMT_USD_4,
        ),
    ):
        label_cell = ws.cell(row=excel_row, column=1, value=label)
        label_cell.font = st.body_font(9, bold=True, color=st.NAVY)
        input_cell = ws.cell(row=excel_row, column=2, value=value)
        st.style_input_cell(input_cell)
        input_cell.number_format = number_format
        st.merge_write(
            ws,
            excel_row,
            3,
            excel_row,
            8,
            input_note if excel_row == per_minute_row else "",
            font=st.body_font(8, color=st.MUTED, italic=True),
            alignment=Alignment(vertical="center", wrap_text=True, indent=1),
        )
        ws.row_dimensions[excel_row].height = 22

    row = per_mile_row + 2
    row = st.write_note(
        ws,
        row,
        "Typical trip uses the citywide average duration and distance from "
        "kpi_snapshot.json, not a zone-specific trip.",
        end_col=8,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "TYPICAL TRIP (CITYWIDE AVERAGE)", end_col=8)

    duration_row = row
    distance_row = row + 1
    floor_row = row + 2
    pay_row = row + 3
    headroom_row = row + 4
    hourly_row = row + 5
    published_row = row + 6
    difference_row = row + 7

    typical_rows: tuple[tuple[int, str, Any, str, str], ...] = (
        (
            duration_row,
            "Typical trip duration (min)",
            float(kpi["avg_duration_mins"]),
            st.FMT_DEC2,
            "kpi_snapshot.avg_duration_mins",
        ),
        (
            distance_row,
            "Typical trip distance (mi)",
            float(kpi["avg_distance_miles"]),
            st.FMT_DEC2,
            "kpi_snapshot.avg_distance_miles",
        ),
        (
            floor_row,
            "Implied floor at hypothetical rates",
            f"=B{per_minute_row}*B{duration_row}+B{per_mile_row}*B{distance_row}",
            st.FMT_USD,
            "Hypothetical per-minute x duration + per-mile x distance",
        ),
        (
            pay_row,
            "Average driver pay net of tolls",
            f"=F{schedule_bounds.first_row}",
            st.FMT_USD,
            "tlc_min_pay_sensitivity.csv, 2024 schedule",
        ),
        (
            headroom_row,
            "Headroom vs average pay",
            f"=B{pay_row}-B{floor_row}",
            st.FMT_USD,
            "Average pay minus hypothetical floor",
        ),
        (
            hourly_row,
            "Implied gross hourly rate",
            f"=B{floor_row}/(B{duration_row}/60)",
            st.FMT_USD,
            "Floor / trip duration in hours",
        ),
        (
            published_row,
            "Floor at published 2024 schedule",
            f"=B{schedule_bounds.first_row}*B{duration_row}"
            f"+C{schedule_bounds.first_row}*B{distance_row}",
            st.FMT_USD,
            "0.70/min and 1.13/mile applied to the typical trip",
        ),
        (
            difference_row,
            "Difference vs published schedule",
            f"=B{floor_row}-B{published_row}",
            st.FMT_USD,
            "Hypothetical floor minus published floor",
        ),
    )
    for excel_row, label, value, number_format, note in typical_rows:
        label_cell = ws.cell(row=excel_row, column=1, value=label)
        label_cell.font = st.body_font(9, color=st.INK)
        value_cell = ws.cell(row=excel_row, column=2, value=value)
        value_cell.number_format = number_format
        value_cell.font = st.body_font(10, bold=True, color=st.NAVY)
        value_cell.alignment = Alignment(horizontal="right", vertical="center")
        st.merge_write(
            ws,
            excel_row,
            3,
            excel_row,
            8,
            note,
            font=st.body_font(8, color=st.MUTED, italic=True),
            alignment=Alignment(vertical="center", indent=1),
        )
        st.box_border(ws, excel_row, 1, excel_row, 2)
        ws.row_dimensions[excel_row].height = 19

    ws.cell(row=headroom_row, column=2).font = st.body_font(
        10, bold=True, color=st.POSITIVE_GREEN
    )

    for excel_row in range(schedule_bounds.first_row, schedule_bounds.last_row + 1):
        cell = ws.cell(row=excel_row, column=8)
        cell.value = (
            f"=B{excel_row}*$B${duration_row}+C{excel_row}*$B${distance_row}"
        )
        cell.number_format = st.FMT_USD
        cell.font = st.body_font(9, color=st.INK)

    row = difference_row + 2
    st.write_note(
        ws,
        row,
        str(kpi["tlc_min_pay_note"]),
        end_col=8,
    )
    ws.row_dimensions[row].height = 54


def _build_zone_ranking(ws: Worksheet, zones: pd.DataFrame) -> None:
    """Top 40 eligible NYC zones with a composite-score data bar."""
    widths = {
        "A": 7,
        "B": 34,
        "C": 14,
        "D": 13,
        "E": 17,
        "F": 14,
        "G": 17,
        "H": 14,
    }
    for column, width in widths.items():
        ws.column_dimensions[column].width = width

    row = st.title_block(
        ws,
        "Zone Ranking",
        "The forty highest-scoring NYC pickup zones. Newark (EWR) is retained in "
        "the data but excluded from the five-borough ranking.",
        end_col=8,
    )
    eligible = zones[zones["eligible_for_ranking"].astype(bool)].copy()
    eligible = eligible.sort_values("rank_eligible").head(40)
    total_eligible = int(zones["eligible_for_ranking"].astype(bool).sum())
    row = st.write_note(
        ws,
        row,
        f"{len(eligible)} of {total_eligible} eligible zones shown. Eligibility: "
        f"at least 250 trips and a NYC borough.",
        end_col=8,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "TOP 40 NYC ZONES BY COMPOSITE SCORE", end_col=8)

    ranking = pd.DataFrame(
        {
            "Rank": eligible["rank_eligible"].astype(int),
            "Zone": eligible["zone"],
            "Borough": eligible["borough"],
            "Trips": eligible["total_trips"].astype(int),
            "Driver pay": eligible["driver_pay_total"].astype(float),
            "Deadhead (min)": eligible["expected_deadhead_mins"].astype(float),
            "Earnings / working hour": eligible["earnings_per_working_hour"].astype(
                float
            ),
            "Composite score": eligible["composite_score"].astype(float),
        }
    )
    bounds = st.write_data_sheet(
        ws,
        ranking,
        row,
        formats={
            "Rank": st.FMT_INT,
            "Trips": st.FMT_INT,
            "Driver pay": st.FMT_USD_LARGE,
            "Deadhead (min)": st.FMT_DEC2,
            "Earnings / working hour": st.FMT_USD,
            "Composite score": st.FMT_SCORE,
        },
        widths={
            "Rank": 7,
            "Zone": 34,
            "Borough": 14,
            "Trips": 13,
            "Driver pay": 17,
            "Deadhead (min)": 14,
            "Earnings / working hour": 17,
            "Composite score": 14,
        },
    )
    st.add_data_bar(
        ws,
        f"H{bounds.first_row}:H{bounds.last_row}",
        color=st.GOLD,
    )
    st.write_note(
        ws,
        bounds.last_row + 2,
        "Composite score = 55% normalised earnings rate + 20% normalised tip "
        "ratio + 25% normalised demand density. It ranks attractiveness, not "
        "absolute income.",
        end_col=8,
    )


def _build_data_quality(
    ws: Worksheet,
    audit: dict[str, Any],
    kpi: dict[str, Any],
) -> None:
    """Retention, rows in/out and the rejection waterfall."""
    for column in range(1, 13):
        ws.column_dimensions[st.column_letter(column)].width = 12.0
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 16
    ws.column_dimensions["C"].width = 14
    ws.column_dimensions["D"].width = 18

    row = st.title_block(
        ws,
        "Data Quality",
        "What entered the pipeline, what survived the cleaning contract and why "
        "records were rejected.",
        end_col=12,
    )
    cleaning = audit["cleaning"]
    rows_in = int(cleaning["rows_in"])
    rows_out = int(cleaning["rows_out"])
    retention = float(cleaning["retention_rate"])
    unknown_zone = int(cleaning.get("unknown_zone_trips", 0))

    row = st.section_header(ws, row, "RETENTION SUMMARY", end_col=12)
    row = st.kpi_tile_grid(
        ws,
        (
            st.KpiTile("Rows in", rows_in, st.FMT_INT, "Ingested records"),
            st.KpiTile("Rows retained", rows_out, st.FMT_INT, "Passed every rule"),
            st.KpiTile("Retention rate", retention, st.FMT_PCT, "Rows out / rows in"),
            st.KpiTile(
                "Unknown-zone trips",
                unknown_zone,
                st.FMT_INT,
                "Retained with an unmapped zone id",
            ),
        ),
        row,
        columns=4,
        tile_width=3,
    )
    row += 1
    row = st.section_header(ws, row, "CLEANING REJECTION WATERFALL", end_col=12)

    waterfall = pd.DataFrame(cleaning["waterfall"])[
        ["reason", "rows", "share", "description"]
    ].rename(
        columns={
            "reason": "Reason",
            "rows": "Rows",
            "share": "Share of input",
            "description": "Description",
        }
    )
    bounds = st.write_data_sheet(
        ws,
        waterfall,
        row,
        formats={
            "Rows": st.FMT_INT,
            "Share of input": st.FMT_PCT_2,
        },
        widths={
            "Reason": 34,
            "Rows": 16,
            "Share of input": 14,
            "Description": 64,
        },
        wrap_columns=("Description",),
        row_height=30,
        max_width=70,
    )
    for excel_row in range(bounds.first_row, bounds.last_row + 1):
        if ws.cell(row=excel_row, column=1).value == "RETAINED":
            for column in range(bounds.first_col, bounds.last_col + 1):
                cell = ws.cell(row=excel_row, column=column)
                cell.fill = st.solid(st.PALE_GREEN)
                cell.font = st.body_font(9, bold=True, color=st.POSITIVE_GREEN)

    st.write_note(
        ws,
        bounds.last_row + 2,
        f"Source: data_quality_audit.json, pipeline {kpi['pipeline_version']} "
        f"(run {audit.get('run_id', 'n/a')}). Rules are applied sequentially; "
        "shares are measured against rows in.",
        end_col=12,
    )


def _assumption_rows(
    kpi: dict[str, Any],
    unit_frame: pd.DataFrame,
    tlc: pd.DataFrame,
) -> pd.DataFrame:
    """Assemble every modelling assumption with its evidence class."""
    base = _schedule_row(tlc, "2024 schedule")
    cpi = _schedule_row(tlc, "CPI")
    amendment = _schedule_row(tlc, "amendment")
    ice_variable = float(
        unit_frame[
            (unit_frame["vehicle_code"] == "ICE")
            & (unit_frame["weekly_hours"] == 40)
        ].iloc[0]["variable_cost_per_mile_usd"]
    )
    ev_variable = float(
        unit_frame[
            (unit_frame["vehicle_code"] == "EV")
            & (unit_frame["weekly_hours"] == 40)
        ].iloc[0]["variable_cost_per_mile_usd"]
    )
    lease_variable = float(
        unit_frame[
            (unit_frame["vehicle_code"] == "LEASE")
            & (unit_frame["weekly_hours"] == 40)
        ].iloc[0]["variable_cost_per_mile_usd"]
    )

    rows: list[tuple[str, str, float, str, str, str, str]] = [
        (
            "Revenue",
            "Gross driver earnings per working hour",
            float(kpi["earnings_per_working_hour_usd"]),
            "USD/h",
            "Measured",
            "Driver pay divided by trip time plus expected wait for the next hail.",
            "kpi_snapshot.earnings_per_working_hour_usd",
        ),
        (
            "Revenue",
            "Gross bookable revenue per productive hour",
            float(kpi["earnings_per_productive_hour_usd"]),
            "USD/h",
            "Measured",
            "Revenue per on-trip hour; the base of the take-rate surface.",
            "kpi_snapshot.earnings_per_productive_hour_usd",
        ),
        (
            "Revenue",
            "Average passenger fare",
            float(kpi["avg_fare_usd"]),
            "USD",
            "Measured",
            "Base passenger fare, before tips and tolls.",
            "kpi_snapshot.avg_fare_usd",
        ),
        (
            "Revenue",
            "Average tip per trip",
            float(kpi["avg_tip_usd"]),
            "USD",
            "Measured",
            "Citywide average tip; yellow medallion tips dominate the total.",
            "kpi_snapshot.avg_tip_usd",
        ),
        (
            "Revenue",
            "Average trip duration",
            float(kpi["avg_duration_mins"]),
            "minutes",
            "Measured",
            "Passenger-on-board time, used for the typical TLC floor trip.",
            "kpi_snapshot.avg_duration_mins",
        ),
        (
            "Revenue",
            "Average trip distance",
            float(kpi["avg_distance_miles"]),
            "miles",
            "Measured",
            "Straight trip distance from the TLC records.",
            "kpi_snapshot.avg_distance_miles",
        ),
        (
            "Revenue",
            "Average trip speed",
            float(kpi["avg_speed_mph"]),
            "mph",
            "Measured",
            "Distance divided by duration across the cleaned sample.",
            "kpi_snapshot.avg_speed_mph",
        ),
        (
            "Revenue",
            "Miles driven per working hour",
            float(kpi["miles_per_hour"]),
            "mph",
            "Measured",
            "Miles per working hour, used to convert per-mile costs to hourly costs.",
            "kpi_snapshot.miles_per_hour",
        ),
        (
            "Revenue",
            "Observed HVFHV take rate",
            float(kpi["hvfhv_take_rate"]),
            "ratio",
            "Measured",
            "Platform gross minus driver pay, divided by platform gross.",
            "kpi_snapshot.hvfhv_take_rate",
        ),
        (
            "Revenue",
            "Measured approach-time share (deadhead lower bound)",
            float(kpi["deadhead_share_of_working_time"]),
            "ratio",
            "Measured",
            "Request-to-pickup approach time as a share of working time. It excludes "
            "post-dropoff cruising, so it is a lower bound on total deadhead and is "
            "not one minus the utilisation assumption.",
            "kpi_snapshot.deadhead_share_of_working_time / deadhead_measure_note",
        ),
        (
            "Demand",
            "Reference weekly-hours level",
            40,
            "hours/week",
            "Modelling convention",
            "Reference block; the workbook also tests 20, 30, 50 and 60 hours.",
            "Unit Economics sheet",
        ),
        (
            "Demand",
            "Working weeks per year",
            50,
            "weeks/year",
            "Modelling convention",
            "Two weeks of holiday and downtime are excluded from annual income.",
            "Model convention; annual formula uses 50",
        ),
        (
            "Cost - ICE",
            "Gasoline price",
            4.15,
            "USD/gal",
            "Market estimate",
            "New York metro retail gasoline, 2025 average, used as a model input.",
            "EIA New York regular retail price; src/config.py VEHICLE_ICE",
        ),
        (
            "Cost - ICE",
            "Fuel economy",
            24.0,
            "mpg",
            "Market estimate",
            "Toyota Camry-class sedan in mixed city driving.",
            "src/config.py VEHICLE_ICE",
        ),
        (
            "Cost - ICE",
            "Fuel cost per mile",
            round(4.15 / 24.0, 4),
            "USD/mile",
            "Derived",
            "Gasoline price divided by fuel economy.",
            "4.15 USD/gal / 24 mpg",
        ),
        (
            "Cost - ICE",
            "Maintenance per mile",
            0.085,
            "USD/mile",
            "Market estimate",
            "Tyres, brakes, oil and scheduled service for a high-mileage sedan.",
            "src/config.py VEHICLE_ICE",
        ),
        (
            "Cost - ICE",
            "Commercial insurance per mile",
            0.115,
            "USD/mile",
            "Market estimate",
            "TLC-required commercial coverage, spread over annual miles.",
            "src/config.py VEHICLE_ICE",
        ),
        (
            "Cost - ICE",
            "Depreciation per mile",
            0.140,
            "USD/mile",
            "Market estimate",
            "Vehicle value loss per mile for an owner-operator.",
            "src/config.py VEHICLE_ICE",
        ),
        (
            "Cost - ICE",
            "Total variable cost per mile",
            ice_variable,
            "USD/mile",
            "Model output",
            "Sum of fuel, maintenance, insurance and depreciation.",
            "unit_economics.csv, ICE 40h",
        ),
        (
            "Cost - ICE",
            "Fixed weekly cost",
            float(_fixed_weekly(unit_frame, "ICE")),
            "USD/week",
            "Market estimate",
            "Financing, licensing, phone and parking for an owner-operator.",
            "src/config.py VEHICLE_ICE fixed_weekly",
        ),
        (
            "Cost - EV",
            "Electricity price",
            0.34,
            "USD/kWh",
            "Market estimate",
            "DC fast-charging average in New York City.",
            "src/config.py VEHICLE_EV",
        ),
        (
            "Cost - EV",
            "Energy use",
            0.30,
            "kWh/mile",
            "Market estimate",
            "Tesla Model 3 / Kia Niro class consumption.",
            "src/config.py VEHICLE_EV",
        ),
        (
            "Cost - EV",
            "Energy cost per mile",
            round(0.30 * 0.34, 4),
            "USD/mile",
            "Derived",
            "Electricity price multiplied by energy use.",
            "0.34 USD/kWh x 0.30 kWh/mi",
        ),
        (
            "Cost - EV",
            "Maintenance per mile",
            0.041,
            "USD/mile",
            "Market estimate",
            "Lower service burden than an ICE sedan.",
            "src/config.py VEHICLE_EV",
        ),
        (
            "Cost - EV",
            "Commercial insurance per mile",
            0.132,
            "USD/mile",
            "Market estimate",
            "Higher replacement cost than a comparable ICE vehicle.",
            "src/config.py VEHICLE_EV",
        ),
        (
            "Cost - EV",
            "Depreciation per mile",
            0.178,
            "USD/mile",
            "Market estimate",
            "Battery-electric value loss per mile.",
            "src/config.py VEHICLE_EV",
        ),
        (
            "Cost - EV",
            "Total variable cost per mile",
            ev_variable,
            "USD/mile",
            "Model output",
            "Sum of energy, maintenance, insurance and depreciation.",
            "unit_economics.csv, EV 40h",
        ),
        (
            "Cost - EV",
            "Fixed weekly cost",
            float(_fixed_weekly(unit_frame, "EV")),
            "USD/week",
            "Market estimate",
            "Financing, home charger, licensing and phone.",
            "src/config.py VEHICLE_EV fixed_weekly",
        ),
        (
            "Cost - Lease",
            "Fuel cost per mile",
            round(4.15 / 24.0, 4),
            "USD/mile",
            "Market estimate",
            "The driver pays fuel; the lease covers the vehicle.",
            "src/config.py VEHICLE_LEASE",
        ),
        (
            "Cost - Lease",
            "Maintenance, insurance and depreciation",
            0.0,
            "USD/mile",
            "Market estimate",
            "All three are bundled into the weekly TLC-plated lease.",
            "src/config.py VEHICLE_LEASE",
        ),
        (
            "Cost - Lease",
            "Total variable cost per mile",
            lease_variable,
            "USD/mile",
            "Model output",
            "Fuel remains the only per-mile variable cost.",
            "unit_economics.csv, LEASE 40h",
        ),
        (
            "Cost - Lease",
            "Fixed weekly lease",
            float(_fixed_weekly(unit_frame, "LEASE")),
            "USD/week",
            "Market estimate",
            "Typical TLC-plated vehicle rental, including maintenance and cover.",
            "src/config.py VEHICLE_LEASE fixed_weekly",
        ),
        (
            "Regulation",
            "TLC per-minute rate (2024 schedule)",
            float(base["per_minute"]),
            "USD/min",
            "Regulatory",
            "Published minimum-pay rate for HVFHV driver time.",
            "tlc_min_pay_sensitivity.csv; TLC minimum driver pay rule",
        ),
        (
            "Regulation",
            "TLC per-mile rate (2024 schedule)",
            float(base["per_mile"]),
            "USD/mile",
            "Regulatory",
            "Published minimum-pay rate for HVFHV distance.",
            "tlc_min_pay_sensitivity.csv; TLC minimum driver pay rule",
        ),
        (
            "Regulation",
            "Utilisation assumption used in the financial model",
            float(kpi["utilisation_assumption_for_modelling"]),
            "ratio",
            "Regulatory assumption",
            "Productive share of a working hour used to gross up the per-trip floor. "
            "It is a model assumption, not one minus the measured approach-time share.",
            "kpi_snapshot.utilisation_assumption_for_modelling",
        ),
        (
            "Regulation",
            "2025 CPI +5% per-minute rate",
            float(cpi["per_minute"]),
            "USD/min",
            "Regulatory",
            "Annual escalation applied from 2025-08-01.",
            "tlc_min_pay_sensitivity.csv, CPI schedule",
        ),
        (
            "Regulation",
            "2025 CPI +5% per-mile rate",
            float(cpi["per_mile"]),
            "USD/mile",
            "Regulatory",
            "Annual escalation applied from 2025-08-01.",
            "tlc_min_pay_sensitivity.csv, CPI schedule",
        ),
        (
            "Regulation",
            "2025 adopted amendment per-minute rate",
            float(amendment["per_minute"]),
            "USD/min",
            "Regulatory",
            "Rate adopted by the TLC vote on 2025-09-09.",
            "tlc_min_pay_sensitivity.csv, adopted amendment",
        ),
        (
            "Regulation",
            "2025 adopted amendment per-mile rate",
            float(amendment["per_mile"]),
            "USD/mile",
            "Regulatory",
            "Rate adopted by the TLC vote on 2025-09-09.",
            "tlc_min_pay_sensitivity.csv, adopted amendment",
        ),
        (
            "Model",
            "Composite score weight: earnings rate",
            0.55,
            "ratio",
            "Modelling convention",
            "Earnings carry the majority of the zone attractiveness score.",
            "src/config.py COMPOSITE_SCORE_WEIGHTS",
        ),
        (
            "Model",
            "Composite score weight: tip ratio",
            0.20,
            "ratio",
            "Modelling convention",
            "Tip propensity differentiates zones with similar earnings.",
            "src/config.py COMPOSITE_SCORE_WEIGHTS",
        ),
        (
            "Model",
            "Composite score weight: demand density",
            0.25,
            "ratio",
            "Modelling convention",
            "Trip volume proxies for the chance of a fast next hail.",
            "src/config.py COMPOSITE_SCORE_WEIGHTS",
        ),
        (
            "Model",
            "Take-rate shock size",
            0.05,
            "percentage points",
            "Modelling convention",
            "A 5 pp move is the smallest change that materially shifts driver pay.",
            "Take-Rate Matrix shock block",
        ),
    ]
    return pd.DataFrame(
        rows,
        columns=(
            "Category",
            "Assumption",
            "Value",
            "Unit",
            "Evidence",
            "Rationale",
            "Source",
        ),
    )


def _format_for_unit(unit: str) -> str:
    """Pick the number format implied by an assumption's unit."""
    if unit in {"USD", "USD/h", "USD/week", "USD/min", "USD/gal"}:
        return st.FMT_USD
    if unit in {"USD/mile", "USD/kWh"}:
        return st.FMT_USD_4
    if unit in {"ratio", "percentage points"}:
        return st.FMT_PCT
    if unit in {"minutes", "miles", "mph"}:
        return st.FMT_DEC2
    if unit in {"hours/week", "weeks/year"}:
        return st.FMT_INT
    if unit == "mpg":
        return st.FMT_DEC1
    if unit == "count":
        return st.FMT_INT
    return st.FMT_DEC2


def _build_assumptions(
    ws: Worksheet,
    kpi: dict[str, Any],
    unit_frame: pd.DataFrame,
    tlc: pd.DataFrame,
) -> None:
    """Every assumption with value, unit, evidence class and source."""
    widths = {
        "A": 15,
        "B": 38,
        "C": 12,
        "D": 14,
        "E": 18,
        "F": 56,
        "G": 38,
    }
    for column, width in widths.items():
        ws.column_dimensions[column].width = width

    row = st.title_block(
        ws,
        "Assumptions & Sources",
        "Market estimates are labelled as such. Measured values come from the "
        "trip marts; regulatory values come from the published TLC schedules.",
        end_col=7,
    )
    row = st.write_note(
        ws,
        row,
        "Evidence classes: Measured = computed from the trip data. Regulatory = "
        "published TLC rule. Market estimate = documented NYC market input, not "
        "observed in the trip records. Derived = arithmetic on the rows above. "
        "Modelling convention = structural choice of this model.",
        end_col=7,
        color=st.SLATE,
    )
    row = st.section_header(ws, row, "ASSUMPTION REGISTER", end_col=7)

    assumptions = _assumption_rows(kpi, unit_frame, tlc)
    bounds = st.write_data_sheet(
        ws,
        assumptions,
        row,
        formats={
            "Value": st.FMT_DEC2,
        },
        widths=widths,
        wrap_columns=("Assumption", "Rationale", "Source"),
        row_height=34,
        max_width=60,
    )

    for excel_row in range(bounds.first_row, bounds.last_row + 1):
        unit = str(ws.cell(row=excel_row, column=4).value)
        value_cell = ws.cell(row=excel_row, column=3)
        value_cell.number_format = _format_for_unit(unit)
        evidence = str(ws.cell(row=excel_row, column=5).value)
        evidence_cell = ws.cell(row=excel_row, column=5)
        evidence_cell.font = st.body_font(9, bold=True, color=st.NAVY)
        if evidence == "Measured":
            evidence_cell.font = st.body_font(9, bold=True, color=st.POSITIVE_GREEN)
        elif evidence == "Market estimate":
            evidence_cell.font = st.body_font(9, bold=True, color=st.GOLD)
        elif evidence == "Regulatory" or evidence == "Regulatory assumption":
            evidence_cell.font = st.body_font(9, bold=True, color=st.SLATE)

    st.write_note(
        ws,
        bounds.last_row + 2,
        "The model deliberately does not claim precision on market cost inputs. "
        "It separates them from measured revenue so a reader can replace a cost "
        "assumption without touching the data-derived KPIs.",
        end_col=7,
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def build_workbook(
    kpi: dict[str, Any],
    marts: dict[str, pd.DataFrame],
    audit: dict[str, Any],
    generated_at: datetime,
) -> Workbook:
    """Build the workbook in memory in the required sheet order."""
    generated_label = generated_at.strftime("%Y-%m-%d %H:%M UTC")
    run_date = generated_at.strftime("%Y-%m-%d")
    pipeline_version = str(kpi["pipeline_version"])

    workbook = Workbook()
    workbook.remove(workbook.active)

    cover = workbook.create_sheet("Cover")
    st.configure_sheet(cover, tab_color=st.GOLD, zoom=100)
    cover.page_setup.fitToHeight = 1
    _build_cover(cover, kpi, audit, generated_label)
    st.apply_footer(cover, pipeline_version, run_date)

    dashboard = workbook.create_sheet("Executive Dashboard")
    st.configure_sheet(dashboard)
    _build_dashboard(dashboard, kpi, marts["platform_economics"], marts["unit_economics"])
    st.apply_footer(dashboard, pipeline_version, run_date)

    unit_sheet = workbook.create_sheet("Unit Economics")
    st.configure_sheet(unit_sheet)
    _build_unit_economics(unit_sheet, marts["unit_economics"])
    # Keep the 50h and 60h blocks together on the second printed page.
    unit_sheet.row_breaks.append(Break(id=27))
    st.apply_footer(unit_sheet, pipeline_version, run_date)

    matrix = workbook.create_sheet("Take-Rate Matrix")
    st.configure_sheet(matrix)
    matrix.page_setup.fitToHeight = 1
    _build_take_rate_matrix(
        matrix,
        marts["take_rate_sensitivity"],
        kpi,
        marts["unit_economics"],
    )
    st.apply_footer(matrix, pipeline_version, run_date)

    tlc_sheet = workbook.create_sheet("TLC Min Pay")
    st.configure_sheet(tlc_sheet)
    tlc_sheet.page_setup.fitToHeight = 1
    _build_tlc_min_pay(tlc_sheet, marts["tlc_min_pay_sensitivity"], kpi)
    st.apply_footer(tlc_sheet, pipeline_version, run_date)

    zone_sheet = workbook.create_sheet("Zone Ranking")
    st.configure_sheet(zone_sheet)
    zone_sheet.page_setup.fitToHeight = 1
    _build_zone_ranking(zone_sheet, marts["zone_scores"])
    st.apply_footer(zone_sheet, pipeline_version, run_date)

    quality = workbook.create_sheet("Data Quality")
    st.configure_sheet(quality)
    _build_data_quality(quality, audit, kpi)
    st.apply_footer(quality, pipeline_version, run_date)

    assumptions = workbook.create_sheet("Assumptions & Sources")
    st.configure_sheet(assumptions)
    _build_assumptions(
        assumptions,
        kpi,
        marts["unit_economics"],
        marts["tlc_min_pay_sensitivity"],
    )
    st.apply_footer(assumptions, pipeline_version, run_date)

    st.document_properties(
        workbook,
        title="NYC TLC Driver Economics Model",
        subject="Driver unit economics, take-rate sensitivity and TLC minimum pay",
        description=(
            "Live-formula Excel model built from the NYC TLC analytics marts. "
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
    """Entry point used by ``python -m excel_models.build_excel_model``."""
    try:
        wait_for_fresh_marts(base_dir=PROJECT_ROOT)
        kpi = _load_kpi()
        marts = {
            "zone_scores": _read_mart(
                "zone_scores.csv",
                (
                    "zone",
                    "borough",
                    "total_trips",
                    "driver_pay_total",
                    "expected_deadhead_mins",
                    "earnings_per_working_hour",
                    "composite_score",
                    "rank_eligible",
                    "eligible_for_ranking",
                    "is_nyc_zone",
                ),
            ),
            "platform_economics": _read_mart(
                "platform_economics.csv",
                ("platform", "service_type", "trips", "driver_pay", "take_rate"),
            ),
            "unit_economics": _read_mart(
                "unit_economics.csv",
                (
                    "vehicle_code",
                    "vehicle_en",
                    "weekly_hours",
                    "gross_hourly_usd",
                    "variable_cost_per_hour_usd",
                    "fixed_cost_per_hour_usd",
                    "net_hourly_usd",
                    "variable_cost_per_mile_usd",
                    "miles_per_hour",
                ),
            ),
            "take_rate_sensitivity": _read_mart(
                "take_rate_sensitivity.csv",
                ("take_rate", "utilisation", "net_hourly_usd"),
            ),
            "tlc_min_pay_sensitivity": _read_mart(
                "tlc_min_pay_sensitivity.csv",
                (
                    "schedule",
                    "per_minute",
                    "per_mile",
                    "trips",
                    "coverage_rate",
                    "avg_driver_pay_net_tolls",
                    "avg_floor_usd",
                ),
            ),
        }
        audit = _load_audit()
        if (
            kpi.get("run_id")
            and audit.get("run_id")
            and kpi["run_id"] != audit["run_id"]
        ):
            raise DataContractError(
                "kpi_snapshot.json and data_quality_audit.json come from different "
                f"pipeline runs ({kpi['run_id']} vs {audit['run_id']})"
            )
    except (MartsNotReadyError, DataContractError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    generated_at = datetime.now(timezone.utc)
    workbook = build_workbook(kpi, marts, audit, generated_at)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(OUTPUT_PATH)
    _print_summary(workbook, OUTPUT_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
