"""Render and compile the bilingual NYC TLC executive report.

Pipeline
--------
1. Wait for fresh marts (``reports._wait``), then load every mart, the KPI
   snapshot, the data-quality audit and the figure assets.
2. Build the language-specific context: formatted numbers, LaTeX-escaped strings
   and the table bodies.  Nothing is typed by hand -- a missing value prints
   ``n/a`` and a missing mart aborts the build.
3. Render ``latex_templates/executive_report_{en,es}.tex`` with Jinja2 using
   ``<< >>`` variable delimiters so that LaTeX braces are never ambiguous.
4. Compile with tectonic (XeTeX) into ``latex_templates/build`` and copy the
   result to ``reports/NYC_TLC_Executive_Report.pdf`` /
   ``reports/NYC_TLC_Informe_Ejecutivo.pdf``.
5. Verify: PDF magic bytes, page count, presence of the real KPI figures and the
   absence of unresolved placeholders or undefined references.  A failed build
   never overwrites a previous PDF.

CLI
---
``python -m reports.generate_report --lang both``
``python -m reports.generate_report --charts-only``
``python -m reports.generate_report --skip-charts --keep-build``
"""

from __future__ import annotations

import argparse
import math
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Final

import jinja2
import pandas as pd

if __package__ in (None, ""):  # allow `python reports/generate_report.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "reports"

from reports import __version__
from reports import chart_style as cs
from reports import generate_charts
from reports.generate_charts import DataBundle, load_bundle

__all__ = ["main", "build_context", "render_document", "compile_document", "latex_escape"]

REPO_ROOT: Path = Path(__file__).resolve().parents[1]
TEMPLATES_DIR: Path = Path(__file__).resolve().parent / "latex_templates"
BUILD_DIR: Path = TEMPLATES_DIR / "build"
ASSETS_DIR: Path = Path(__file__).resolve().parent / "assets"

OUTPUT_PDF: Final[dict[str, Path]] = {
    "en": REPO_ROOT / "reports" / "NYC_TLC_Executive_Report.pdf",
    "es": REPO_ROOT / "reports" / "NYC_TLC_Informe_Ejecutivo.pdf",
}

#: tectonic ships as a single binary; the absolute path is the documented install
#: location on this machine, with PATH as the fallback.
TECTONIC_CANDIDATES: tuple[str, ...] = (
    r"C:\Users\diego\AppData\Local\Programs\tectonic\tectonic.exe",
    "tectonic",
)

COMPILE_TIMEOUT_S: int = 900  # 15 min: the first run downloads the package bundle
MIN_PDF_BYTES: int = 60_000
MIN_PAGES: int = 12

REPORT_TITLES: Final[dict[str, str]] = {
    "en": "NYC TLC Executive Report",
    "es": "NYC TLC Informe Ejecutivo",
}
REPORT_SUBTITLES: Final[dict[str, str]] = {
    "en": "A real-data assessment of demand, driver economics and the minimum-pay rule "
    "across the five boroughs",
    "es": "Una evaluación con datos reales de la demanda, la economía del conductor y la "
    "regla de pago mínimo en los cinco distritos",
}
CLASSIFICATION: Final[dict[str, str]] = {
    "en": "Confidential — for the named recipient only",
    "es": "Confidencial — solo para el destinatario designado",
}

LATEX_SPECIALS: Final[dict[str, str]] = {
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    "\\": r"\textbackslash{}",
}

#: Any of these appearing in a rendered .tex file means the context was incomplete.
PLACEHOLDER_PATTERNS: Final[tuple[str, ...]] = (
    "<<",
    r"\VAR{",
    "{:.2f}",
    "??",
)
#: Whole-word variants: "financial" must not trip the NaN check.
PLACEHOLDER_WORDS: Final[tuple[str, ...]] = ("None", "nan", "NaN")


# ---------------------------------------------------------------------------
# Text and number formatting
# ---------------------------------------------------------------------------


def latex_escape(value: Any) -> str:
    """Escape every LaTeX-special character, one character at a time.

    Character-by-character replacement avoids the classic double-escaping bug
    where the backslash introduced for ``&`` is itself escaped on a later pass.
    """
    text = "" if value is None else str(value)
    return "".join(LATEX_SPECIALS.get(char, char) for char in text)


def _separators(lang: str) -> tuple[str, str]:
    """Return ``(thousands, decimal)`` separators for the report language."""
    return (",", ".") if lang == "en" else (".", ",")


def fmt_number(value: Any, lang: str, decimals: int = 0) -> str:
    """Format a number with thousands separators, or ``n/a`` when it is missing."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(number):
        return "n/a"
    thousands, decimal = _separators(lang)
    text = f"{number:,.{decimals}f}"
    # Swap through a sentinel so the two separators cannot collide.
    text = text.replace(",", "\x00").replace(".", decimal).replace("\x00", thousands)
    return text


def fmt_usd(value: Any, lang: str, decimals: int = 2) -> str:
    """Format a USD amount LaTeX-safely (``\\$`` in English, ``USD`` in Spanish)."""
    number = fmt_number(value, lang, decimals)
    if number == "n/a":
        return "n/a"
    return f"\\${number}" if lang == "en" else f"{number}~USD"


def fmt_pct(value: Any, lang: str, decimals: int = 2) -> str:
    """Format a percentage that is already expressed in percent units."""
    number = fmt_number(value, lang, decimals)
    if number == "n/a":
        return "n/a"
    return f"{number}\\,\\%"


def num_cell(value: Any, decimals: int = 2) -> str:
    """SI-unit column cell: always a dot decimal, never grouped (siunitx groups)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "{--}"
    if not math.isfinite(number):
        return "{--}"
    return f"{number:.{decimals}f}"


def int_cell(value: Any) -> str:
    """SI-unit column cell for an integer count."""
    return num_cell(value, 0)


