"""Corporate styling and layout primitives for the NYC TLC Excel workbooks.

Why: two separately generated workbooks must read as one product. Centralising
the palette, typography and number formats prevents the "analyst art project"
look that appears when each sheet invents its own colours, and it keeps the
builders focused on data and formulas rather than on style plumbing.

Design rules:
    * Deep navy and slate carry structure; gold is a sparse accent, never a fill.
    * Georgia is reserved for titles. Calibri carries every table and label.
    * Values are right-aligned; labels are left-aligned; headers are centred.
    * Gridlines are removed and replaced with restrained rules and banding.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

import pandas as pd
from openpyxl.chart import BarChart, LineChart, PieChart, Reference, ScatterChart, Series
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.marker import Marker
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.drawing.line import LineProperties
from openpyxl.formatting.rule import ColorScaleRule, DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.properties import PageSetupProperties
from openpyxl.worksheet.worksheet import Worksheet

# ---------------------------------------------------------------------------
# Palette and typography
# ---------------------------------------------------------------------------

NAVY: str = "14213D"
SLATE: str = "2B3A55"
GOLD: str = "C9A227"
LIGHT_GREY: str = "F2F3F5"
POSITIVE_GREEN: str = "1B7F5A"
NEGATIVE_RED: str = "A4303F"

WHITE: str = "FFFFFF"
INK: str = "1F2937"
MUTED: str = "5F6B7A"
BORDER_GREY: str = "D5DAE1"
ZEBRA: str = "F8F9FB"
INPUT_BLUE: str = "DCE9F7"
PALE_GREEN: str = "E7F3ED"
PALE_RED: str = "F8E9EC"
PALE_GOLD: str = "F6EFDA"

BODY_FONT: str = "Calibri"
TITLE_FONT: str = "Georgia"
MONO_FONT: str = "Consolas"

# ---------------------------------------------------------------------------
# Number formats
# ---------------------------------------------------------------------------

FMT_USD: str = '"$"#,##0.00'
FMT_USD_LARGE: str = '"$"#,##0'
FMT_USD_4: str = '"$"#,##0.0000'
FMT_PCT: str = "0.0%"
FMT_PCT_2: str = "0.00%"
FMT_INT: str = "#,##0"
FMT_DEC1: str = "#,##0.0"
FMT_DEC2: str = "#,##0.00"
FMT_DEC3: str = "#,##0.000"
FMT_SCORE: str = "0.000"

ChartKind = Literal["bar", "column", "line", "pie"]


# ---------------------------------------------------------------------------
# Low-level style factories
# ---------------------------------------------------------------------------


def solid(color: str) -> PatternFill:
    """Return a solid fill for the given RGB hex string."""
    return PatternFill(fill_type="solid", start_color=color, end_color=color)


def body_font(
    size: float = 10,
    *,
    bold: bool = False,
    color: str = INK,
    italic: bool = False,
    underline: str | None = None,
    name: str = BODY_FONT,
) -> Font:
    """Return a Calibri-family font with the house defaults."""
    return Font(
        name=name,
        size=size,
        bold=bold,
        color=color,
        italic=italic,
        underline=underline,
    )


def thin_side(color: str = BORDER_GREY, style: str = "thin") -> Side:
    """Return a single restrained border side."""
    return Side(style=style, color=color)


# ---------------------------------------------------------------------------
# Cell and range helpers
# ---------------------------------------------------------------------------


def excel_value(value: Any) -> Any:
    """Convert a pandas/numpy scalar into something openpyxl can store.

    ``NaN``/``NaT`` become ``None`` so Excel never displays a literal "nan".
    """
    if value is None:
        return None

    if isinstance(value, str):
        token = value.strip()
        if token.lower() in {"nan", "nat", "<na>", "none"}:
            return None
        return value

    if isinstance(value, (datetime, date)):
        return value

    if isinstance(value, bool):
        return value

    if hasattr(value, "to_pydatetime"):
        return value.to_pydatetime()

    if hasattr(value, "item") and not isinstance(value, (int, float, str, bytes)):
        try:
            value = value.item()
        except (AttributeError, TypeError, ValueError):
            pass

    if isinstance(value, float) and not math.isfinite(value):
        return None

    return value


def merge_write(
    ws: Worksheet,
    first_row: int,
    first_col: int,
    last_row: int,
    last_col: int,
    value: Any,
    *,
    font: Font | None = None,
    fill: PatternFill | None = None,
    alignment: Alignment | None = None,
    number_format: str | None = None,
) -> Any:
    """Merge a rectangular range and write one styled value into its anchor."""
    if last_row > first_row or last_col > first_col:
        ws.merge_cells(
            start_row=first_row,
            start_column=first_col,
            end_row=last_row,
            end_column=last_col,
        )
    cell = ws.cell(row=first_row, column=first_col, value=excel_value(value))
    if font is not None:
        cell.font = font
    if fill is not None:
        for row in range(first_row, last_row + 1):
            for col in range(first_col, last_col + 1):
                ws.cell(row=row, column=col).fill = fill
    if alignment is not None:
        cell.alignment = alignment
    if number_format is not None:
        cell.number_format = number_format
    return cell


def box_border(
    ws: Worksheet,
    first_row: int,
    first_col: int,
    last_row: int,
    last_col: int,
    *,
    color: str = BORDER_GREY,
    style: str = "thin",
) -> None:
    """Draw a single outline around a range without inner rules."""
    for row in range(first_row, last_row + 1):
        for col in range(first_col, last_col + 1):
            cell = ws.cell(row=row, column=col)
            cell.border = Border(
                left=thin_side(color, style) if col == first_col else None,
                right=thin_side(color, style) if col == last_col else None,
                top=thin_side(color, style) if row == first_row else None,
                bottom=thin_side(color, style) if row == last_row else None,
            )


def style_input_cell(cell: Any) -> None:
    """Mark a cell as a user-editable input: light blue fill and navy border."""
    cell.fill = solid(INPUT_BLUE)
    cell.font = body_font(11, bold=True, color=NAVY)
    cell.border = Border(
        left=thin_side(NAVY, "medium"),
        right=thin_side(NAVY, "medium"),
        top=thin_side(NAVY, "medium"),
        bottom=thin_side(NAVY, "medium"),
    )
    cell.alignment = Alignment(horizontal="right", vertical="center")


def write_note(
    ws: Worksheet,
    row: int,
    text: str,
    *,
    end_col: int = 8,
    start_col: int = 1,
    color: str = MUTED,
    italic: bool = True,
) -> int:
    """Write a muted full-width note and return the next free row."""
    merge_write(
        ws,
        row,
        start_col,
        row,
        end_col,
        text,
        font=body_font(9, color=color, italic=italic),
        alignment=Alignment(horizontal="left", vertical="center", wrap_text=True),
    )
    merged_width = sum(
        (ws.column_dimensions[get_column_letter(col)].width or 8.43)
        for col in range(start_col, end_col + 1)
    )
    characters = max(20.0, merged_width * 1.05)
    lines = max(1, math.ceil(len(str(text)) / characters))
    ws.row_dimensions[row].height = max(24.0, 13.0 * lines)
    return row + 1


# ---------------------------------------------------------------------------
# Block-level layout
# ---------------------------------------------------------------------------


def title_block(
    ws: Worksheet,
    title: str,
    subtitle: str = "",
    *,
    start_row: int = 1,
    start_col: int = 1,
    end_col: int = 8,
    eyebrow: str = "NYC TLC ANALYTICS PLATFORM",
) -> int:
    """Write the standard title block and return the next free row."""
    row = start_row
    if eyebrow:
        merge_write(
            ws,
            row,
            start_col,
            row,
            end_col,
            eyebrow.upper(),
            font=body_font(9, bold=True, color=GOLD),
            alignment=Alignment(horizontal="left", vertical="center"),
        )
        ws.row_dimensions[row].height = 16
        row += 1

    merge_write(
        ws,
        row,
        start_col,
        row,
        end_col,
        title,
        font=Font(name=TITLE_FONT, size=24, bold=True, color=NAVY),
        alignment=Alignment(horizontal="left", vertical="center"),
    )
    ws.row_dimensions[row].height = 36
    row += 1

    if subtitle:
        merge_write(
            ws,
            row,
            start_col,
            row,
            end_col,
            subtitle,
            font=body_font(10, color=SLATE, italic=True),
            alignment=Alignment(horizontal="left", vertical="center", wrap_text=True),
        )
        ws.row_dimensions[row].height = 20
        row += 1

    for col in range(start_col, end_col + 1):
        ws.cell(row=row, column=col).fill = solid(GOLD)
    ws.row_dimensions[row].height = 3
    return row + 2


def section_header(
    ws: Worksheet,
    row: int,
    text: str,
    *,
    end_col: int = 8,
    start_col: int = 1,
    fill_color: str = SLATE,
) -> int:
    """Write a full-width section band and return the next free row."""
    merge_write(
        ws,
        row,
        start_col,
        row,
        end_col,
        text,
        font=body_font(10, bold=True, color=WHITE),
        fill=solid(fill_color),
        alignment=Alignment(horizontal="left", vertical="center", indent=1),
    )
    ws.row_dimensions[row].height = 21
    return row + 1


@dataclass(frozen=True)
class KpiTile:
    """One KPI tile: a label, a value and an optional provenance line."""

    label: str
    value: Any
    value_format: str = FMT_USD
    detail: str = ""


def kpi_tile_grid(
    ws: Worksheet,
    tiles: Sequence[KpiTile],
    start_row: int,
    *,
    columns: int = 5,
    start_col: int = 1,
    tile_width: int = 3,
) -> int:
    """Write a grid of KPI tiles and return the next free row.

    Each tile occupies three rows: navy label band, large value, muted detail.
    """
    if columns < 1 or tile_width < 1:
        raise ValueError("columns and tile_width must be positive")

    row_count = math.ceil(len(tiles) / columns)
    for index, tile in enumerate(tiles):
        block_row = start_row + (index // columns) * 3
        block_col = start_col + (index % columns) * tile_width
        label_row = block_row
        value_row = block_row + 1
        detail_row = block_row + 2
        last_col = block_col + tile_width - 1

        merge_write(
            ws,
            label_row,
            block_col,
            label_row,
            last_col,
            tile.label.upper(),
            font=body_font(8, bold=True, color=WHITE),
            fill=solid(NAVY),
            alignment=Alignment(horizontal="left", vertical="center", indent=1),
        )
        merge_write(
            ws,
            value_row,
            block_col,
            value_row,
            last_col,
            tile.value,
            font=Font(name=TITLE_FONT, size=18, bold=True, color=NAVY),
            fill=solid(WHITE),
            alignment=Alignment(horizontal="left", vertical="center", indent=1),
            number_format=tile.value_format,
        )
        merge_write(
            ws,
            detail_row,
            block_col,
            detail_row,
            last_col,
            tile.detail,
            font=body_font(8, color=MUTED, italic=True),
            fill=solid(LIGHT_GREY),
            alignment=Alignment(
                horizontal="left",
                vertical="center",
                indent=1,
                wrap_text=True,
            ),
        )

        box_border(ws, label_row, block_col, detail_row, last_col)
        ws.row_dimensions[label_row].height = 20
        ws.row_dimensions[value_row].height = 33
        ws.row_dimensions[detail_row].height = 24

    return start_row + row_count * 3 + 1


# ---------------------------------------------------------------------------
# Data tables
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TableBounds:
    """Where a written table lives, for charts and follow-up formatting."""

    header_row: int
    first_row: int
    last_row: int
    first_col: int
    last_col: int
    columns: tuple[str, ...]

    def column_index(self, name: str) -> int:
        """Return the absolute column index of a named column."""
        try:
            return self.first_col + self.columns.index(name)
        except ValueError as exc:
            raise KeyError(f"column {name!r} is not part of this table") from exc

    def column_letter(self, name: str) -> str:
        """Return the Excel letter of a named column."""
        return get_column_letter(self.column_index(name))

    def reference(self, ws: Worksheet, name: str) -> Reference:
        """Return a chart Reference for one data column, excluding the header."""
        column = self.column_index(name)
        return Reference(
            worksheet=ws,
            min_col=column,
            max_col=column,
            min_row=self.first_row,
            max_row=self.last_row,
        )


def _probe_length(value: Any) -> int:
    """Approximate the rendered width of a value for auto-sizing."""
    if value is None:
        return 0
    if isinstance(value, float):
        return len(f"{value:,.4f}")
    return len(str(value))


def write_header_row(
    ws: Worksheet,
    row: int,
    headers: Sequence[str],
    *,
    start_col: int = 1,
    height: float = 30.0,
) -> None:
    """Write a navy table header row without a DataFrame."""
    for offset, label in enumerate(headers):
        cell = ws.cell(row=row, column=start_col + offset, value=label)
        cell.fill = solid(NAVY)
        cell.font = body_font(9, bold=True, color=WHITE)
        cell.alignment = Alignment(
            horizontal="center",
            vertical="center",
            wrap_text=True,
        )
        cell.border = Border(bottom=thin_side(NAVY, "medium"))
    ws.row_dimensions[row].height = height


def write_data_sheet(
    ws: Worksheet,
    frame: pd.DataFrame,
    start_row: int,
    *,
    start_col: int = 1,
    formats: Mapping[str, str] | None = None,
    widths: Mapping[str, float] | None = None,
    autofilter: bool = True,
    freeze: bool = True,
    banded: bool = True,
    wrap_columns: Sequence[str] = (),
    row_height: float | None = None,
    max_width: float = 42.0,
    link_columns: Sequence[str] = (),
    header_height: float = 30.0,
) -> TableBounds:
    """Write a DataFrame as a styled table with filter and frozen header.

    The header is navy with white text; body rows use hairline rules and a very
    light zebra band. Column widths are measured from the content, capped, and
    can be overridden by ``widths``.
    """
    columns = tuple(str(column) for column in frame.columns)
    if not columns:
        raise ValueError("cannot write a table without columns")
    formats = dict(formats or {})
    widths = dict(widths or {})
    wrap_set = set(wrap_columns)
    link_set = set(link_columns)

    # Measure widths before writing so wrapped rows can use the final width.
    measured: dict[str, float] = {}
    for name in columns:
        series = frame[name] if name in frame.columns else []
        content = max((_probe_length(value) for value in series), default=0)
        measured[name] = max(9.0, min(max_width, max(len(name), content) + 2.0))

    for offset, name in enumerate(columns):
        column = start_col + offset
        width = widths.get(name, measured[name])
        ws.column_dimensions[get_column_letter(column)].width = width

    for offset, name in enumerate(columns):
        cell = ws.cell(row=start_row, column=start_col + offset, value=name)
        cell.fill = solid(NAVY)
        cell.font = body_font(9, bold=True, color=WHITE)
        cell.alignment = Alignment(
            horizontal="center",
            vertical="center",
            wrap_text=True,
        )
        cell.border = Border(bottom=thin_side(NAVY, "medium"))
    ws.row_dimensions[start_row].height = header_height

    last_row = start_row
    for row_index, values in enumerate(
        frame.itertuples(index=False, name=None),
        start=start_row + 1,
    ):
        for offset, (name, value) in enumerate(zip(columns, values)):
            cell = ws.cell(row=row_index, column=start_col + offset)
            cell.value = excel_value(value)
            cell.font = body_font(9, color=INK)
            cell.border = Border(bottom=thin_side(BORDER_GREY, "hair"))
            if name in formats:
                cell.number_format = formats[name]
            if banded and (row_index - start_row) % 2 == 0:
                cell.fill = solid(ZEBRA)
            cell.alignment = Alignment(
                horizontal="left" if isinstance(value, str) else "right",
                vertical="top",
                wrap_text=name in wrap_set,
            )
            if name in link_set and isinstance(value, str) and value.startswith("http"):
                cell.hyperlink = value
                cell.font = body_font(9, color=NAVY, underline="single")

        if row_height is not None:
            ws.row_dimensions[row_index].height = row_height
        last_row = row_index

    last_col = start_col + len(columns) - 1
    if freeze:
        ws.freeze_panes = f"{get_column_letter(start_col)}{start_row + 1}"
    if autofilter and last_row > start_row:
        ws.auto_filter.ref = (
            f"{get_column_letter(start_col)}{start_row}:"
            f"{get_column_letter(last_col)}{last_row}"
        )

    return TableBounds(
        header_row=start_row,
        first_row=start_row + 1,
        last_row=last_row,
        first_col=start_col,
        last_col=last_col,
        columns=columns,
    )


# ---------------------------------------------------------------------------
# Conditional formatting
# ---------------------------------------------------------------------------


def add_data_bar(
    ws: Worksheet,
    cell_range: str,
    *,
    color: str = NAVY,
    start_type: str = "num",
    start_value: float = 0.0,
) -> None:
    """Add a solid data bar to a range."""
    rule = DataBarRule(
        start_type=start_type,
        start_value=start_value,
        end_type="max",
        color=color,
        showValue=True,
    )
    ws.conditional_formatting.add(cell_range, rule)


def add_color_scale(
    ws: Worksheet,
    cell_range: str,
    *,
    start_color: str = NEGATIVE_RED,
    mid_color: str = PALE_GOLD,
    end_color: str = POSITIVE_GREEN,
    mid_type: str = "percentile",
    mid_value: float = 50,
) -> None:
    """Add the house three-colour scale (red -> pale gold -> green)."""
    rule = ColorScaleRule(
        start_type="min",
        start_color=start_color,
        mid_type=mid_type,
        mid_value=mid_value,
        mid_color=mid_color,
        end_type="max",
        end_color=end_color,
    )
    ws.conditional_formatting.add(cell_range, rule)


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------


def _apply_axis_style(
    chart: BarChart | LineChart | ScatterChart,
    number_format: str | None,
) -> None:
    """Apply the shared axis treatment to a Cartesian chart."""
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    chart.x_axis.majorGridlines = None
    chart.y_axis.majorGridlines = None
    if isinstance(chart, ScatterChart):
        # Both scatter axes are numeric and openpyxl defaults them to the left.
        chart.x_axis.axPos = "b"
        chart.y_axis.axPos = "l"
    chart.x_axis.spPr = GraphicalProperties(
        ln=LineProperties(solidFill=BORDER_GREY)
    )
    chart.y_axis.spPr = GraphicalProperties(
        ln=LineProperties(solidFill=BORDER_GREY)
    )
    if number_format:
        chart.y_axis.numFmt = number_format


def new_chart(
    kind: ChartKind,
    title: str,
    *,
    x_title: str = "",
    y_title: str = "",
    width: float = 18.0,
    height: float = 9.0,
    number_format: str | None = None,
) -> Any:
    """Create a chart with the house defaults, without adding it to a sheet."""
    if kind == "bar":
        chart: Any = BarChart()
        chart.type = "bar"
        chart.grouping = "clustered"
    elif kind == "column":
        chart = BarChart()
        chart.type = "col"
        chart.grouping = "clustered"
    elif kind == "line":
        chart = LineChart()
    elif kind == "pie":
        chart = PieChart()
    else:
        raise ValueError(f"unsupported chart kind: {kind!r}")

    chart.title = title
    chart.width = width
    chart.height = height
    chart.legend = None

    if kind != "pie":
        if x_title:
            chart.x_axis.title = x_title
        if y_title:
            chart.y_axis.title = y_title
        _apply_axis_style(chart, number_format)

    return chart


def add_series(
    chart: Any,
    values: Reference,
    categories: Reference | None,
    title: str | None,
    *,
    color: str = NAVY,
    line: bool = False,
    line_width: int = 22000,
) -> Series:
    """Append a styled series to a chart."""
    series = Series(values, title=title)
    series.graphicalProperties = GraphicalProperties()
    series.graphicalProperties.line = LineProperties(solidFill=color)
    if line:
        series.graphicalProperties.line.width = line_width
        series.smooth = False
    else:
        series.graphicalProperties.solidFill = color
    chart.series.append(series)
    if categories is not None:
        chart.set_categories(categories)
    return series


def add_native_chart(
    ws: Worksheet,
    kind: ChartKind,
    title: str,
    anchor: str,
    *,
    values: Reference,
    categories: Reference | None = None,
    series_title: str | None = None,
    x_title: str = "",
    y_title: str = "",
    color: str = NAVY,
    number_format: str | None = None,
    width: float = 18.0,
    height: float = 9.0,
    show_percent: bool = False,
) -> Any:
    """Create and place a single-series native chart."""
    chart = new_chart(
        kind,
        title,
        x_title=x_title,
        y_title=y_title,
        width=width,
        height=height,
        number_format=number_format,
    )
    add_series(chart, values, categories, series_title, color=color, line=kind == "line")
    if kind == "pie" and show_percent:
        chart.dataLabels = DataLabelList()
        chart.dataLabels.showPercent = True
    ws.add_chart(chart, anchor)
    return chart


def add_scatter_chart(
    ws: Worksheet,
    title: str,
    anchor: str,
    *,
    x_values: Reference,
    y_values: Reference,
    series_title: str,
    x_title: str = "",
    y_title: str = "",
    color: str = NAVY,
    number_format: str | None = None,
    x_number_format: str | None = None,
    width: float = 18.0,
    height: float = 10.0,
    with_line: bool = False,
    marker_size: int = 6,
) -> ScatterChart:
    """Create and place an XY scatter chart."""
    chart = ScatterChart()
    chart.title = title
    if x_title:
        chart.x_axis.title = x_title
    if y_title:
        chart.y_axis.title = y_title
    chart.width = width
    chart.height = height
    chart.legend = None
    _apply_axis_style(chart, number_format)
    if x_number_format:
        chart.x_axis.numFmt = x_number_format

    series = Series(y_values, xvalues=x_values, title=series_title)
    series.marker = Marker(symbol="circle", size=marker_size)
    series.graphicalProperties = GraphicalProperties()
    series.graphicalProperties.line = LineProperties()
    if with_line:
        series.graphicalProperties.line.solidFill = color
        series.graphicalProperties.line.width = 22000
    else:
        series.graphicalProperties.line.noFill = True
    series.marker.graphicalProperties = GraphicalProperties(solidFill=color)
    chart.series.append(series)
    ws.add_chart(chart, anchor)
    return chart


def add_combo_chart(
    ws: Worksheet,
    title: str,
    anchor: str,
    *,
    bar_values: Reference,
    bar_categories: Reference,
    bar_title: str,
    bar_color: str = NAVY,
    line_values: Reference,
    line_title: str,
    line_color: str = GOLD,
    x_title: str = "",
    left_y_title: str = "",
    right_y_title: str = "",
    left_format: str = FMT_INT,
    right_format: str = FMT_DEC1,
    right_min: float | None = None,
    right_max: float | None = None,
    right_major_unit: float | None = None,
    width: float = 20.0,
    height: float = 10.0,
) -> BarChart:
    """Create a column-plus-line chart with the line on a secondary axis."""
    bar = BarChart()
    bar.type = "col"
    bar.grouping = "clustered"
    bar.add_data(bar_values, titles_from_data=True)
    bar.set_categories(bar_categories)
    bar.series[0].graphicalProperties = GraphicalProperties()
    bar.series[0].graphicalProperties.solidFill = bar_color
    bar.series[0].graphicalProperties.line = LineProperties(solidFill=bar_color)
    if x_title:
        bar.x_axis.title = x_title
    if left_y_title:
        bar.y_axis.title = left_y_title
    bar.y_axis.numFmt = left_format
    bar.width = width
    bar.height = height

    line = LineChart()
    line.add_data(line_values, titles_from_data=True)
    line.set_categories(bar_categories)
    # A distinct secondary category axis is what makes Excel treat the line as
    # a second axis group; sharing the primary category axis silently demotes it.
    line.x_axis.axId = 150
    line.x_axis.crossAx = 200
    line.x_axis.delete = True
    line.x_axis.axPos = "b"
    line.y_axis.axId = 200
    line.y_axis.crossAx = 150
    if right_y_title:
        line.y_axis.title = right_y_title
    line.y_axis.crosses = "max"
    line.y_axis.axPos = "r"
    line.y_axis.delete = False
    line.y_axis.numFmt = right_format
    line.y_axis.majorGridlines = None
    if right_min is not None:
        line.y_axis.scaling.min = right_min
    if right_max is not None:
        line.y_axis.scaling.max = right_max
    if right_major_unit is not None:
        line.y_axis.majorUnit = right_major_unit
    line.series[0].graphicalProperties = GraphicalProperties()
    line.series[0].graphicalProperties.line = LineProperties(
        solidFill=line_color,
        w=28000,
    )
    line.series[0].smooth = False

    bar += line
    bar.title = title
    bar.legend = None
    bar.x_axis.delete = False
    bar.x_axis.axPos = "b"
    bar.y_axis.delete = False
    bar.y_axis.crosses = "max"
    bar.x_axis.majorGridlines = None
    bar.y_axis.majorGridlines = None
    ws.add_chart(bar, anchor)
    return bar


# ---------------------------------------------------------------------------
# Sheet and workbook finishing
# ---------------------------------------------------------------------------


def configure_sheet(
    ws: Worksheet,
    *,
    tab_color: str = NAVY,
    gridlines: bool = False,
    zoom: int = 90,
    landscape: bool = True,
) -> None:
    """Apply the shared sheet-level presentation settings."""
    ws.sheet_view.showGridLines = gridlines
    ws.sheet_view.zoomScale = zoom
    ws.sheet_properties.tabColor = tab_color
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.orientation = "landscape" if landscape else "portrait"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0


def apply_footer(ws: Worksheet, pipeline_version: str, run_date: str) -> None:
    """Write the provenance footer required on every sheet."""
    ws.oddFooter.left.text = "NYC TLC Analytics Platform | Confidential"
    ws.oddFooter.left.size = 8
    ws.oddFooter.left.color = MUTED
    ws.oddFooter.right.text = f"pipeline {pipeline_version} | {run_date}"
    ws.oddFooter.right.size = 8
    ws.oddFooter.right.color = MUTED


def document_properties(
    workbook: Any,
    *,
    title: str,
    subject: str,
    description: str,
    creator: str = "NYC TLC Analytics Platform",
) -> None:
    """Set the document metadata that appears in Explorer and Office."""
    workbook.properties.creator = creator
    workbook.properties.title = title
    workbook.properties.subject = subject
    workbook.properties.description = description
    workbook.properties.keywords = "NYC TLC, driver economics, Excel model"
    workbook.properties.category = "Financial model"


def enable_formula_recalculation(workbook: Any) -> None:
    """Ask Excel to recalculate every formula when the workbook opens."""
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    workbook.calculation.calcMode = "auto"


def hyperlink_sheet(cell: Any, sheet_name: str, anchor: str = "A1") -> None:
    """Turn a cell into an internal link to another sheet.

    openpyxl writes a ``#``-prefixed string as an external target. An internal
    link needs ``location`` and no target, otherwise Excel opens a broken URL.
    """
    quoted = f"'{sheet_name}'" if " " in sheet_name else sheet_name
    cell.hyperlink = Hyperlink(
        ref=cell.coordinate,
        location=f"{quoted}!{anchor}",
    )
    cell.font = body_font(10, color=NAVY, underline="single")


def column_letter(index: int) -> str:
    """Small wrapper to keep builder code readable."""
    return get_column_letter(index)


__all__ = [
    "BODY_FONT",
    "BORDER_GREY",
    "FMT_DEC1",
    "FMT_DEC2",
    "FMT_DEC3",
    "FMT_INT",
    "FMT_PCT",
    "FMT_PCT_2",
    "FMT_SCORE",
    "FMT_USD",
    "FMT_USD_4",
    "FMT_USD_LARGE",
    "GOLD",
    "INK",
    "INPUT_BLUE",
    "KpiTile",
    "LIGHT_GREY",
    "MUTED",
    "NAVY",
    "NEGATIVE_RED",
    "PALE_GOLD",
    "PALE_GREEN",
    "PALE_RED",
    "POSITIVE_GREEN",
    "SLATE",
    "TableBounds",
    "TITLE_FONT",
    "WHITE",
    "ZEBRA",
    "add_color_scale",
    "add_combo_chart",
    "add_data_bar",
    "add_native_chart",
    "add_scatter_chart",
    "add_series",
    "apply_footer",
    "body_font",
    "box_border",
    "column_letter",
    "configure_sheet",
    "document_properties",
    "enable_formula_recalculation",
    "excel_value",
    "hyperlink_sheet",
    "kpi_tile_grid",
    "merge_write",
    "new_chart",
    "section_header",
    "solid",
    "style_input_cell",
    "title_block",
    "write_data_sheet",
    "write_header_row",
    "write_note",
]