def pct_cell(value: Any, decimals: int = 1, *, source: str = "value") -> str:
    """Format a *fraction* (0.284) as a percentage (28.4) in an S column.

    This guard exists because the marts are inconsistent by design: the KPI
    snapshot stores ``pct_rush_hour`` already multiplied by 100, while
    ``service_comparison`` stores the same concept as a fraction. Passing the
    wrong one to a plain number formatter prints a silent ``0.3`` or ``2840.0``,
    so the range is asserted at the point of use.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "{--}"
    if not math.isfinite(number):
        return "{--}"
    if not 0.0 <= number <= 1.0:
        raise ValueError(f"{source} is {number!r}; expected a fraction in [0, 1]")
    return num_cell(number * 100.0, decimals)


def nbsp(value: str) -> str:
    """Join a number and its unit with a non-breaking space."""
    return f"{value}~"


# ---------------------------------------------------------------------------
# Table builders
# ---------------------------------------------------------------------------


def _table_environment(body: str, spec: str, caption: str | None = None, label: str | None = None,
                       small: bool = False, floating: bool = True) -> str:
    """Wrap a tabular body in the project's booktabs table environment.

    Specs containing the ``L`` column type are typeset with ``tabularx`` so the
    paragraph columns share the text width; everything else uses plain
    ``tabular``.  Non-floating tables are used on the cover, where a float would
    be deferred to the next page.
    """
    font = "\\footnotesize" if small else ""
    caption_block = ""
    if caption:
        caption_block = f"\\caption{{{caption}}}" + (f"\\label{{{label}}}" if label else "")
    if "L" in spec:
        tabular = f"\\begin{{tabularx}}{{\\linewidth}}{{{spec}}}"
        tabular_end = "\\end{tabularx}"
    else:
        tabular = f"\\begin{{tabular}}{{{spec}}}"
        tabular_end = "\\end{tabular}"
    opening = "\\begin{table}[htbp]\n\\centering\n" if floating else "\\begin{center}\n"
    closing = "\\end{table}" if floating else "\\end{center}"
    return (
        f"{opening}{font}\n{tabular}\n"
        "\\toprule\n"
        f"{body}\n"
        "\\bottomrule\n"
        f"{tabular_end}\n"
        f"{caption_block}\n{closing}"
    )


def _service_label(service: str, lang: str) -> str:
    """Human label for a service type."""
    labels = {
        "hvfhv": {"en": "HVFHV", "es": "HVFHV"},
        "yellow": {"en": "Yellow medallion", "es": "Taxímetro amarillo"},
    }
    return labels.get(str(service), {}).get(lang, str(service))


def build_sources_table(bundle: DataBundle, lang: str) -> str:
    """The four real data sources with row counts, coverage and grain."""
    audit = bundle.audit
    rows_by_service = audit.get("ingestion", {}).get("rows_by_service", {})
    window = bundle.window_label
    weather = bundle.marts["weather_hourly"]
    weather_hours = len(weather)
    zones = len(bundle.zones_geo.get("features", []))
    boroughs = len(bundle.boroughs_geo.get("features", []))

    headers = {
        "en": ("Source", "Rows", "Coverage", "Grain"),
        "es": ("Fuente", "Filas", "Cobertura", "Granularidad"),
    }[lang]
    grain = {
        "en": (
            "one row per trip",
            "one row per trip",
            "one polygon per zone",
            "one row per hour",
        ),
        "es": (
            "una fila por viaje",
            "una fila por viaje",
            "un polígono por zona",
            "una fila por hora",
        ),
    }[lang]
    sources = {
        "en": (
            "Yellow medallion trip records (TLC, Parquet)",
            "HVFHV trip records (TLC, Parquet)",
            "TLC taxi zones and borough boundaries (GeoJSON)",
            "Open-Meteo ERA5 hourly weather (Parquet)",
        ),
        "es": (
            "Registros de viaje del medallón amarillo (TLC, Parquet)",
            "Registros de viaje HVFHV (TLC, Parquet)",
            "Zonas TLC y fronteras de distritos (GeoJSON)",
            "Meteorología horaria Open-Meteo ERA5 (Parquet)",
        ),
    }[lang]

    body_rows = [
        f"{latex_escape(sources[0])} & {int_cell(rows_by_service.get('yellow', 0))} & "
        f"{latex_escape(window)} & {latex_escape(grain[0])} \\\\",
        f"{latex_escape(sources[1])} & {int_cell(rows_by_service.get('hvfhv', 0))} & "
        f"{latex_escape(window)} & {latex_escape(grain[1])} \\\\",
        f"{latex_escape(sources[2])} & {int_cell(zones)} & "
        f"{latex_escape('WGS84 · EPSG:2263 source')} & {latex_escape(grain[2])} \\\\",
        f"{latex_escape(sources[3])} & {int_cell(weather_hours)} & "
        f"{latex_escape(window)} & {latex_escape(grain[3])} \\\\",
    ]
    spec = "@{}L S[table-format=8.0] L L@{}"
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"
    body = header + "\n\\midrule\n" + "\n".join(body_rows)
    if lang == "en":
        note_text = (
            f"263 polygons in the zone file, {zones} scored zones, {boroughs} borough boundaries."
        )
    else:
        note_text = (
            f"263 polígonos en el fichero de zonas, {zones} zonas puntuadas, "
            f"{boroughs} fronteras de distrito."
        )
    table = _table_environment(body, spec, small=True, floating=False)
    return f"{table}\n\\tnote{{{latex_escape(note_text)}}}"


def build_waterfall_table(bundle: DataBundle, lang: str) -> str:
    """The cleaning waterfall, with the retained block separated by a rule."""
    waterfall = bundle.audit.get("cleaning", {}).get("waterfall", [])
    rejections = [row for row in waterfall if str(row.get("reason", "")).upper() != "RETAINED"]
    rejections.sort(key=lambda row: float(row.get("rows", 0)), reverse=True)
    retained = [row for row in waterfall if str(row.get("reason", "")).upper() == "RETAINED"]

    headers = {
        "en": ("Rule (first violation wins)", "Rows", "Share", "What it removes"),
        "es": ("Regla (gana la primera infracción)", "Filas", "Peso", "Qué elimina"),
    }[lang]
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"

    rows = []
    for row in rejections:
        reason = str(row.get("reason", "")).replace("_", " ")
        share = float(row.get("share", 0.0)) * 100.0
        rows.append(
            f"{latex_escape(reason)} & {int_cell(row.get('rows'))} & {num_cell(share, 2)} & "
            f"{latex_escape(row.get('description', ''))} \\\\"
        )
    if retained:
        block = retained[0]
        rows.append("\\midrule")
        # No \textbf inside the S columns: siunitx detects the weight but drops the
        # group separator, so the bold styling stays on the text cells only.
        rows.append(
            f"\\textbf{{{latex_escape('Retained' if lang == 'en' else 'Retenidas')}}} & "
            f"{int_cell(block.get('rows'))} & "
            f"{num_cell(float(block.get('share', 0.0)) * 100.0, 2)} & "
            f"\\textbf{{{latex_escape(block.get('description', ''))}}} \\\\"
        )

    body = header + "\n\\midrule\n" + "\n".join(rows)
    spec = "@{}L S[table-format=8.0] S[table-format=1.2] L@{}"
    caption = (
        "Cleaning waterfall: each rejected row is attributed to the first rule it violates."
        if lang == "en"
        else "Embudo de limpieza: cada fila rechazada se atribuye a la primera regla que incumple."
    )
    return _table_environment(body, spec, caption=caption, label="tab:waterfall", small=True)


def build_service_table(bundle: DataBundle, lang: str) -> str:
    """Yellow versus HVFHV head-to-head."""
    data = bundle.marts["service_comparison"]
    headers = {
        "en": (
            "Service", "Trips", "Fare", "Pay", "Tip", "Min", "Miles", "mph",
            "USD/min", "USD/h", "Rush", "Weekend",
        ),
        "es": (
            "Servicio", "Viajes", "Tarifa", "Pago", "Propina", "Min", "Millas", "mph",
            "USD/min", "USD/h", "Punta", "Fin de semana",
        ),
    }[lang]
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"
    rows = []
    for row in data.itertuples():
        rows.append(
            " & ".join(
                [
                    latex_escape(_service_label(row.service_type, lang)),
                    int_cell(row.trips),
                    num_cell(row.avg_fare, 2),
                    num_cell(row.avg_driver_pay, 2),
                    pct_cell(row.avg_tip_ratio, 1, source="avg_tip_ratio"),
                    num_cell(row.avg_duration_mins, 1),
                    num_cell(row.avg_distance_miles, 2),
                    num_cell(row.avg_speed_mph, 1),
                    num_cell(row.avg_revenue_per_min, 3),
                    num_cell(row.implied_hourly_usd, 2),
                    # service_comparison stores these two shares as fractions.
                    pct_cell(row.pct_rush_hour, 1, source="pct_rush_hour"),
                    pct_cell(row.pct_weekend, 1, source="pct_weekend"),
                ]
            )
            + r" \\"
        )
    spec = (
        "@{}l S[table-format=8.0] S[table-format=2.2] S[table-format=2.2] "
        "S[table-format=2.1] S[table-format=2.1] S[table-format=1.2] S[table-format=2.1] "
        "S[table-format=1.3] S[table-format=2.2] S[table-format=2.1] S[table-format=2.1]@{}"
    )
    note = (
        "\\tnote{Tip and rush shares in percent. USD/h is earned on productive time only; "
        "Section~\\ref{sec:unit} adds deadhead.}"
        if lang == "en"
        else "\\tnote{Propina y punta en porcentaje. USD/h se gana solo en tiempo productivo; "
        "la Sección~\\ref{sec:unit} añade el tiempo muerto.}"
    )
    body = header + "\n\\midrule\n" + "\n".join(rows)
    caption = (
        "Yellow medallion versus high-volume for-hire, same window, same rules."
        if lang == "en"
        else "Medallón amarillo frente a vehículos de alquiler de gran volumen, misma "
        "ventana y mismas reglas."
    )
    table = _table_environment(body, spec, caption=caption, label="tab:service", small=True)
    return f"{{\\setlength{{\\tabcolsep}}{{3pt}}\n{table}\n}}\n{note}"


def build_platform_table(bundle: DataBundle, lang: str) -> str:
    """Per-platform economics, with an explicit not-applicable marker."""
    data = bundle.marts["platform_economics"].sort_values("trips", ascending=False)
    headers = {
        "en": ("Platform", "Service", "Trips", "Base fare", "Driver pay", "Take rate",
               "USD/min", "USD/h", "Approach"),
        "es": ("Plataforma", "Servicio", "Viajes", "Tarifa base", "Pago", "Comisión",
               "USD/min", "USD/h", "Aproximación"),
    }[lang]
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"
    rows = []
    for row in data.itertuples():
        take = "{--}" if pd.isna(row.take_rate) else pct_cell(
            row.take_rate, 2, source="platform_economics.take_rate"
        )
        approach = num_cell(row.avg_approach_minutes, 2)
        rows.append(
            " & ".join(
                [
                    latex_escape(row.platform),
                    latex_escape(_service_label(row.service_type, lang)),
                    int_cell(row.trips),
                    num_cell(float(row.base_fare) / 1e9, 2),
                    num_cell(float(row.driver_pay) / 1e9, 2),
                    take,
                    num_cell(row.avg_revenue_per_min, 3),
                    num_cell(row.implied_hourly_usd, 2),
                    approach,
                ]
            )
            + r" \\"
        )
    spec = (
        "@{}l l S[table-format=8.0] S[table-format=1.2] S[table-format=1.2] "
        "S[table-format=2.2] S[table-format=1.3] S[table-format=2.2] S[table-format=1.2]@{}"
    )
    note = (
        "\\tnote{Fare and pay in USD billions. Take rate is undefined for metered fares and "
        "prints \\texttt{--}.}"
        if lang == "en"
        else "\\tnote{Tarifa y pago en miles de millones de USD. La comisión no está definida "
        "para tarifas metradas y se imprime \\texttt{--}.}"
    )
    body = header + "\n\\midrule\n" + "\n".join(rows)
    caption = (
        "Platform economics: what each platform keeps and what it pays."
        if lang == "en"
        else "Economía por plataforma: qué retiene cada plataforma y cuánto paga."
    )
    table = _table_environment(body, spec, caption=caption, label="tab:platform", small=True)
    return f"{{\\setlength{{\\tabcolsep}}{{3pt}}\n{table}\n}}\n{note}"


def build_zone_table(bundle: DataBundle, lang: str) -> str:
    """Top fifteen rank-eligible zones by composite score."""
    zones = bundle.marts["zone_scores"]
    eligible = zones.dropna(subset=["rank_eligible"]).nsmallest(15, "rank_eligible")
    headers = {
        "en": ("Rank", "Zone", "Borough", "Trips", "USD/h", "Deadhead", "Composite"),
        "es": ("Puesto", "Zona", "Distrito", "Viajes", "USD/h", "Tiempo muerto", "Compuesta"),
    }[lang]
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"
    rows = []
    for row in eligible.itertuples():
        rows.append(
            " & ".join(
                [
                    int_cell(row.rank_eligible),
                    latex_escape(row.zone),
                    latex_escape(row.borough),
                    int_cell(row.total_trips),
                    num_cell(row.earnings_per_working_hour, 2),
                    num_cell(row.expected_deadhead_mins, 2),
                    num_cell(row.composite_score, 3),
                ]
            )
            + r" \\"
        )
    spec = "@{}S[table-format=2.0] L l S[table-format=7.0] S[table-format=3.2] S[table-format=2.2] S[table-format=1.3]@{}"
    caption = (
        "Top fifteen rank-eligible zones. Deadhead is the median measured HVFHV approach."
        if lang == "en"
        else "Quince zonas elegibles mejor situadas. El tiempo muerto es la mediana medida de "
        "aproximación HVFHV."
    )
    body = header + "\n\\midrule\n" + "\n".join(rows)
    return _table_environment(body, spec, caption=caption, label="tab:zones", small=True)


def build_vehicle_table(bundle: DataBundle, lang: str) -> str:
    """Vehicle economics at a 40-hour week."""
    data = bundle.marts["unit_economics"]
    block = data[data["weekly_hours"] == 40].sort_values("net_hourly_usd", ascending=False)
    headers = {
        "en": ("Vehicle", "Gross/h", "Variable/h", "Fixed/h", "Net/h", "Net/week", "Net/year"),
        "es": ("Vehículo", "Bruto/h", "Variable/h", "Fijo/h", "Neto/h", "Neto/semana", "Neto/año"),
    }[lang]
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"
    rows = []
    for row in block.itertuples():
        label = row.vehicle_es if lang == "es" else row.vehicle_en
        rows.append(
            " & ".join(
                [
                    latex_escape(label),
                    num_cell(row.gross_hourly_usd, 2),
                    num_cell(row.variable_cost_per_hour_usd, 2),
                    num_cell(row.fixed_cost_per_hour_usd, 2),
                    num_cell(row.net_hourly_usd, 2),
                    num_cell(row.net_weekly_usd, 2),
                    num_cell(float(row.net_annual_usd) / 1000.0, 1),
                ]
            )
            + r" \\"
        )
    spec = "@{}L S[table-format=2.2] S[table-format=1.2] S[table-format=1.2] S[table-format=2.2] S[table-format=4.2] S[table-format=3.1]@{}"
    note = (
        "\\tnote{All columns in USD except net/year, in USD thousands. A 40-hour week; "
        "the mart also carries 20, 30, 50 and 60 hours.}"
        if lang == "en"
        else "\\tnote{Todas las columnas en USD salvo el neto anual, en miles de USD. Semana "
        "de 40 horas; el mart también contiene 20, 30, 50 y 60 horas.}"
    )
    body = header + "\n\\midrule\n" + "\n".join(rows)
    caption = (
        "Vehicle economics at a 40-hour week, after energy, maintenance and fixed cost."
        if lang == "en"
        else "Economía del vehículo en una semana de 40 horas, tras energía, mantenimiento "
        "y coste fijo."
    )
    table = _table_environment(body, spec, caption=caption, label="tab:vehicles", small=True)
    return f"{table}\n{note}"


def build_tlc_table(bundle: DataBundle, lang: str) -> str:
    """The three published minimum-pay rate schedules."""
    data = bundle.marts["tlc_min_pay_sensitivity"].sort_values("per_minute")
    headers = {
        "en": ("Schedule", "USD/min", "USD/mile", "Trips tested", "Coverage", "Avg floor",
               "Avg pay net"),
        "es": ("Esquema", "USD/min", "USD/milla", "Viajes probados", "Cobertura",
               "Piso medio", "Pago neto medio"),
    }[lang]
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"
    rows = []
    for row in data.itertuples():
        rows.append(
            " & ".join(
                [
                    latex_escape(row.schedule),
                    num_cell(row.per_minute, 3),
                    num_cell(row.per_mile, 4),
                    int_cell(row.trips),
                    pct_cell(row.coverage_rate, 2, source="tlc_min_pay_sensitivity.coverage_rate"),
                    num_cell(row.avg_floor_usd, 2),
                    num_cell(row.avg_driver_pay_net_tolls, 2),
                ]
            )
            + r" \\"
        )
    spec = "@{}L S[table-format=1.3] S[table-format=1.4] S[table-format=8.0] S[table-format=2.2] S[table-format=2.2] S[table-format=2.2]@{}"
    note = (
        "\\tnote{Coverage is the share of HVFHV trips whose pay net of tolls meets the per-trip "
        "floor. It is an indicator, not a compliance finding.}"
        if lang == "en"
        else "\\tnote{La cobertura es la proporción de viajes HVFHV cuyo pago neto de peajes "
        "alcanza el piso por viaje. Es un indicador, no un dictamen de cumplimiento.}"
    )
    body = header + "\n\\midrule\n" + "\n".join(rows)
    caption = (
        "Minimum-pay floor coverage under the three published rate schedules."
        if lang == "en"
        else "Cobertura del piso de pago mínimo con los tres esquemas tarifarios publicados."
    )
    table = _table_environment(body, spec, caption=caption, label="tab:tlc", small=True)
    return f"{table}\n{note}"


def build_paystats_table(bundle: DataBundle, lang: str) -> str:
    """Percentiles of implied hourly income by service and peak regime."""
    data = bundle.marts["pay_stats"].sort_values(["service_type", "period"])
    headers = {
        "en": ("Service", "Period", "n", "p10", "p25", "p50", "p75", "p90", "p99", "Mean"),
        "es": ("Servicio", "Régimen", "n", "p10", "p25", "p50", "p75", "p90", "p99", "Media"),
    }[lang]
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"
    period = {"Peak": {"en": "Peak", "es": "Punta"}, "Off-Peak": {"en": "Off-peak", "es": "Valle"}}
    rows = []
    for row in data.itertuples():
        label = period.get(str(row.period), {}).get(lang, str(row.period))
        rows.append(
            " & ".join(
                [
                    latex_escape(_service_label(row.service_type, lang)),
                    latex_escape(label),
                    int_cell(row.n),
                    num_cell(row.p10, 1),
                    num_cell(row.p25, 1),
                    num_cell(row.p50, 1),
                    num_cell(row.p75, 1),
                    num_cell(row.p90, 1),
                    num_cell(row.p99, 1),
                    num_cell(row.mean, 1),
                ]
            )
            + r" \\"
        )
    spec = (
        "@{}l l S[table-format=8.0] S[table-format=3.1] S[table-format=3.1] "
        "S[table-format=3.1] S[table-format=3.1] S[table-format=3.1] S[table-format=3.1] "
        "S[table-format=3.1]@{}"
    )
    body = header + "\n\\midrule\n" + "\n".join(rows)
    caption = (
        "Percentiles of implied hourly driver income, in USD per hour, by service and "
        "peak regime. The mean hides exactly the spread this table exposes."
        if lang == "en"
        else "Percentiles del ingreso horario implícito del conductor, en USD por hora, por "
        "servicio y régimen de demanda. La media esconde justo la dispersión que muestra "
        "esta tabla."
    )
    return _table_environment(body, spec, caption=caption, label="tab:paystats", small=True)


MART_DESCRIPTIONS_ES: Final[dict[str, str]] = {
    "kpi_table": "Indicadores principales con etiquetas bilingües.",
    "zone_hour_demand": "Demanda, ingreso y velocidad por zona TLC y hora.",
    "heatmap_dow_hour": "Malla ciudad de 24×7 de velocidad e ingreso por minuto.",
    "borough_summary": "Agregación por distrito para todos los servicios.",
    "platform_economics": "Economía unitaria por plataforma (Uber, Lyft, Via, Juno, Yellow).",
    "service_comparison": "Comparación directa entre medallón y HVFHV.",
    "daily_demand": "Demanda, ingreso y clima diarios para las series temporales.",
    "city_hourly_demand": "Recuentos e ingresos horarios de la ciudad; insumo de la regresión.",
    "pay_stats": "Percentiles del ingreso horario implícito por servicio y régimen.",
    "pay_distribution": "Histograma del ingreso horario implícito en intervalos de 5 USD.",
    "trip_duration_hist": "Histograma de duración de viaje por servicio.",
    "pareto_zones": "Concentración 80/20 del ingreso por zona.",
    "airport_economics": "Economía de recogida en aeropuerto frente a calle.",
    "tlc_min_pay_sensitivity": "Cobertura del piso TLC bajo tres esquemas tarifarios.",
    "unit_economics": "Economía del conductor para combustión, eléctrico y arrendamiento.",
    "take_rate_sensitivity": "Ingreso neto horario según comisión y utilización.",
}


def build_marts_table(bundle: DataBundle, lang: str) -> str:
    """The full mart inventory: manifest entries plus the feature-stage artefacts."""
    manifest = bundle.manifest.get("marts", {})
    headers = {
        "en": ("Mart", "Rows", "Cols", "Description"),
        "es": ("Mart", "Filas", "Columnas", "Descripción"),
    }[lang]
    header = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\"

    rows = []
    for name, info in manifest.items():
        description = (
            MART_DESCRIPTIONS_ES.get(name, str(info.get("description", "")))
            if lang == "es"
            else str(info.get("description", ""))
        )
        rows.append(
            f"\\texttt{{{latex_escape(name)}}} & {int_cell(info.get('rows'))} & "
            f"{int_cell(len(info.get('columns', [])))} & {latex_escape(description)} \\\\"
        )
    # Three artefacts are written directly by the feature stage and are not in the
    # manifest; the report reads them, so they are listed here explicitly.
    extras = [
        ("zone_scores", len(bundle.marts["zone_scores"]), len(bundle.marts["zone_scores"].columns),
         "Puntuación compuesta y ranking por zona (incluye is_nyc_zone)."
         if lang == "es" else "Composite score and ranking per zone (carries is_nyc_zone)."),
        ("zone_deadhead_risk", len(bundle.marts["zone_deadhead_risk"]),
         len(bundle.marts["zone_deadhead_risk"].columns),
         "Tiempo muerto medido y frecuencia de recogida por zona."
         if lang == "es" else "Measured deadhead and hail frequency per zone."),
        ("weather_hourly", len(bundle.marts["weather_hourly"]),
         len(bundle.marts["weather_hourly"].columns),
         "Serie meteorológica horaria de ERA5 para la ciudad."
         if lang == "es" else "ERA5 hourly weather series for the city."),
    ]
    for name, n_rows, n_cols, description in extras:
        rows.append(
            f"\\texttt{{{latex_escape(name)}}} & {int_cell(n_rows)} & {int_cell(n_cols)} & "
            f"{latex_escape(description)} \\\\"
        )

    body = header + "\n\\midrule\n" + "\n".join(rows)
    spec = "@{}p{3.9cm} r r p{7.3cm}@{}"
    note = (
        "\\tnote{The manifest lists 16 marts; \\texttt{zone\\_scores}, "
        "\\texttt{zone\\_deadhead\\_risk} and \\texttt{weather\\_hourly} are written directly by "
        "the feature stage and are included because this report reads them.}"
        if lang == "en"
        else "\\tnote{El manifiesto lista 16 martes; \\texttt{zone\\_scores}, "
        "\\texttt{zone\\_deadhead\\_risk} y \\texttt{weather\\_hourly} los escribe directamente "
        "la etapa de variables y se incluyen porque este informe los lee.}"
    )
    table = _table_environment(body, spec, small=True)
    return f"{table}\n{note}"


def build_rules_table(bundle: DataBundle, lang: str) -> str:
    """Every quality rule with its executable predicate."""
    rules = bundle.audit.get("rules_applied", [])
    headers = {
        "en": ("Rule", "Predicate (SQL)", "What it rejects"),
        "es": ("Regla", "Predicado (SQL)", "Qué rechaza"),
    }[lang]
    rows = []
    for rule in rules:
        predicate = latex_escape(rule.get("predicate", ""))
        # Allow line breaks inside long unbreakable identifiers.
        predicate = predicate.replace(r"\_", r"\_\allowbreak{}").replace(",", r",\allowbreak{}")
        rows.append(
            f"\\texttt{{{latex_escape(rule.get('rule', ''))}}} & "
            f"{{\\ttfamily\\scriptsize {predicate}}} & "
            f"{latex_escape(rule.get('description', ''))} \\\\"
        )
    body = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\" + "\n\\midrule\n" + "\n".join(rows)
    spec = "@{}p{2.6cm} p{7.0cm} p{5.6cm}@{}"
    return _table_environment(body, spec, small=True)


def build_assumptions_table(bundle: DataBundle, lang: str) -> str:
    """The model's hard-coded assumptions, with their basis."""
    unit = bundle.marts["unit_economics"]
    ice = unit[(unit["vehicle_code"] == "ICE") & (unit["weekly_hours"] == 40)].iloc[0]
    ev = unit[(unit["vehicle_code"] == "EV") & (unit["weekly_hours"] == 40)].iloc[0]
    lease = unit[(unit["vehicle_code"] == "LEASE") & (unit["weekly_hours"] == 40)].iloc[0]
    fixed = {code: float(block["fixed_cost_per_hour_usd"].iloc[0] * block["weekly_hours"].iloc[0])
             for code, block in unit.groupby("vehicle_code")}
    snapshot = bundle.snapshot

    entries_en = [
        ("Working weeks per year", "50", "Model convention; net annual = net weekly × 50."),
        ("ICE fuel and maintenance", f"{float(ice['variable_cost_per_mile_usd']):.4f} USD/mile",
         "4.15 USD/gal at 24 mpg plus maintenance, insurance and depreciation."),
        ("EV energy and maintenance", f"{float(ev['variable_cost_per_mile_usd']):.4f} USD/mile",
         "0.30 kWh/mile at 0.34 USD/kWh plus maintenance, insurance and depreciation."),
        ("Weekly fixed cost — ICE", f"{fixed.get('ICE', 0):.0f} USD/week", "Financing, insurance, licensing, phone."),
        ("Weekly fixed cost — EV", f"{fixed.get('EV', 0):.0f} USD/week", "Same basket, lower energy and maintenance."),
        ("Weekly fixed cost — lease", f"{fixed.get('LEASE', 0):.0f} USD/week", "Open-ended TLC rental; depreciation is priced into the rent."),
        ("TLC floor — per minute", f"{float(snapshot['tlc_min_pay_rate_per_minute']):.2f} USD/min",
         "Published 2024 schedule; overridden by environment variable when the TLC updates it."),
        ("TLC floor — per mile", f"{float(snapshot['tlc_min_pay_rate_per_mile']):.2f} USD/mile",
         "Published 2024 schedule."),
        ("TLC utilisation assumption", f"{float(snapshot['tlc_utilisation_rate']):.2f}",
         "Passenger-on-board share used by the shift-level rule."),
        ("Deadhead horizon", "10 minutes", "Horizon used by the risk tables and the Markov edge filter."),
        ("Minimum trips for ranking", "250", "Below this a zone's averages are small-sample noise."),
        ("Composite weights", "0.55 / 0.20 / 0.25", "Earnings rate / tip ratio / demand density."),
        ("Analysis window", f"{bundle.window_label}", "Four sampled months of 2025 (Jan, Apr, Jul, Oct)."),
        ("Zero-distance trips", f"{int(bundle.audit['cleaning'].get('zero_distance_trips', 0)):,}",
         "Speed excluded; duration retained."),
    ]
    entries_es = [
        ("Semanas trabajadas al año", "50", "Convención del modelo; neto anual = neto semanal × 50."),
        ("Combustible y mantenimiento ICE", f"{float(ice['variable_cost_per_mile_usd']):.4f} USD/milla",
         "4,15 USD/galón a 24 mpg más mantenimiento, seguro y depreciación."),
        ("Energía y mantenimiento EV", f"{float(ev['variable_cost_per_mile_usd']):.4f} USD/milla",
         "0,30 kWh/milla a 0,34 USD/kWh más mantenimiento, seguro y depreciación."),
        ("Coste fijo semanal — ICE", f"{fixed.get('ICE', 0):.0f} USD/semana", "Financiación, seguro, licencias, teléfono."),
        ("Coste fijo semanal — EV", f"{fixed.get('EV', 0):.0f} USD/semana", "Misma cesta, menor energía y mantenimiento."),
        ("Coste fijo semanal — arrendamiento", f"{fixed.get('LEASE', 0):.0f} USD/semana",
         "Alquiler TLC abierto; la depreciación va incluida en la renta."),
        ("Piso TLC — por minuto", f"{float(snapshot['tlc_min_pay_rate_per_minute']):.2f} USD/min",
         "Esquema publicado de 2024; se sobrescribe por variable de entorno cuando la TLC lo actualiza."),
        ("Piso TLC — por milla", f"{float(snapshot['tlc_min_pay_rate_per_mile']):.2f} USD/milla",
         "Esquema publicado de 2024."),
        ("Hipótesis de utilización TLC", f"{float(snapshot['tlc_utilisation_rate']):.2f}",
         "Proporción de tiempo con pasajero a bordo usada por la regla de turno."),
        ("Horizonte de tiempo muerto", "10 minutos", "Horizonte de las tablas de riesgo y del filtro de aristas de Markov."),
        ("Mínimo de viajes para el ranking", "250", "Por debajo, las medias de una zona son ruido de muestra pequeña."),
        ("Pesos de la puntuación compuesta", "0,55 / 0,20 / 0,25", "Ingreso / propina / densidad de demanda."),
        ("Ventana de análisis", f"{bundle.window_label}", "Cuatro meses muestreados de 2025 (ene, abr, jul, oct)."),
        ("Viajes con distancia cero", f"{int(bundle.audit['cleaning'].get('zero_distance_trips', 0)):,}",
         "Velocidad excluida; duración conservada."),
    ]
    entries = entries_en if lang == "en" else entries_es
    headers = ("Assumption", "Value", "Basis") if lang == "en" else ("Supuesto", "Valor", "Base")
    rows = [
        f"{latex_escape(name)} & {latex_escape(value)} & {latex_escape(basis)} \\\\"
        for name, value, basis in entries
    ]
    body = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\" + "\n\\midrule\n" + "\n".join(rows)
    spec = "@{}L l L@{}"
    return _table_environment(body, spec, small=True)


def build_nomenclature_table(bundle: DataBundle, lang: str) -> str:
    """Symbol table for every quantity used in the display equations."""
    entries_en = [
        (r"$N_z$", "Trips with origin in zone $z$", "trips"),
        (r"$P_z$", "Driver pay in zone $z$, tips included", "USD"),
        (r"$\Theta_z$", "Tip revenue in zone $z$", "USD"),
        (r"$M_z$", "Sum of trip minutes in zone $z$", "minutes"),
        (r"$\hat d_z$", "Expected deadhead (median measured approach)", "minutes"),
        (r"$E_z$", "Earnings per working minute", "USD/min"),
        (r"$T_z$", "Tip ratio, tips over base fare", "ratio"),
        (r"$D_z$", "Demand density, trips over the city mean", "ratio"),
        (r"$w_E, w_T, w_D$", "Composite weights (0.55, 0.20, 0.25)", "weights"),
        (r"$S_z$", "Composite zone score", "index"),
        (r"$\tau$", "Platform take rate", "share"),
        (r"$\pi_h$", "Net hourly driver income", "USD/h"),
        (r"$G$", "Observed gross hourly income", "USD/h"),
        (r"$c^{\text{var}}$", "Variable cost per mile", "USD/mile"),
        (r"$\bar v$", "Miles per working hour", "mph"),
        (r"$F$", "Weekly fixed cost", "USD/week"),
        (r"$h$", "Weekly hours worked", "hours"),
        (r"$P_{ij}$", "Markov transition probability $i \to j$", "probability"),
        (r"$w_{ij}$", "Distance-decay weight", "weight"),
        (r"$s_j$", "Observed pickup share of zone $j$", "share"),
        (r"$D_0$", "Median observed trip distance", "miles"),
        (r"$\delta_i$", "Measured approach time of trip $i$", "minutes"),
        (r"$\phi_i$", "TLC minimum-pay floor for trip $i$", "USD"),
        (r"$r_m, r_d$", "TLC rate per minute and per mile", "USD/min, USD/mile"),
        (r"$\beta$", "Precipitation elasticity of hourly trips", "pp per mm"),
        (r"$Q_{hw}$", "Hourly city-wide trips", "trips/h"),
        (r"$p_{hw}$", "Hourly precipitation", "mm/h"),
        (r"$\alpha_h$", "Hour-of-week fixed effect", "log trips"),
    ]
    entries_es = [
        (r"$N_z$", "Viajes con origen en la zona $z$", "viajes"),
        (r"$P_z$", "Pago al conductor en la zona $z$, propinas incluidas", "USD"),
        (r"$\Theta_z$", "Ingreso por propinas en la zona $z$", "USD"),
        (r"$M_z$", "Suma de minutos de viaje en la zona $z$", "minutos"),
        (r"$\hat d_z$", "Tiempo muerto esperado (mediana de aproximación medida)", "minutos"),
        (r"$E_z$", "Ingreso por minuto trabajado", "USD/min"),
        (r"$T_z$", "Ratio de propina, propinas sobre tarifa base", "ratio"),
        (r"$D_z$", "Densidad de demanda, viajes sobre la media de la ciudad", "ratio"),
        (r"$w_E, w_T, w_D$", "Pesos de la puntuación compuesta (0,55, 0,20, 0,25)", "pesos"),
        (r"$S_z$", "Puntuación compuesta de la zona", "índice"),
        (r"$\tau$", "Comisión de la plataforma", "proporción"),
        (r"$\pi_h$", "Ingreso neto horario del conductor", "USD/h"),
        (r"$G$", "Ingreso bruto horario observado", "USD/h"),
        (r"$c^{\text{var}}$", "Coste variable por milla", "USD/milla"),
        (r"$\bar v$", "Millas por hora trabajada", "mph"),
        (r"$F$", "Coste fijo semanal", "USD/semana"),
        (r"$h$", "Horas trabajadas por semana", "horas"),
        (r"$P_{ij}$", "Probabilidad de transición de Markov $i \to j$", "probabilidad"),
        (r"$w_{ij}$", "Peso de decaimiento por distancia", "peso"),
        (r"$s_j$", "Participación observada de recogidas de la zona $j$", "proporción"),
        (r"$D_0$", "Mediana observada de la distancia por viaje", "millas"),
        (r"$\delta_i$", "Tiempo de aproximación medido del viaje $i$", "minutos"),
        (r"$\phi_i$", "Piso de pago mínimo TLC del viaje $i$", "USD"),
        (r"$r_m, r_d$", "Tarifa TLC por minuto y por milla", "USD/min, USD/milla"),
        (r"$\beta$", "Elasticidad de los viajes horarios a la precipitación", "pp por mm"),
        (r"$Q_{hw}$", "Viajes horarios de la ciudad", "viajes/h"),
        (r"$p_{hw}$", "Precipitación horaria", "mm/h"),
        (r"$\alpha_h$", "Efecto fijo de hora de la semana", "log viajes"),
    ]
    entries = entries_en if lang == "en" else entries_es
    headers = ("Symbol", "Definition", "Unit") if lang == "en" else ("Símbolo", "Definición", "Unidad")
    rows = [
        f"{symbol} & {latex_escape(definition)} & {latex_escape(unit)} \\\\"
        for symbol, definition, unit in entries
    ]
    body = " & ".join(f"{{{latex_escape(h)}}}" for h in headers) + r" \\" + "\n\\midrule\n" + "\n".join(rows)
    spec = "@{}l L l@{}"
    return _table_environment(body, spec, small=True)


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Derived:
    """Values computed from the marts that the snapshot does not expose directly."""

    hvfhv_share_pct: float
    yellow_share_pct: float
    yellow_hourly: float
    hvfhv_hourly: float
    yellow_premium_pct: float
    airport_hourly: float
    street_hourly: float
    pareto_count: int
    pareto_share: float
    zone82_zone: str
    zone82_trips: int
    zone82_rank: int
    deadhead_rho: float
    deadhead_median: float
    approach_p90: float
    d0_miles: float
    markov_edges: int
    source_crs: str
    top_zone_rate: float
    r1_gain: float
    ev_ice_gap: float
    lease_gap_20: float
    lease_crossover: float
    lease_ev_crossover: float
    elasticity_beta: float
    elasticity_se: float
    elasticity_r2: float
    elasticity_n: int
    elasticity_t: float
    elasticity_lo: float
    elasticity_hi: float
    take_gap: float
    uber_take: float
    lyft_take: float
    uber_trips: int
    lyft_trips: int
    tlc_coverage: float
    tlc_coverage_2025: float
    tlc_coverage_amend: float
    tlc_avg_pay: float
    tlc_avg_floor: float
    tlc_drop: float
    neg_fare_rows: int
    neg_fare_share: float
    zero_distance: int
    retention_pct: float
    rows_in: int
    rule_count: int
    mart_count: int
    figure_count: int
    zone_count: int
    min_trips: int
    ewr_trips: int
    hvfhv_take_rate: float
    deadhead_share: float
    utilisation: float
    utilisation_assumption: float
    tlc_utilisation_pct: float
    hvfhv_tip_ratio: float
    yellow_tip_ratio: float
    hvfhv_peak_median: float
    hvfhv_offpeak_median: float
    yellow_peak_median: float
    yellow_offpeak_median: float


def compute_derived(bundle: DataBundle) -> Derived:
    """Compute every derived quantity once, from the marts only."""
    snapshot = bundle.snapshot
    zones = bundle.marts["zone_scores"]
    service = bundle.marts["service_comparison"].set_index("service_type")
    platform = bundle.marts["platform_economics"].set_index("platform")
    pareto = bundle.marts["pareto_zones"].sort_values("revenue_rank")
    crossing = pareto[pareto["cumulative_share"] >= 0.80].iloc[0]
    risk = bundle.marts["zone_deadhead_risk"]
    unit = bundle.marts["unit_economics"]
    tlc = bundle.marts["tlc_min_pay_sensitivity"].set_index("schedule")

    total_trips = float(snapshot["total_trips"])
    hvfhv_trips = float(service.loc["hvfhv", "trips"])
    yellow_trips = float(service.loc["yellow", "trips"])
    yellow_hourly = float(service.loc["yellow", "implied_hourly_usd"])
    hvfhv_hourly = float(service.loc["hvfhv", "implied_hourly_usd"])

    zone82 = zones[zones["pu_location_id"] == 82].iloc[0]
    top_zone = zones.dropna(subset=["rank_eligible"]).nsmallest(1, "rank_eligible").iloc[0]

    ice40 = unit[(unit["vehicle_code"] == "ICE") & (unit["weekly_hours"] == 40)].iloc[0]
    ev40 = unit[(unit["vehicle_code"] == "EV") & (unit["weekly_hours"] == 40)].iloc[0]
    ice20 = unit[(unit["vehicle_code"] == "ICE") & (unit["weekly_hours"] == 20)].iloc[0]
    lease20 = unit[(unit["vehicle_code"] == "LEASE") & (unit["weekly_hours"] == 20)].iloc[0]

    def crossover(left: str, right: str) -> float:
        a = unit[unit["vehicle_code"] == left].iloc[0]
        b = unit[unit["vehicle_code"] == right].iloc[0]
        fixed_a = float(a["fixed_cost_per_hour_usd"]) * float(a["weekly_hours"])
        fixed_b = float(b["fixed_cost_per_hour_usd"]) * float(b["weekly_hours"])
        variable_a = float(a["variable_cost_per_hour_usd"])
        variable_b = float(b["variable_cost_per_hour_usd"])
        if abs(variable_a - variable_b) < 1e-9:
            return float("nan")
        return (fixed_b - fixed_a) / (variable_a - variable_b)

    elasticity = bundle.elasticity
    beta = float(elasticity.get("elasticity_log_trips_per_mm", float("nan")))
    se = float(elasticity.get("std_error", float("nan")))
    r2_within = float(elasticity.get("r_squared_within", float("nan")))
    n_obs = int(elasticity.get("observations", 0))

    markov = pd.read_parquet(generate_charts.MARTS_DIR / "markov_transition_matrix.parquet")

    p90_weighted = float(
        (risk["p90_approach_mins"].fillna(0) * risk["trips"]).sum() / max(risk["trips"].sum(), 1)
    )
    coverage_2024 = float(tlc.loc["2024 schedule", "coverage_rate"])
    coverage_cpi = float(tlc.loc["2025 CPI +5% (effective 2025-08-01)", "coverage_rate"])
    coverage_amend = float(tlc.loc["2025 adopted amendment (vote 2025-09-09)", "coverage_rate"])

    # The TLC's own time-utilisation figure for the shift-level rule lives in the
    # snapshot note ("53.3% time / 68.5% distance from 2025-08-01").  Parse it
    # rather than retyping it; if the note changes shape the report says n/a
    # instead of silently quoting the modelling assumption as a published fact.
    note = str(snapshot.get("tlc_min_pay_note", ""))
    match = re.search(r"(\d+(?:\.\d+)?)\s*%\s*time", note)
    tlc_time_utilisation = float(match.group(1)) if match else float("nan")

    pay_stats = bundle.marts["pay_stats"]

    def _median(service: str, period: str) -> float:
        row = pay_stats[(pay_stats["service_type"] == service) & (pay_stats["period"] == period)]
        return float(row["p50"].iloc[0]) if not row.empty else float("nan")

    return Derived(
        hvfhv_share_pct=100.0 * hvfhv_trips / total_trips,
        yellow_share_pct=100.0 * yellow_trips / total_trips,
        yellow_hourly=yellow_hourly,
        hvfhv_hourly=hvfhv_hourly,
        yellow_premium_pct=100.0 * (yellow_hourly / hvfhv_hourly - 1.0),
        airport_hourly=float(bundle.marts["airport_economics"].set_index("segment").loc[
            "Airport pickup", "implied_hourly_usd"]),
        street_hourly=float(bundle.marts["airport_economics"].set_index("segment").loc[
            "Street pickup", "implied_hourly_usd"]),
        pareto_count=int(crossing["revenue_rank"]),
        pareto_share=float(crossing["cumulative_zone_share"]) * 100.0,
        zone82_zone=str(zone82["zone"]),
        zone82_trips=int(zone82["total_trips"]),
        zone82_rank=int(zone82["rank_eligible"]) if pd.notna(zone82["rank_eligible"]) else -1,
        deadhead_rho=float(risk["pickups_per_hour"].corr(risk["expected_deadhead_mins"], method="spearman")),
        deadhead_median=float(risk["expected_deadhead_mins"].median()),
        approach_p90=p90_weighted,
        d0_miles=float("nan"),  # not published in the marts; reported symbolically
        markov_edges=int(len(markov)),
        source_crs=str(bundle.zones_geo.get("source_crs", "n/a")),
        top_zone_rate=float(top_zone["earnings_per_working_hour"]),
        r1_gain=(float(top_zone["earnings_per_working_hour"])
                 - float(snapshot["earnings_per_working_hour_usd"])) / 2.0 * 40.0,
        ev_ice_gap=float(ev40["net_hourly_usd"] - ice40["net_hourly_usd"]),
        lease_gap_20=float(ice20["net_hourly_usd"] - lease20["net_hourly_usd"]),
        lease_crossover=crossover("ICE", "LEASE"),
        lease_ev_crossover=crossover("EV", "LEASE"),
        elasticity_beta=beta,
        elasticity_se=se,
        elasticity_r2=r2_within,
        elasticity_n=n_obs,
        elasticity_t=beta / se if se else float("nan"),
        elasticity_lo=beta - 1.96 * se,
        elasticity_hi=beta + 1.96 * se,
        take_gap=float(platform.loc["Uber", "take_rate"] - platform.loc["Lyft", "take_rate"]) * 100.0,
        uber_take=float(platform.loc["Uber", "take_rate"]) * 100.0,
        lyft_take=float(platform.loc["Lyft", "take_rate"]) * 100.0,
        uber_trips=int(platform.loc["Uber", "trips"]),
        lyft_trips=int(platform.loc["Lyft", "trips"]),
        tlc_coverage=coverage_2024 * 100.0,
        tlc_coverage_2025=coverage_cpi * 100.0,
        tlc_coverage_amend=coverage_amend * 100.0,
        tlc_avg_pay=float(tlc.iloc[0]["avg_driver_pay_net_tolls"]),
        tlc_avg_floor=float(tlc.iloc[0]["avg_floor_usd"]),
        tlc_drop=(coverage_2024 - coverage_cpi) * 100.0,
        neg_fare_rows=int(next((row["rows"] for row in bundle.audit["cleaning"]["waterfall"]
                                if row["reason"] == "negative_fare"), 0)),
        neg_fare_share=float(next((row["share"] for row in bundle.audit["cleaning"]["waterfall"]
                                   if row["reason"] == "negative_fare"), 0.0)) * 100.0,
        zero_distance=int(bundle.audit["cleaning"].get("zero_distance_trips", 0)),
        retention_pct=float(bundle.audit["cleaning"].get("retention_rate", 0.0)) * 100.0,
        rows_in=int(bundle.audit["cleaning"].get("rows_in", 0)),
        rule_count=len(bundle.audit.get("rules_applied", [])),
        mart_count=len(list(generate_charts.MARTS_DIR.glob("*.csv"))),
        figure_count=len(generate_charts.FIGURE_NAMES),
        zone_count=len(zones),
        min_trips=250,
        ewr_trips=int(zones.loc[zones["pu_location_id"] == 1, "total_trips"].sum()),
        hvfhv_take_rate=float(snapshot["hvfhv_take_rate"]) * 100.0,
        deadhead_share=float(snapshot["deadhead_share_of_working_time"]) * 100.0,
        utilisation=float(
            snapshot.get("utilisation_assumption_for_modelling", snapshot["tlc_utilisation_rate"])
        ) * 100.0,
        utilisation_assumption=float(
            snapshot.get("utilisation_assumption_for_modelling", snapshot["tlc_utilisation_rate"])
        ),
        tlc_utilisation_pct=tlc_time_utilisation,
        hvfhv_tip_ratio=float(service.loc["hvfhv", "avg_tip_ratio"]) * 100.0,
        yellow_tip_ratio=float(service.loc["yellow", "avg_tip_ratio"]) * 100.0,
        hvfhv_peak_median=_median("hvfhv", "Peak"),
        hvfhv_offpeak_median=_median("hvfhv", "Off-Peak"),
        yellow_peak_median=_median("yellow", "Peak"),
        yellow_offpeak_median=_median("yellow", "Off-Peak"),
    )


def build_meta(bundle: DataBundle, lang: str, now: datetime | None = None) -> dict[str, str]:
    """Cover-page metadata, in the report language."""
    now = now or datetime.now()
    months_en = ("January", "February", "March", "April", "May", "June", "July",
                 "August", "September", "October", "November", "December")
    months_es = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
                 "agosto", "septiembre", "octubre", "noviembre", "diciembre")
    if lang == "en":
        date_text = f"{now.day} {months_en[now.month - 1]} {now.year}"
    else:
        date_text = f"{now.day} de {months_es[now.month - 1]} de {now.year}"
    window_start, _, window_end = bundle.window_label.partition(" to ")
    contract = str(bundle.audit.get("cleaning", {}).get("contract_status", "n/a"))
    return {
        "title": REPORT_TITLES[lang],
        "subtitle": REPORT_SUBTITLES[lang],
        "author": "Principal Data Architect",
        "organisation": "NYC TLC Mobility Intelligence Platform",
        "classification": CLASSIFICATION[lang],
        "date": date_text,
        "window_start": window_start,
        "window_end": window_end or window_start,
        "pipeline_version": str(bundle.manifest.get("pipeline_version", "n/a")),
        "run_id": str(bundle.manifest.get("run_id", "n/a")),
        "audit_run_id": str(bundle.audit.get("run_id", "n/a")),
        "report_code": f"TLC-EXEC-2025-{'EN' if lang == 'en' else 'ES'}",
        "contract_status": contract,
        "contract_status_es": {"passed": "superado", "failed": "fallido"}.get(contract, contract),
        "mart_count": str(len(list(generate_charts.MARTS_DIR.glob("*.csv")))),
    }


def build_values(derived: Derived, lang: str) -> dict[str, str]:
    """Pre-formatted, LaTeX-safe derived strings used by the report bodies."""
    d = derived
    decimal = _separators(lang)[1]

    def signed(value: float, decimals: int = 2) -> str:
        """Signed fixed-point number in the report's decimal convention."""
        return f"{value:+.{decimals}f}".replace(".", decimal)

    return {
        "retention_pct": fmt_number(d.retention_pct, lang, 2),
        "rows_in": fmt_number(d.rows_in, lang, 0),
        "rule_count": fmt_number(d.rule_count, lang, 0),
        "figure_count": fmt_number(d.figure_count, lang, 0),
        "hvfhv_share_pct": fmt_number(d.hvfhv_share_pct, lang, 1),
        "yellow_share_pct": fmt_number(d.yellow_share_pct, lang, 1),
        "take_rate_pct": fmt_number(d.hvfhv_take_rate, lang, 2),
        "yellow_hourly": fmt_number(d.yellow_hourly, lang, 2),
        "hvfhv_hourly": fmt_number(d.hvfhv_hourly, lang, 2),
        "yellow_premium_pct": fmt_number(d.yellow_premium_pct, lang, 1),
        "airport_hourly": fmt_number(d.airport_hourly, lang, 2),
        "street_hourly": fmt_number(d.street_hourly, lang, 2),
        "pareto_count": fmt_number(d.pareto_count, lang, 0),
        "pareto_share": fmt_number(d.pareto_share, lang, 1),
        "zone82_zone": latex_escape(d.zone82_zone),
        "zone82_trips": fmt_number(d.zone82_trips, lang, 0),
        "zone82_rank": fmt_number(d.zone82_rank, lang, 0),
        "deadhead_rho": signed(d.deadhead_rho),
        "deadhead_median": fmt_number(d.deadhead_median, lang, 1),
        "approach_p90": fmt_number(d.approach_p90, lang, 1),
        "deadhead_share_pct": fmt_number(d.deadhead_share, lang, 2),
        "utilisation_pct": fmt_number(d.utilisation, lang, 1),
        "utilisation_assumption": fmt_number(d.utilisation_assumption, lang, 2),
        "tlc_utilisation_pct": fmt_number(d.tlc_utilisation_pct, lang, 1),
        "hvfhv_peak_median": fmt_number(d.hvfhv_peak_median, lang, 0),
        "hvfhv_offpeak_median": fmt_number(d.hvfhv_offpeak_median, lang, 0),
        "yellow_peak_median": fmt_number(d.yellow_peak_median, lang, 0),
        "yellow_offpeak_median": fmt_number(d.yellow_offpeak_median, lang, 0),
        "hvfhv_peak_gap": fmt_number(abs(d.hvfhv_offpeak_median - d.hvfhv_peak_median), lang, 2),
        "markov_edges": fmt_number(d.markov_edges, lang, 0),
        "source_crs": latex_escape(d.source_crs),
        "top_zone_rate": fmt_number(d.top_zone_rate, lang, 2),
        "r1_gain": fmt_number(d.r1_gain, lang, 0),
        "ev_ice_gap": fmt_number(d.ev_ice_gap, lang, 2),
        "lease_gap_20": fmt_number(d.lease_gap_20, lang, 2),
        "lease_crossover": fmt_number(d.lease_crossover, lang, 0),
        "elasticity_beta": signed(d.elasticity_beta),
        "elasticity_se": fmt_number(d.elasticity_se, lang, 2),
        "elasticity_r2": fmt_number(d.elasticity_r2, lang, 4),
        "elasticity_n": fmt_number(d.elasticity_n, lang, 0),
        "elasticity_t": signed(d.elasticity_t),
        "elasticity_lo": signed(d.elasticity_lo),
        "elasticity_hi": signed(d.elasticity_hi),
        "take_gap": fmt_number(d.take_gap, lang, 2),
        "uber_take": fmt_number(d.uber_take, lang, 2),
        "lyft_take": fmt_number(d.lyft_take, lang, 2),
        "uber_trips": fmt_number(d.uber_trips, lang, 0),
        "lyft_trips": fmt_number(d.lyft_trips, lang, 0),
        "tlc_coverage_pct": fmt_number(d.tlc_coverage, lang, 2),
        "tlc_coverage_2025": fmt_number(d.tlc_coverage_2025, lang, 2),
        "tlc_coverage_amend": fmt_number(d.tlc_coverage_amend, lang, 2),
        "tlc_avg_pay": fmt_number(d.tlc_avg_pay, lang, 2),
        "tlc_avg_floor_2024": fmt_number(d.tlc_avg_floor, lang, 2),
        "tlc_drop": fmt_number(d.tlc_drop, lang, 1),
        "tlc_rate_min": fmt_number(0.70, lang, 2),
        "tlc_rate_mile": fmt_number(1.13, lang, 2),
        "neg_fare_rows": fmt_number(d.neg_fare_rows, lang, 0),
        "neg_fare_share": fmt_number(d.neg_fare_share, lang, 2),
        "zero_distance": fmt_number(d.zero_distance, lang, 0),
        "w_earnings": fmt_number(0.55, lang, 2),
        "w_tip": fmt_number(0.20, lang, 2),
        "w_demand": fmt_number(0.25, lang, 2),
        "hvfhv_tip_ratio": fmt_number(d.hvfhv_tip_ratio, lang, 1),
        "yellow_tip_ratio": fmt_number(d.yellow_tip_ratio, lang, 1),
        "min_trips": fmt_number(d.min_trips, lang, 0),
        "ewr_trips": fmt_number(d.ewr_trips, lang, 0),
        "zone_count": fmt_number(d.zone_count, lang, 0),
    }


def build_context(bundle: DataBundle, lang: str, now: datetime | None = None) -> dict[str, Any]:
    """Assemble the full Jinja2 context for one language."""
    derived = compute_derived(bundle)
    return {
        "meta": build_meta(bundle, lang, now),
        "S": bundle.snapshot,
        "A": bundle.audit,
        "V": build_values(derived, lang),
        "lang": lang,
        "t_sources": build_sources_table(bundle, lang),
        "t_waterfall": build_waterfall_table(bundle, lang),
        "t_service": build_service_table(bundle, lang),
        "t_platform": build_platform_table(bundle, lang),
        "t_zones": build_zone_table(bundle, lang),
        "t_vehicles": build_vehicle_table(bundle, lang),
        "t_tlc": build_tlc_table(bundle, lang),
        "t_paystats": build_paystats_table(bundle, lang),
        "t_marts": build_marts_table(bundle, lang),
        "t_rules": build_rules_table(bundle, lang),
        "t_assumptions": build_assumptions_table(bundle, lang),
        "t_nomenclature": build_nomenclature_table(bundle, lang),
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def make_environment(lang: str) -> jinja2.Environment:
    """Jinja2 environment with ``<< >>`` delimiters and the ``fmt`` filter family.

    The delimiters are deliberately not ``{{ }}``: LaTeX is made of braces and a
    single stray pair in a table would break the build in a way that is painful
    to diagnose.
    """
    environment = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        variable_start_string="<<",
        variable_end_string=">>",
        block_start_string="<%",
        block_end_string="%>",
        comment_start_string="<#",
        comment_end_string="#>",
        undefined=jinja2.StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )

    def _guard(function: Callable[..., str]) -> Callable[..., str]:
        """Wrap a formatter so a missing value never raises mid-render."""

        def wrapper(value: Any, *args: Any) -> str:
            return function(value, lang, *args)

        return wrapper

    environment.filters.update(
        {
            # The `fmt` family requested by the publishing spec.
            "esc": latex_escape,
            "int": _guard(fmt_number),
            "num": _guard(fmt_number),
            "num1": _guard(lambda v, lg: fmt_number(v, lg, 1)),
            "num2": _guard(lambda v, lg: fmt_number(v, lg, 2)),
            "num3": _guard(lambda v, lg: fmt_number(v, lg, 3)),
            "usd": _guard(lambda v, lg: fmt_usd(v, lg, 0)),
            "usd0": _guard(lambda v, lg: fmt_usd(v, lg, 0)),
            "usd2": _guard(lambda v, lg: fmt_usd(v, lg, 2)),
            "pct": _guard(lambda v, lg: fmt_pct(v, lg, 1)),
            "pct2": _guard(lambda v, lg: fmt_pct(v, lg, 2)),
            "pct3": _guard(lambda v, lg: fmt_pct(v, lg, 3)),
        }
    )
    return environment


def render_document(bundle: DataBundle, lang: str, now: datetime | None = None) -> tuple[Path, str]:
    """Render one report body and return its path plus the rendered source."""
    environment = make_environment(lang)
    template = environment.get_template(f"executive_report_{lang}.tex")
    context = build_context(bundle, lang, now)
    try:
        rendered = template.render(**context)
    except jinja2.UndefinedError as error:
        raise RuntimeError(
            f"Template executive_report_{lang}.tex references a variable the context does "
            f"not define: {error}. Add it to build_context() rather than editing the template."
        ) from error

    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    output_path = BUILD_DIR / f"executive_report_{lang}.tex"
    output_path.write_text(rendered, encoding="utf-8")
    # tectonic runs TeX with the input file's directory as its working directory,
    # so the shared preamble must sit next to the rendered body.
    shutil.copyfile(TEMPLATES_DIR / "preamble.tex", BUILD_DIR / "preamble.tex")
    return output_path, rendered


# ---------------------------------------------------------------------------
# Placeholder and reference checks
# ---------------------------------------------------------------------------


def find_placeholders(rendered: str) -> list[str]:
    """Return human-readable descriptions of every unresolved placeholder found."""
    problems: list[str] = []
    for pattern in PLACEHOLDER_PATTERNS:
        index = rendered.find(pattern)
        if index >= 0:
            line = rendered.count("\n", 0, index) + 1
            problems.append(f"literal {pattern!r} at line {line}")
    for word in PLACEHOLDER_WORDS:
        for match in re.finditer(rf"\b{re.escape(word)}\b", rendered):
            line = rendered.count("\n", 0, match.start()) + 1
            problems.append(f"word {word!r} at line {line}")
    return problems


def find_undefined_references(log_text: str) -> list[str]:
    """Return LaTeX warnings about undefined references or citations."""
    return [
        line.strip()
        for line in log_text.splitlines()
        if "Reference" in line and "undefined" in line
    ]


# ---------------------------------------------------------------------------
# Compilation and verification
# ---------------------------------------------------------------------------


def _tectonic_binary() -> str:
    """Locate tectonic, preferring the documented install path."""
    for candidate in TECTONIC_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    raise RuntimeError(
        "tectonic was not found. Install it or put it on PATH; the build refuses to fall "
        "back to a stale PDF."
    )


def compile_document(tex_path: Path, timeout_s: int = COMPILE_TIMEOUT_S) -> Path:
    """Compile one rendered body with tectonic and return the produced PDF path."""
    binary = _tectonic_binary()
    command = [
        binary,
        "-X",
        "compile",
        str(tex_path),
        "--keep-logs",
        "-o",
        str(BUILD_DIR),
    ]
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            cwd=str(REPO_ROOT),
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"tectonic exceeded {timeout_s}s on {tex_path.name}. The first run downloads the "
            "package bundle; re-run with a warm cache or raise --timeout."
        ) from error

    elapsed = time.monotonic() - started
    log_path = BUILD_DIR / f"{tex_path.stem}.log"
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""

    if completed.returncode != 0:
        tail = "\n".join(log_text.splitlines()[-45:]) or (completed.stderr or "")[-4000:]
        raise RuntimeError(
            f"tectonic failed (exit {completed.returncode}) after {elapsed:.1f}s on "
            f"{tex_path.name}.\n--- log tail ---\n{tail}\n--- end log ---"
        )

    undefined = find_undefined_references(log_text)
    if undefined:
        raise RuntimeError(
            "LaTeX reported undefined references; the PDF would print '??':\n  "
            + "\n  ".join(undefined[:10])
        )

    pdf_path = BUILD_DIR / f"{tex_path.stem}.pdf"
    if not pdf_path.exists():
        raise RuntimeError(f"tectonic reported success but produced no PDF at {pdf_path}")
    print(f"  compiled {tex_path.name} in {elapsed:.1f}s -> {pdf_path.name}")
    return pdf_path


def verify_pdf(pdf_path: Path, lang: str, expected_trips: int) -> dict[str, Any]:
    """Check the PDF is real, long enough and actually contains the KPI figures."""
    size = pdf_path.stat().st_size
    if size < MIN_PDF_BYTES:
        raise RuntimeError(f"{pdf_path.name} is only {size / 1024:.1f} KB; expected > 60 KB")
    with pdf_path.open("rb") as handle:
        if handle.read(5) != b"%PDF-":
            raise RuntimeError(f"{pdf_path.name} does not start with the %PDF- magic bytes")

    try:
        import pypdf

        reader = pypdf.PdfReader(str(pdf_path))
        pages = len(reader.pages)
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
    except ImportError as error:  # pragma: no cover - pypdf is installed
        raise RuntimeError("pypdf is required to verify the PDF output") from error

    if pages < MIN_PAGES:
        raise RuntimeError(f"{pdf_path.name} has {pages} pages; the report requires at least {MIN_PAGES}")

    # The expected string comes from the loaded snapshot, never from a constant:
    # the marts are rebuilt by the pipeline and the count moves with them.
    flat = re.sub(r"\s+", "", text)
    expected = f"{int(expected_trips):,}" if lang == "en" else f"{int(expected_trips):,}".replace(",", ".")
    if expected not in flat:
        raise RuntimeError(
            f"{pdf_path.name}: the total-trips figure {expected} was not found in the extracted "
            "text. The PDF may be stale or the KPI block may have failed to render."
        )

    # "Page x of y" must agree with the real page count; a stale LastPage label
    # is exactly the kind of quiet lie this engine exists to prevent.
    footer = re.findall(r"Page\s+(\d+)\s+of\s+(\d+)", text)
    if not footer:
        raise RuntimeError(f"{pdf_path.name}: no 'Page x of y' footer found in the extracted text")
    totals = {int(total) for _, total in footer}
    if totals != {pages}:
        raise RuntimeError(
            f"{pdf_path.name}: footer reports {sorted(totals)} total page(s) but the PDF has "
            f"{pages}. The LastPage label is stale."
        )

    # The figures must speak the report's language: a Spanish edition carrying
    # the English suptitle is the defect this check exists to catch.
    markers = {
        "en": ("Where a driver's hour is worth most", "Two platforms, one metered incumbent"),
        "es": ("Dónde vale más la hora de un conductor", "Dos plataformas, un taxímetro"),
    }
    foreign = {
        "en": ("Dónde vale más la hora de un conductor",),
        "es": ("Where a driver's hour is worth most", "Two platforms, one metered incumbent"),
    }
    for marker in markers[lang]:
        if re.sub(r"\s+", "", marker) not in flat:
            raise RuntimeError(
                f"{pdf_path.name}: expected the {lang.upper()} figure title {marker!r} in the "
                "extracted text; the localised figure set is missing or stale."
            )
    for marker in foreign[lang]:
        if re.sub(r"\s+", "", marker) in flat:
            raise RuntimeError(
                f"{pdf_path.name}: found the foreign figure title {marker!r}; the wrong figure "
                "set was embedded."
            )
    return {
        "pages": pages,
        "size_bytes": size,
        "text_chars": len(text),
        "footer_total": sorted(totals)[0],
    }
    return {"pages": pages, "size_bytes": size, "text_chars": len(text)}


def make_pdf_verification_report(pdf_path: Path, lang: str, info: dict[str, Any]) -> str:
    """Return a one-line human summary of the PDF verification."""
    return (
        f"  verified {pdf_path.name}: {info['pages']} pages, "
        f"{info['size_bytes'] / 1024:.0f} KB, {info['text_chars']:,} characters of text, "
        f"KPI string present"
    )


# ---------------------------------------------------------------------------
# Orchestration / CLI
# ---------------------------------------------------------------------------


def build_language(
    bundle: DataBundle,
    lang: str,
    *,
    skip_charts: bool,
    keep_build: bool,
    now: datetime | None = None,
) -> Path:
    """Render, compile, verify and publish one language."""
    if not skip_charts:
        generate_charts.build_all_figures(bundle, lang)

    # A language edition must have its own figure set on disk; silently falling
    # back to the English assets is the defect this build is meant to prevent.
    figure_dir = ASSETS_DIR if lang == "en" else ASSETS_DIR / lang
    missing = [name for name in generate_charts.FIGURE_NAMES
               if not (figure_dir / f"{name}.pdf").exists()]
    if missing:
        raise RuntimeError(
            f"{len(missing)} figure(s) missing from {figure_dir}: {missing[:3]}. "
            f"Run `python -m reports.generate_charts --lang {lang}` first."
        )

    print(f"[{lang}] rendering LaTeX body")
    tex_path, rendered = render_document(bundle, lang, now)

    problems = find_placeholders(rendered)
    if problems:
        raise RuntimeError(
            f"{tex_path.name} contains unresolved placeholders: " + "; ".join(problems[:10])
        )

    pdf_path = compile_document(tex_path)
    info = verify_pdf(pdf_path, lang, int(bundle.snapshot["total_trips"]))
    print(make_pdf_verification_report(pdf_path, lang, info))

    destination = OUTPUT_PDF[lang]
    shutil.copyfile(pdf_path, destination)
    print(f"  published {destination.relative_to(REPO_ROOT)}")

    if not keep_build:
        for suffix in (".aux", ".out", ".toc"):
            auxiliary = BUILD_DIR / f"{tex_path.stem}{suffix}"
            if auxiliary.exists():
                auxiliary.unlink()
    return destination


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI."""
    parser = argparse.ArgumentParser(
        prog="python -m reports.generate_report",
        description="Render and compile the bilingual NYC TLC executive report.",
    )
    parser.add_argument("--lang", choices=["en", "es", "both"], default="both",
                        help="Which language(s) to build (default: both).")
    parser.add_argument("--charts-only", action="store_true",
                        help="Regenerate the twelve figures and stop.")
    parser.add_argument("--skip-charts", action="store_true",
                        help="Reuse the existing figures under reports/assets.")
    parser.add_argument("--keep-build", action="store_true",
                        help="Keep every auxiliary LaTeX file in latex_templates/build.")
    parser.add_argument("--skip-wait", action="store_true",
                        help="Do not block waiting for fresh marts (used for cached rebuilds).")
    parser.add_argument("--timeout", type=int, default=COMPILE_TIMEOUT_S,
                        help="Per-document tectonic timeout in seconds (default: 900).")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point: returns a process exit code."""
    # The Windows console defaults to cp1252, which cannot encode the arrows and
    # middle dots used in the progress log; force UTF-8 with lossy fallback.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = parse_args(argv)
    print(f"NYC TLC executive report — engine {__version__}")

    if args.charts_only:
        cs.apply_style()
        bundle = load_bundle(wait=not args.skip_wait)
        for lang in (["en", "es"] if args.lang == "both" else [args.lang]):
            generate_charts.build_all_figures(bundle, lang)
        return 0

    bundle = load_bundle(wait=not args.skip_wait)
    print(
        f"marts: {len(bundle.marts)} files · run {bundle.status.manifest_run_id or 'n/a'} · "
        f"window {bundle.window_label} · retention "
        f"{float(bundle.audit['cleaning']['retention_rate']) * 100:.2f}%"
    )

    languages = ["en", "es"] if args.lang == "both" else [args.lang]
    started = time.monotonic()
    # Each edition carries its own figure set: English in assets/, Spanish in assets/es/.
    if not args.skip_charts:
        for figure_lang in languages:
            generate_charts.build_all_figures(bundle, figure_lang)
    for lang in languages:
        build_language(
            bundle,
            lang,
            skip_charts=True,
            keep_build=args.keep_build,
            now=datetime.now(),
        )
    print(f"\nDone in {time.monotonic() - started:.1f}s. Outputs:")
    for lang in languages:
        path = OUTPUT_PDF[lang]
        print(f"  {path.relative_to(REPO_ROOT)}  ({path.stat().st_size / 1024:.0f} KB)")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())

