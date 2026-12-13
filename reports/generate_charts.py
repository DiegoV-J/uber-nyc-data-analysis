"""Render the twelve publication-grade figures of the executive report.

Every figure is written twice: a vector ``.pdf`` (the primary artefact consumed
by LaTeX ``\\includegraphics``) and a 300 dpi ``.png`` (for review, README and
slide reuse).

Design contract
---------------
* Real data only.  Each function reads a specific mart, the KPI snapshot, the
  data-quality audit or the TLC GeoJSON lookups -- no synthetic arrays, no
  hard-coded business numbers (the single exception is fig12's *historical*
  synthetic benchmark, which is labelled as such on the panel and in the caption).
* Title, subtitle with the data window, and a source footnote on every figure.
* The choropleth is drawn from the raw WGS84 GeoJSON coordinates with
  matplotlib patches: geopandas is neither required nor used.

Run directly with ``python -m reports.generate_charts``.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import matplotlib

matplotlib.use("Agg")  # headless: the report is built in CI and over SSH

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.collections import LineCollection, PatchCollection
from matplotlib.colors import Normalize
from matplotlib.patches import Patch, Polygon as MplPolygon
from matplotlib.ticker import FuncFormatter, LogLocator, NullFormatter

from reports import chart_style as cs
from reports._wait import MartsStatus, wait_for_fresh_marts

__all__ = ["build_all_figures", "load_bundle", "ASSETS_DIR", "FIGURE_NAMES"]

REPO_ROOT: Path = Path(__file__).resolve().parents[1]
PROCESSED_DIR: Path = REPO_ROOT / "data" / "processed"
MARTS_DIR: Path = PROCESSED_DIR / "marts"
LOOKUP_DIR: Path = REPO_ROOT / "data" / "lookup_tables"
ASSETS_DIR: Path = Path(__file__).resolve().parent / "assets"

DAY_ORDER: tuple[str, ...] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)

#: Canonical figure dimensions in inches.  6.8 in is just wider than the 166 mm
#: text block, so LaTeX scales by ~0.96 and the 9 pt labels stay legible.
FIGSIZE: tuple[float, float] = (6.8, 4.0)

FIGURE_NAMES: tuple[str, ...] = (
    "fig01_zone_choropleth",
    "fig02_pay_violin",
    "fig03_heatmap_hour_dow",
    "fig04_take_rate_surface",
    "fig05_weather_elasticity",
    "fig06_pareto_zones",
    "fig07_platform_bars",
    "fig08_vehicle_economics",
    "fig09_deadhead_vs_demand",
    "fig10_daily_demand",
    "fig11_retention_waterfall",
    "fig12_before_after_bias",
)

# ---------------------------------------------------------------------------
# Localisation
# ---------------------------------------------------------------------------
# Every user-visible string in every figure lives in this table.  Technical
# tokens that are the same in both languages (HVFHV, USD, mph, min, %, file
# paths, EPSG codes) are deliberately *not* translated: a translated file path
# would not resolve, and a translated unit is a defect, not a courtesy.

STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "source": "Source",
        "src_platform": "the take rate is undefined for metered fares (no platform gross booking)",
        "src_deadhead": "expected deadhead = median (pickup − request) minutes",
        "src_unit": "unit-economics model on real deadhead-aware earnings · "
        "marts/unit_economics.csv · crossovers computed from the mart's own fixed and "
        "variable costs",
        "src_bias": "left panel — previous README ranking on a 487,516-row synthetic dataset "
        "(documented for provenance, not evidence); right panel — marts/zone_scores.csv. "
        "The two panels use different units and are not comparable in magnitude.",
        "src_waterfall": "rules applied in waterfall order",
        "src_hourly": "trip-level hourly equivalents",
        "src_weather": "Open-Meteo ERA5 precipitation",
        "src_regression": "the input to the weather regression",
        # fig01
        "f01_title": "Where a driver's hour is worth most",
        "f01_sub": "{window}  ·  {zones} TLC zones scored across {polys} polygons "
        "(source CRS {crs} → WGS84)",
        "f01_left": "Earnings per working hour",
        "f01_right": "Deadhead to the next hail",
        "f01_cb_left": "USD per hour (5th–95th pct. colour clip)",
        "f01_cb_right": "minutes (median HVFHV approach time)",
        "f01_x": "Longitude",
        "f01_y": "Latitude",
        "f01_note": "Top 5 rank-eligible zones by composite score (the same ranking as Table 2): ",
        # fig02
        "f02_title": "The pay distribution is not one market — it is four",
        "f02_sub": "{window}  ·  density reconstructed from 5-USD histogram bins; "
        "display truncated at USD 150/h",
        "f02_x": "Service and peak regime",
        "f02_y": "Implied hourly driver income (USD/h)",
        "f02_hvfhv": "HVFHV (Uber, Lyft, Via, Juno)",
        "f02_yellow": "Yellow medallion",
        "f02_median": "median ${value}",
        "f02_off": "Off-peak",
        "f02_peak": "Peak",
        # fig03
        "f03_title": "When the city moves fast, and when it pays",
        "f03_sub": "{window}  ·  168 day-of-week × hour cells  ·  {trips} trips  "
        "·  colour scale 2nd–98th pct.",
        "f03_speed": "Average speed",
        "f03_income": "Implied hourly income",
        "f03_mph": "mph",
        "f03_usd": "USD per hour",
        "f03_x": "Hour of day (0 = midnight)",
        "f03_y": "Pickup day",
        # fig04
        "f04_title": "Every point of take rate is paid for in net income",
        "f04_sub": "{window}  ·  deterministic grid: {tx} take rates × {uy} utilisation "
        "levels  ·  net USD {low}–{high} per hour",
        "f04_x": "Platform take rate (%)",
        "f04_y": "Driver utilisation (%)",
        "f04_cb": "Net hourly income (USD/h)",
        "f04_annot": "Observed take rate × modelled utilisation\nτ = {take}%,  u = {util}% "
        "(assumption)",
        "f04_note": "Utilisation here is the modelled assumption ({assumption}), not a "
        "measurement: the public files expose approach and occupied time only, so true idle "
        "time — cruising, rank waiting, repositioning — is unobserved and total deadhead is "
        "strictly larger than the measured approach-time share.",
        # fig05
        "f05_title": "Rain does not move demand in a way this sample can resolve",
        "f05_sub": "{window}  ·  168 hour-of-week fixed effects  ·  {n} hourly observations",
        "f05_a_title": "Raw signal: rain hours look like dry hours",
        "f05_a_x": "Hourly precipitation (mm/h)",
        "f05_a_y": "Trips per hour (log scale)",
        "f05_b_title": "Within signal: no resolvable slope",
        "f05_b_x": "Precipitation, hour-of-week demeaned (mm/h)",
        "f05_b_y": "log trips, hour-of-week demeaned",
        "f05_bin": "Binned mean, 95% CI",
        "f05_slope": "Within slope {beta}%/mm",
        "f05_annot": "β = {beta}% per mm/h\nSE = {se} pp   ·   t = {t}\nwithin R² = {r2}   "
        "·   n = {n}",
        "f05_note": "Left panel's log axis is trimmed at 100 trips/h so the stray partial "
        "hours stay readable; the right panel bins the raw within-transformed data and the "
        "interval is each bin's 95% CI.",
        "f05_published": "published mart value: {beta}%/mm, SE {se}, r² {r2}",
        # fig06
        "f06_title": "Revenue is concentrated, but not by the textbook 80/20",
        "f06_sub": "{window}  ·  {zones} zones  ·  the top 3 capture {share}% of driver pay",
        "f06_x": "Cumulative share of zones, ranked by revenue (%)",
        "f06_y": "Cumulative share of driver pay (%)",
        "f06_curve": "Cumulative share of driver pay",
        "f06_equal": "Perfect equality",
        "f06_annot": "80% of driver pay comes from\n{count} of {zones} zones ({share}%)",
        # fig07
        "f07_title": "Two platforms, one metered incumbent, three economics",
        "f07_sub": "{window}  ·  {trips} trips across {n} platforms",
        "f07_pay": "Total driver pay",
        "f07_take": "Take rate (HVFHV only)",
        "f07_hour": "Implied hourly income",
        "f07_x_pay": "Driver pay (USD bn)",
        "f07_x_take": "Effective take rate (%)",
        "f07_x_hour": "Implied hourly (USD/h)",
        "f07_na": "n/a — metered fare",
        # fig08
        "f08_title": "Ownership beats renting only above roughly 50 hours a week",
        "f08_sub": "{window}  ·  gross USD {gross}/h, {miles} miles per working hour, "
        "50 working weeks",
        "f08_bars": "Net hourly income by vehicle",
        "f08_lines": "Break-even between ownership models",
        "f08_x": "Weekly hours worked",
        "f08_y": "Net hourly income (USD/h)",
        "f08_cross": "lease overtakes {left}\nat {hours} h/week",
        # fig09
        "f09_title": "Demand density is the strongest deadhead lever",
        "f09_sub": "{window}  ·  HVFHV measured approach time, {zones} zones",
        "f09_x": "Pickups per hour in the zone (log scale)",
        "f09_y": "Expected deadhead to the next hail (minutes)",
        "f09_median": "citywide median {value} min",
        "f09_box": "Spearman ρ = {rho}\n{zones} zones · bubble = annual trips",
        # fig10
        "f10_title": "Demand tracks the calendar, not the rain",
        "f10_sub": "{window}  ·  {days} days in {months}  ·  {wet} days with precipitation",
        "f10_precip": "Precipitation (mm/day)",
        "f10_daily": "Daily trips",
        "f10_mean": "7-day mean",
        "f10_y": "Precipitation (mm per day)",
        "f10_y2": "Trips per day",
        "f10_x": "2025 — only January, April, July and October are ingested",
        "f10_note": "Each contiguous block is plotted separately; the gaps are months that "
        "were never ingested, and the handful of stray partial days outside them is excluded.",
        # fig11
        "f11_title": "The pipeline rejects 1.4% of rows — and documents every one",
        "f11_sub": "Ingest window {start} to {end}  ·  {rules} active rejection rules",
        "f11_x": "Rows rejected (log scale)",
        "f11_note": "Retained {retained} of {total} rows  ·  retention rate {rate}%  ·  "
        "contract {status}",
        # fig12
        "f12_title": "What the synthetic era got wrong",
        "f12_sub": "Left: retired synthetic ranking (previous README) · Right: real TLC "
        "trips, {window}",
        "f12_left": "PREVIOUS SYNTHETIC ARTEFACT — not TLC data",
        "f12_right": "REAL TLC DATA — top 3 zones by trips",
        "f12_x_left": "Composite score (synthetic scale)",
        "f12_x_right": "Share of all real trips (%)",
        "f12_note_left": "487,516 generated trips. The old README ranked zone 82 third.",
        "f12_note_right": "Zone 82 is real: {zone}, {borough}\n{trips:,} trips, composite "
        "rank {rank}.",
        "f12_trips": "{n} trips",
        "f12_mtrips": "{n}M trips",
    },
    "es": {
        "source": "Fuente",
        "src_platform": "la comisión no está definida para la tarifa metrada "
        "(no hay reserva bruta de plataforma)",
        "src_deadhead": "tiempo muerto esperado = mediana (recogida − solicitud) en minutos",
        "src_unit": "modelo de economía unitaria sobre ingresos reales ajustados por tiempo "
        "muerto · marts/unit_economics.csv · cruces calculados con los costes fijos y "
        "variables del propio mart",
        "src_bias": "panel izquierdo — ranking del README anterior sobre un conjunto "
        "sintético de 487.516 filas (documentado por procedencia, no como evidencia); panel "
        "derecho — marts/zone_scores.csv. Los dos paneles usan unidades distintas y no son "
        "comparables en magnitud.",
        "src_waterfall": "reglas aplicadas en orden de embudo",
        "src_hourly": "equivalentes horarios por viaje",
        "src_weather": "precipitación Open-Meteo ERA5",
        "src_regression": "insumo de la regresión meteorológica",
        # fig01
        "f01_title": "Dónde vale más la hora de un conductor",
        "f01_sub": "{window}  ·  {zones} zonas TLC puntuadas sobre {polys} polígonos "
        "(CRS de origen {crs} → WGS84)",
        "f01_left": "Ingreso por hora trabajada",
        "f01_right": "Tiempo muerto esperado",
        "f01_cb_left": "USD por hora (escala recortada a los percentiles 5–95)",
        "f01_cb_right": "minutos (mediana del tiempo de aproximación HVFHV)",
        "f01_x": "Longitud",
        "f01_y": "Latitud",
        "f01_note": "Cinco mejores zonas elegibles por puntuación compuesta (el mismo ranking "
        "del Cuadro 2): ",
        # fig02
        "f02_title": "La distribución de pago no es un mercado: son cuatro",
        "f02_sub": "{window}  ·  densidad reconstruida a partir de intervalos de 5 USD; "
        "visualización truncada en 150 USD/h",
        "f02_x": "Servicio y régimen de demanda",
        "f02_y": "Ingreso horario implícito del conductor (USD/h)",
        "f02_hvfhv": "HVFHV (Uber, Lyft, Via, Juno)",
        "f02_yellow": "Taxímetro amarillo",
        "f02_median": "mediana {value} USD",
        "f02_off": "Valle",
        "f02_peak": "Punta",
        # fig03
        "f03_title": "Cuándo se mueve rápido la ciudad y cuándo paga",
        "f03_sub": "{window}  ·  168 celdas de día × hora  ·  {trips} viajes  ·  escala de "
        "color percentiles 2–98",
        "f03_speed": "Velocidad media",
        "f03_income": "Ingreso horario implícito",
        "f03_mph": "mph",
        "f03_usd": "USD por hora",
        "f03_x": "Hora del día (0 = medianoche)",
        "f03_y": "Día de recogida",
        # fig04
        "f04_title": "Cada punto de comisión se paga en el ingreso neto",
        "f04_sub": "{window}  ·  malla determinista: {tx} comisiones × {uy} niveles de "
        "utilización  ·  neto {low}–{high} USD por hora",
        "f04_x": "Comisión de la plataforma (%)",
        "f04_y": "Utilización del conductor (%)",
        "f04_cb": "Ingreso neto por hora (USD/h)",
        "f04_annot": "Comisión observada × utilización modelada\nτ = {take}%,  u = {util}% "
        "(hipótesis)",
        "f04_note": "La utilización es aquí la hipótesis de modelado ({assumption}), no una "
        "medición: los ficheros públicos solo exponen el tiempo de aproximación y el tiempo "
        "ocupado, de modo que el tiempo improductivo real —circulación, espera en paradas, "
        "reposicionamiento— no se observa y el tiempo muerto total es estrictamente mayor "
        "que la proporción medida.",
        # fig05
        "f05_title": "La lluvia no mueve la demanda de un modo que esta muestra pueda resolver",
        "f05_sub": "{window}  ·  168 efectos fijos de hora de la semana  ·  {n} observaciones "
        "horarias",
        "f05_a_title": "Señal bruta: las horas de lluvia parecen horas secas",
        "f05_a_x": "Precipitación horaria (mm/h)",
        "f05_a_y": "Viajes por hora (escala logarítmica)",
        "f05_b_title": "Señal intra: ninguna pendiente resoluble",
        "f05_b_x": "Precipitación, desviada de la hora de la semana (mm/h)",
        "f05_b_y": "log de viajes, desviado de la hora de la semana",
        "f05_bin": "Media por intervalo, IC 95%",
        "f05_slope": "Pendiente intra {beta}%/mm",
        "f05_annot": "β = {beta}% por mm/h\nEE = {se} pp   ·   t = {t}\nR² intra = {r2}   "
        "·   n = {n}",
        "f05_note": "El eje logarítmico del panel izquierdo se recorta en 100 viajes/h para "
        "que las horas parciales sigan siendo legibles; el panel derecho agrupa los datos "
        "transformados y el intervalo es el IC del 95% de cada intervalo.",
        "f05_published": "valor publicado en el mart: {beta}%/mm, EE {se}, r² {r2}",
        # fig06
        "f06_title": "El ingreso está concentrado, pero no según el 80/20 de manual",
        "f06_sub": "{window}  ·  {zones} zonas  ·  las tres primeras capturan el {share}% "
        "del pago al conductor",
        "f06_x": "Proporción acumulada de zonas, ordenadas por ingreso (%)",
        "f06_y": "Proporción acumulada del pago al conductor (%)",
        "f06_curve": "Proporción acumulada del pago al conductor",
        "f06_equal": "Igualdad perfecta",
        "f06_annot": "El 80% del pago procede de\n{count} de {zones} zonas ({share}%)",
        # fig07
        "f07_title": "Dos plataformas, un taxímetro y tres economías",
        "f07_sub": "{window}  ·  {trips} viajes en {n} plataformas",
        "f07_pay": "Pago total al conductor",
        "f07_take": "Comisión (solo HVFHV)",
        "f07_hour": "Ingreso horario implícito",
        "f07_x_pay": "Pago al conductor (miles de millones USD)",
        "f07_x_take": "Comisión efectiva (%)",
        "f07_x_hour": "Horario implícito (USD/h)",
        "f07_na": "n/a — tarifa metrada",
        # fig08
        "f08_title": "Ser propietario solo supera al alquiler por encima de unas 50 horas "
        "semanales",
        "f08_sub": "{window}  ·  bruto {gross} USD/h, {miles} millas por hora trabajada, "
        "50 semanas laborables",
        "f08_bars": "Ingreso neto por hora según vehículo",
        "f08_lines": "Punto de equilibrio entre modelos de propiedad",
        "f08_x": "Horas trabajadas por semana",
        "f08_y": "Ingreso neto por hora (USD/h)",
        "f08_cross": "el alquiler supera a {left}\na las {hours} h/semana",
        # fig09
        "f09_title": "La densidad de demanda es la palanca más fuerte del tiempo muerto",
        "f09_sub": "{window}  ·  tiempo de aproximación HVFHV medido, {zones} zonas",
        "f09_x": "Recogidas por hora en la zona (escala logarítmica)",
        "f09_y": "Tiempo muerto esperado hasta la próxima recogida (minutos)",
        "f09_median": "mediana de la ciudad {value} min",
        "f09_box": "Spearman ρ = {rho}\n{zones} zonas · burbuja = viajes anuales",
        # fig10
        "f10_title": "La demanda sigue el calendario, no la lluvia",
        "f10_sub": "{window}  ·  {days} días en {months}  ·  {wet} días con precipitación",
        "f10_precip": "Precipitación (mm/día)",
        "f10_daily": "Viajes diarios",
        "f10_mean": "Media de 7 días",
        "f10_y": "Precipitación (mm por día)",
        "f10_y2": "Viajes por día",
        "f10_x": "2025 — solo se ingieren enero, abril, julio y octubre",
        "f10_note": "Cada bloque contiguo se dibuja por separado; los huecos son meses que "
        "nunca se ingirieron y los escasos días parciales sueltos quedan excluidos.",
        # fig11
        "f11_title": "El pipeline rechaza el 1,4% de las filas y documenta cada una",
        "f11_sub": "Ventana de ingesta {start} a {end}  ·  {rules} reglas de rechazo activas",
        "f11_x": "Filas rechazadas (escala logarítmica)",
        "f11_note": "Retenidas {retained} de {total} filas  ·  tasa de retención {rate}%  ·  "
        "contrato {status}",
        # fig12
        "f12_title": "En qué se equivocó la era sintética",
        "f12_sub": "Izquierda: ranking sintético retirado (README anterior) · Derecha: viajes "
        "TLC reales, {window}",
        "f12_left": "ARTEFACTO SINTÉTICO PREVIO — no son datos TLC",
        "f12_right": "DATOS TLC REALES — tres zonas con más viajes",
        "f12_x_left": "Puntuación compuesta (escala sintética)",
        "f12_x_right": "Proporción de todos los viajes reales (%)",
        "f12_note_left": "487.516 viajes generados. El README anterior situaba la zona 82 "
        "en tercer lugar.",
        "f12_note_right": "La zona 82 es real: {zone}, {borough}\n{trips:,} viajes, puesto "
        "{rank} por puntuación compuesta.",
        "f12_trips": "{n} viajes",
        "f12_mtrips": "{n} M de viajes",
    },
}

#: Month and weekday labels used by the daily series and the heatmap.
MONTHS: dict[str, tuple[str, ...]] = {
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "es": ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"),
}
MONTH_NAMES: dict[str, str] = {
    "en": "Jan, Apr, Jul, Oct",
    "es": "ene, abr, jul, oct",
}
DAYS: dict[str, tuple[str, ...]] = {
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    "es": ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"),
}

#: Cleaning-waterfall rule labels, which arrive from the audit in snake_case.
REASONS: dict[str, dict[str, str]] = {
    "negative fare": {"en": "negative fare", "es": "tarifa negativa"},
    "nonpositive duration": {"en": "nonpositive duration", "es": "duración no positiva"},
    "duration below 1 min": {"en": "duration below 1 min", "es": "duración menor de 1 min"},
    "speed below 0.5 mph": {"en": "speed below 0.5 mph", "es": "velocidad menor de 0,5 mph"},
    "zero distance long trip": {"en": "zero distance long trip", "es": "viaje largo sin distancia"},
    "duration above 180 min": {"en": "duration above 180 min", "es": "duración mayor de 180 min"},
    "speed above 80 mph": {"en": "speed above 80 mph", "es": "velocidad mayor de 80 mph"},
    "distance above 150 miles": {"en": "distance above 150 miles", "es": "distancia mayor de 150 millas"},
    "fare above ceiling": {"en": "fare above ceiling", "es": "tarifa por encima del techo"},
    "timestamp outside window": {"en": "timestamp outside window", "es": "marca fuera de ventana"},
}

#: Active language for the current render.  Set by :func:`set_language`.
LANG: str = "en"
L: dict[str, str] = STRINGS["en"]

#: Output directory for the current render; ``assets/`` (EN) or ``assets/es/``.
OUTDIR: Path = Path(__file__).resolve().parent / "assets"


def set_language(lang: str) -> None:
    """Select the figure language and the matching output directory."""
    global LANG, L, OUTDIR
    if lang not in STRINGS:
        raise ValueError(f"Unsupported figure language {lang!r}; expected one of {sorted(STRINGS)}")
    LANG = lang
    L = STRINGS[lang]
    OUTDIR = ASSETS_DIR if lang == "en" else ASSETS_DIR / "es"


def _reason_label(reason: str, lang: str | None = None) -> str:
    """Translate a cleaning-waterfall rule name, falling back to the raw key."""
    key = reason.replace("_", " ").strip().lower()
    entry = REASONS.get(key)
    if entry is None:
        return reason.replace("_", " ")
    return entry[lang or LANG]


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DataBundle:
    """Everything the figures need, loaded once and shared across panels."""

    marts: dict[str, pd.DataFrame]
    snapshot: dict[str, Any]
    audit: dict[str, Any]
    manifest: dict[str, Any]
    elasticity: dict[str, Any]
    zones_geo: dict[str, Any]
    boroughs_geo: dict[str, Any]
    centroids: pd.DataFrame
    status: MartsStatus

    @property
    def window_label(self) -> str:
        """Calendar window of the real trips, derived from ``daily_demand``."""
        daily = self.marts["daily_demand"]
        dates = pd.to_datetime(daily["date_key"], errors="coerce")
        in_window = dates[dates >= pd.Timestamp("2025-01-01")]
        if in_window.empty:
            return "n/a"
        return f"{in_window.min():%Y-%m-%d} to {in_window.max():%Y-%m-%d}"

    @property
    def source_stub(self) -> str:
        """Common half-sentence for the source footnote, in the active language."""
        trips = int(self.snapshot["total_trips"])
        if LANG == "es":
            return (
                f"Registros de viaje de la NYC TLC (amarillo + HVFHV), "
                f"{self.window_label} ({trips:,} viajes)"
            )
        return f"NYC TLC Yellow + HVFHV trip records, {self.window_label} ({trips:,} trips)"


def _read_json(path: Path) -> dict[str, Any]:
    """Read a JSON document, returning ``{}`` when the pipeline has not written it."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_bundle(wait: bool = True) -> DataBundle:
    """Load every mart plus the lookups and the freshness gate.

    The freshness gate runs first: if ``is_nyc_zone`` is absent, the marts are
    stale by definition and every figure would be wrong.
    """
    status = wait_for_fresh_marts() if wait else _probe_status()
    marts: dict[str, pd.DataFrame] = {}
    for path in sorted(MARTS_DIR.glob("*.csv")):
        marts[path.stem] = pd.read_csv(path)
    # The hourly weather series is published as Parquet; the report needs its
    # length for the source table, so load it into the same bundle.
    weather_path = MARTS_DIR / "weather_hourly.parquet"
    if weather_path.exists():
        marts["weather_hourly"] = pd.read_parquet(weather_path)

    required = {"zone_scores", "daily_demand", "city_hourly_demand", "pay_distribution", "pay_stats"}
    missing = required.difference(marts)
    if missing:
        raise FileNotFoundError(f"Missing required marts: {sorted(missing)}")

    return DataBundle(
        marts=marts,
        snapshot=_read_json(PROCESSED_DIR / "kpi_snapshot.json"),
        audit=_read_json(PROCESSED_DIR / "data_quality_audit.json"),
        manifest=_read_json(MARTS_DIR / "marts_manifest.json"),
        elasticity=_read_json(MARTS_DIR / "weather_impact.json"),
        zones_geo=_read_json(LOOKUP_DIR / "taxi_zones.geojson"),
        boroughs_geo=_read_json(LOOKUP_DIR / "taxi_boroughs.geojson"),
        centroids=pd.read_csv(LOOKUP_DIR / "taxi_zone_centroids.csv"),
        status=status,
    )


def _probe_status() -> MartsStatus:
    """Build a status record without waiting (used by ``--skip-wait`` runs)."""
    from reports._wait import ZONE_SCORES_PATH, _read_header  # local import: internal helper

    stat = ZONE_SCORES_PATH.stat()
    with ZONE_SCORES_PATH.open("r", encoding="utf-8") as handle:
        rows = max(sum(1 for _ in handle) - 1, 0)
    return MartsStatus(
        zone_scores_path=ZONE_SCORES_PATH,
        header=_read_header(ZONE_SCORES_PATH),
        rows=rows,
        size_bytes=stat.st_size,
        modified_at=stat.st_mtime,
        manifest_run_id=None,
        pipeline_version=None,
        attempts=1,
        waited_s=0.0,
    )


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _serialize(fig: plt.Figure, name: str) -> Path:
    """Write both artefacts to the active language directory; return the PDF."""
    pdf_path, _ = cs.save_figure(fig, name, OUTDIR)
    return pdf_path


def _style_axis(ax: plt.Axes, *, grid_axis: str = "y") -> None:
    """Re-apply the grid direction after a panel-specific override."""
    ax.grid(True, axis=grid_axis, color=cs.GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def _degree_formatter(hemisphere: str, decimals: int = 2) -> Callable[[float, int], str]:
    """Tick formatter for lon/lat axes, e.g. ``74.02°W``."""

    def _fmt(value: float, _pos: int = 0) -> str:
        return f"{abs(value):.{decimals}f}\N{DEGREE SIGN}{hemisphere}"

    return _fmt


def _pickup_formatter(value: float, _pos: int = 0) -> str:
    """Log-axis tick formatter that keeps sub-1 pickups readable (0.03 → 0.03)."""
    if value >= 10:
        return f"{value:,.0f}"
    if value >= 1:
        return f"{value:.0f}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _month_formatter(value: float, _pos: int = 0) -> str:
    """Month abbreviation in the active language (matplotlib gives no locale here)."""
    date = mdates.num2date(value)
    return MONTHS[LANG][date.month - 1]


def _short_zone_name(name: str) -> str:
    """Compact zone label for figure keys (the full name is in the mart)."""
    return (
        name.replace(" Airport", "")
        .replace("Flushing Meadows-Corona Park", "Flushing Meadows")
        .replace("Randalls Island", "Randalls Is.")
    )


def _rings(geometry: dict[str, Any]) -> list[np.ndarray]:
    """Flatten a GeoJSON Polygon/MultiPolygon into a list of coordinate rings."""
    gtype = geometry.get("type")
    coords = geometry.get("coordinates") or []
    rings: list[np.ndarray] = []
    if gtype == "Polygon":
        rings.extend(np.asarray(ring, dtype=float) for ring in coords if len(ring) >= 3)
    elif gtype == "MultiPolygon":
        for polygon in coords:
            rings.extend(np.asarray(ring, dtype=float) for ring in polygon if len(ring) >= 3)
    return rings


# ---------------------------------------------------------------------------
# fig01 -- zone choropleth
# ---------------------------------------------------------------------------


def fig01_zone_choropleth(bundle: DataBundle) -> Path:
    """Two-panel WGS84 choropleth of earnings-per-working-hour and deadhead."""
    zones = bundle.marts["zone_scores"]
    features = bundle.zones_geo.get("features", [])
    if not features:
        raise FileNotFoundError("taxi_zones.geojson is empty or unreadable")

    earnings = zones.set_index("pu_location_id")["earnings_per_working_hour"].to_dict()
    deadhead = zones.set_index("pu_location_id")["expected_deadhead_mins"].to_dict()
    zone_name = zones.set_index("pu_location_id")["zone"].to_dict()

    fig, axes = plt.subplots(1, 2, figsize=(6.8, 3.95))
    panels = (
        (
            axes[0],
            earnings,
            cs.SEQ_CMAP,
            L["f01_left"],
            L["f01_cb_left"],
        ),
        (
            axes[1],
            deadhead,
            cs.RISK_CMAP,
            L["f01_right"],
            L["f01_cb_right"],
        ),
    )

    geoms: list[dict[str, Any]] = []
    zone_ids: list[int] = []
    for feature in features:
        geoms.append(feature["geometry"])
        zone_ids.append(int(feature["properties"]["LocationID"]))

    for ax, values, cmap, panel_title, colorbar_label in panels:
        patches = [
            MplPolygon(ring, closed=True)
            for geom in geoms
            for ring in _rings(geom)
        ]
        # One value per polygon ring: repeat the zone value for every ring.
        vals: list[float] = []
        for geom, zid in zip(geoms, zone_ids, strict=True):
            value = float(values.get(zid, np.nan))
            vals.extend([value] * len(_rings(geom)))

        finite = np.asarray([v for v in vals if np.isfinite(v)], dtype=float)
        vmin, vmax = np.percentile(finite, [5, 95])
        norm = Normalize(vmin=float(vmin), vmax=float(vmax))
        collection = PatchCollection(
            patches,
            cmap=cmap,
            norm=norm,
            edgecolor="white",
            linewidth=0.18,
            antialiased=True,
        )
        collection.set_array(np.asarray(vals, dtype=float))
        ax.add_collection(collection)

        # Borough outlines drawn from their own GeoJSON, on top of the fills.
        lines: list[np.ndarray] = []
        for feature in bundle.boroughs_geo.get("features", []):
            lines.extend(_rings(feature["geometry"]))
        ax.add_collection(
            LineCollection(lines, colors=cs.NAVY, linewidths=0.7, alpha=0.85, zorder=3)
        )

        ax.set_xlim(-74.28, -73.68)
        ax.set_ylim(40.47, 40.94)
        # True equal-area-ish frame: one degree of longitude is shorter at 40.7°N.
        ax.set_aspect(1.0 / np.cos(np.radians(40.72)))
        ax.set_xlabel(L["f01_x"])
        ax.set_ylabel(L["f01_y"])
        ax.xaxis.set_major_formatter(FuncFormatter(_degree_formatter("W", decimals=1)))
        ax.yaxis.set_major_formatter(FuncFormatter(_degree_formatter("N", decimals=1)))
        ax.tick_params(length=2)
        ax.grid(True, color=cs.GRID, linewidth=0.5, alpha=0.8)
        ax.set_axisbelow(True)
        ax.set_title(panel_title, loc="left", fontfamily=cs.SERIF, fontsize=9.4, pad=5)

        colorbar = fig.colorbar(
            collection, ax=ax, orientation="horizontal", fraction=0.042, pad=0.26, aspect=30
        )
        colorbar.set_label(colorbar_label, fontsize=6.8, color=cs.SLATE)
        colorbar.ax.tick_params(labelsize=6.4, length=2)
        colorbar.outline.set_linewidth(0.4)

    # Annotate the five best rank-eligible zones by COMPOSITE SCORE, so the map
    # agrees with the ranking table and the executive summary.  Annotating the
    # raw earnings ranking here would put Randalls Island (19,591 trips) first
    # and contradict Table 2 three pages later.
    eligible = (
        zones.dropna(subset=["rank_eligible"])
        .nsmallest(5, "rank_eligible")
        .reset_index(drop=True)
    )
    centroids = bundle.centroids.set_index("LocationID")
    ax = axes[0]
    key_parts: list[str] = []
    offsets = ((0.0, 0.0), (0.016, -0.010), (0.020, 0.016), (-0.014, 0.020), (0.028, -0.026))
    for position, (row, (dx, dy)) in enumerate(
        zip(eligible.itertuples(), offsets, strict=False), start=1
    ):
        try:
            lon = float(centroids.loc[row.pu_location_id, "centroid_lon"])
            lat = float(centroids.loc[row.pu_location_id, "centroid_lat"])
        except KeyError:
            continue
        lon, lat = lon + dx, lat + dy
        ax.plot(
            lon,
            lat,
            marker="o",
            markersize=8.2,
            markerfacecolor="white",
            markeredgecolor=cs.NAVY,
            markeredgewidth=1.0,
            zorder=6,
        )
        ax.text(
            lon,
            lat,
            str(position),
            ha="center",
            va="center",
            fontsize=5.6,
            fontweight="bold",
            color=cs.NAVY,
            zorder=7,
        )
        key_parts.append(_short_zone_name(str(zone_name.get(row.pu_location_id, "?"))))

    cs.decorate(
        fig,
        L["f01_title"],
        L["f01_sub"].format(
            window=bundle.window_label,
            zones=len(zones),
            polys=len(geoms),
            crs=bundle.zones_geo.get("source_crs", "n/a"),
        ),
        f"{L['source']}: {bundle.source_stub} · marts/zone_scores.csv + "
        "lookup_tables/taxi_zones.geojson",
        note=L["f01_note"]
        + "  ·  ".join(f"{position} {name}" for position, name in enumerate(key_parts, start=1)),
        rect=(0.012, 0.115, 0.995, 0.845),
    )
    return _serialize(fig, "fig01_zone_choropleth")


# ---------------------------------------------------------------------------
# fig02 -- pay distribution (violin built from histogram density)
# ---------------------------------------------------------------------------


def fig02_pay_violin(bundle: DataBundle) -> Path:
    """Violin of implied hourly income, reconstructed from binned density.

    There are no raw samples in the mart, only a 30-bin density per group, so the
    violin is drawn *as* that density: each bin's width is proportional to its
    density.  Quartile bands come from the separate ``pay_stats`` mart.
    """
    dist = bundle.marts["pay_distribution"]
    stats = bundle.marts["pay_stats"]

    groups: list[tuple[str, str, str, str]] = [
        ("hvfhv", "Off-Peak", f"HVFHV\n{L['f02_off']}", cs.NAVY),
        ("hvfhv", "Peak", f"HVFHV\n{L['f02_peak']}", cs.SLATE_LIGHT),
        ("yellow", "Off-Peak", f"Yellow\n{L['f02_off']}", cs.GOLD),
        ("yellow", "Peak", f"Yellow\n{L['f02_peak']}", "#8C6F12"),
    ]

    fig, ax = plt.subplots(figsize=FIGSIZE)
    max_width = 0.34

    for position, (service, period, label, colour) in enumerate(groups):
        block = dist[(dist["service_type"] == service) & (dist["period"] == period)]
        if block.empty:
            continue
        block = block.sort_values("bin_lo")
        centres = 0.5 * (block["bin_lo"].to_numpy() + block["bin_hi"].to_numpy())
        density = block["density"].to_numpy(dtype=float)
        width = max_width * density / max(density.max(), 1e-12)
        ax.fill_betweenx(
            centres,
            position - width,
            position + width,
            color=colour,
            alpha=0.30,
            linewidth=0.0,
            zorder=2,
        )
        for side in (-1.0, 1.0):
            ax.plot(
                position + side * width,
                centres,
                color=colour,
                linewidth=0.7,
                alpha=0.9,
                zorder=3,
            )

        row = stats[(stats["service_type"] == service) & (stats["period"] == period)]
        if row.empty:
            continue
        row = row.iloc[0]
        ax.vlines(position, row["p10"], row["p90"], color=colour, linewidth=1.1, zorder=4)
        ax.vlines(position, row["p25"], row["p75"], color=colour, linewidth=7.5, alpha=0.85, zorder=4)
        ax.plot(
            [position],
            [row["p50"]],
            marker="o",
            markersize=4.0,
            markerfacecolor="white",
            markeredgecolor=colour,
            markeredgewidth=1.1,
            zorder=5,
        )
        ax.annotate(
            L["f02_median"].format(value=f"{row['p50']:,.0f}"),
            xy=(position + 0.36, row["p50"]),
            fontsize=6.6,
            color=cs.SLATE,
            va="center",
            ha="left",
        )

    ax.set_xticks(range(len(groups)), [g[2] for g in groups], fontsize=8.0)
    ax.set_xlim(-0.55, len(groups) - 0.35)
    ax.set_ylim(0, 155)
    ax.set_ylabel(L["f02_y"])
    ax.set_xlabel(L["f02_x"])
    _style_axis(ax, grid_axis="y")
    ax.legend(
        handles=[
            Patch(facecolor=cs.NAVY, alpha=0.45, label=L["f02_hvfhv"]),
            Patch(facecolor=cs.GOLD, alpha=0.45, label=L["f02_yellow"]),
            plt.Line2D([], [], color=cs.SLATE, linewidth=1.1, label="p10–p90"),
            plt.Line2D([], [], color=cs.SLATE, linewidth=7.5, alpha=0.85, label="p25–p75"),
        ],
        loc="lower right",
        ncol=2,
        fontsize=6.8,
        handlelength=1.6,
        frameon=True,
        framealpha=0.95,
        edgecolor=cs.GREY_LIGHT,
        borderpad=0.5,
    )

    total = int(dist.groupby(["service_type", "period"])["trips"].sum().sum())
    cs.decorate(
        fig,
        L["f02_title"],
        L["f02_sub"].format(window=bundle.window_label),
        f"{L['source']}: {bundle.source_stub} · n = {total:,} {L['src_hourly']} "
        "· marts/pay_distribution.csv, marts/pay_stats.csv",
        rect=(0.012, 0.055, 0.995, 0.855),
    )
    return _serialize(fig, "fig02_pay_violin")

# ---------------------------------------------------------------------------
# fig03 -- day-of-week x hour heatmaps
# ---------------------------------------------------------------------------


def fig03_heatmap_hour_dow(bundle: DataBundle) -> Path:
    """Speed and implied hourly income on the 7x24 operating grid."""
    grid = bundle.marts["heatmap_dow_hour"]
    fig, axes = plt.subplots(1, 2, figsize=(6.8, 3.9), sharey=True)

    panels = (
        ("avg_speed_mph", L["f03_speed"], L["f03_mph"], cs.SEQ_CMAP),
        ("implied_hourly_usd", L["f03_income"], L["f03_usd"], cs.SEQ_CMAP),
    )
    for ax, (column, title, unit, cmap) in zip(axes, panels, strict=True):
        pivot = (
            grid.pivot(index="day_name", columns="pickup_hour", values=column)
            .reindex(DAY_ORDER)
            .to_numpy(dtype=float)
        )
        vmin, vmax = np.nanpercentile(pivot, [2, 98])
        image = ax.imshow(
            pivot,
            aspect="auto",
            cmap=cmap,
            vmin=float(vmin),
            vmax=float(vmax),
            interpolation="nearest",
        )
        ax.set_xticks(range(0, 24, 3), [str(h) for h in range(0, 24, 3)], fontsize=7.4)
        ax.set_yticks(range(7), list(DAYS[LANG]), fontsize=7.6)
        ax.set_xlabel(L["f03_x"])
        ax.set_title(title, loc="left", fontfamily=cs.SERIF, fontsize=9.4, pad=5)
        ax.grid(False)
        for spine in ax.spines.values():
            spine.set_visible(False)
        colorbar = fig.colorbar(image, ax=ax, fraction=0.043, pad=0.02)
        colorbar.set_label(unit, fontsize=6.8, color=cs.SLATE)
        colorbar.ax.tick_params(labelsize=6.4, length=2)
        colorbar.outline.set_linewidth(0.4)

    axes[0].set_ylabel(L["f03_y"])
    observations = int(grid["trips"].sum())
    cs.decorate(
        fig,
        L["f03_title"],
        L["f03_sub"].format(window=bundle.window_label, trips=f"{observations:,}"),
        f"{L['source']}: {bundle.source_stub} · marts/heatmap_dow_hour.csv",
        rect=(0.012, 0.07, 0.99, 0.855),
    )
    return _serialize(fig, "fig03_heatmap_hour_dow")


# ---------------------------------------------------------------------------
# fig04 -- take-rate x utilisation surface
# ---------------------------------------------------------------------------


def fig04_take_rate_surface(bundle: DataBundle) -> Path:
    """Net hourly income over the (take-rate, utilisation) plane, with the observed point."""
    grid = bundle.marts["take_rate_sensitivity"]
    pivot = grid.pivot(index="utilisation", columns="take_rate", values="net_hourly_usd")
    x = pivot.columns.to_numpy(dtype=float) * 100.0
    y = pivot.index.to_numpy(dtype=float) * 100.0
    z = pivot.to_numpy(dtype=float)

    fig, ax = plt.subplots(figsize=FIGSIZE)
    levels = np.linspace(float(np.nanmin(z)), float(np.nanmax(z)), 13)
    filled = ax.contourf(x, y, z, levels=levels, cmap=cs.SEQ_CMAP, extend="both")
    lines = ax.contour(x, y, z, levels=levels[1:-1:2], colors="white", linewidths=0.7, alpha=0.85)
    ax.clabel(lines, fmt="%.0f", fontsize=5.8, colors=cs.NAVY, inline=True)

    take_rate = float(bundle.snapshot["hvfhv_take_rate"]) * 100.0
    # The observed take rate is real; the utilisation coordinate is a modelling
    # assumption, not a measurement.  The published files expose approach time
    # and occupied time only -- never cruising, rank waiting or repositioning --
    # so 1 - approach_share is an upper bound, not utilisation.  The pipeline
    # publishes the assumption it actually uses (0.62, from src/config.py).
    utilisation = float(
        bundle.snapshot.get(
            "utilisation_assumption_for_modelling",
            bundle.snapshot["tlc_utilisation_rate"],
        )
    ) * 100.0
    ax.plot(
        take_rate,
        utilisation,
        marker="*",
        markersize=15,
        markerfacecolor=cs.GOLD,
        markeredgecolor=cs.NAVY,
        markeredgewidth=1.0,
        zorder=6,
        linestyle="none",
    )
    ax.annotate(
        L["f04_annot"].format(take=f"{take_rate:.2f}", util=f"{utilisation:.1f}"),
        xy=(take_rate, utilisation),
        xytext=(take_rate - 8.8, utilisation - 9.5),
        ha="left",
        va="center",
        fontsize=6.9,
        color=cs.NAVY,
        fontweight="bold",
        bbox={"facecolor": "white", "edgecolor": cs.GREY_LIGHT, "linewidth": 0.5, "pad": 2.5},
        arrowprops={"arrowstyle": "->", "linewidth": 0.7, "color": cs.NAVY},
    )

    ax.set_xlim(x.min() - 2.0, x.max() + 5.0)
    ax.set_ylim(y.min() - 2.0, y.max() + 4.0)
    ax.set_xlabel(L["f04_x"])
    ax.set_ylabel(L["f04_y"])
    ax.grid(False)
    colorbar = fig.colorbar(filled, ax=ax, fraction=0.042, pad=0.02)
    colorbar.set_label(L["f04_cb"], fontsize=6.8, color=cs.SLATE)
    colorbar.ax.tick_params(labelsize=6.4, length=2)
    colorbar.outline.set_linewidth(0.4)

    modelled_low = float(np.nanmin(z))
    modelled_high = float(np.nanmax(z))
    assumption = float(
        bundle.snapshot.get(
            "utilisation_assumption_for_modelling",
            bundle.snapshot["tlc_utilisation_rate"],
        )
    )
    cs.decorate(
        fig,
        L["f04_title"],
        L["f04_sub"].format(
            window=bundle.window_label,
            tx=len(x),
            uy=len(y),
            low=f"{modelled_low:,.0f}",
            high=f"{modelled_high:,.0f}",
        ),
        f"{L['source']}: {bundle.source_stub} · marts/take_rate_sensitivity.csv; operating "
        "point from kpi_snapshot.json",
        note=L["f04_note"].format(assumption=f"{assumption:.2f}"),
        rect=(0.012, 0.10, 0.995, 0.855),
    )
    return _serialize(fig, "fig04_take_rate_surface")


# ---------------------------------------------------------------------------
# fig05 -- weather elasticity
# ---------------------------------------------------------------------------


def _within_ols(y: np.ndarray, x: np.ndarray, groups: np.ndarray) -> tuple[float, float, float]:
    """Frisch-Waugh-Lovell within estimator, mirroring the pipeline's implementation.

    Demeaning ``y`` and ``x`` inside each fixed-effect cell yields the slope,
    its standard error and the within R².  Recomputing it here keeps the figure
    self-consistent with the annotation even if the JSON is missing.
    """
    codes, _ = pd.factorize(groups)
    n_groups = int(codes.max()) + 1
    counts = np.bincount(codes, minlength=n_groups)
    y_mean = np.bincount(codes, weights=y, minlength=n_groups) / np.maximum(counts, 1)
    x_mean = np.bincount(codes, weights=x, minlength=n_groups) / np.maximum(counts, 1)
    y_t = y - y_mean[codes]
    x_t = x - x_mean[codes]

    denominator = float(x_t @ x_t)
    if denominator <= 1e-12:
        return float("nan"), float("nan"), float("nan")
    beta = float((x_t @ y_t) / denominator)
    residual = y_t - beta * x_t
    dof = max(len(y) - n_groups - 1, 1)
    sigma2 = float(residual @ residual / dof)
    standard_error = float(np.sqrt(sigma2 / denominator))
    ss_tot = float(y_t @ y_t)
    r_squared = 1.0 - float(residual @ residual) / ss_tot if ss_tot > 0 else float("nan")
    return beta, standard_error, r_squared


def fig05_weather_elasticity(bundle: DataBundle) -> Path:
    """Precipitation vs demand at hourly resolution, raw and within-transformed."""
    city = bundle.marts["city_hourly_demand"].copy()
    weather = pd.read_parquet(MARTS_DIR / "weather_hourly.parquet")
    city["pickup_date"] = pd.to_datetime(city["pickup_date"]).dt.date
    weather["weather_date"] = pd.to_datetime(weather["weather_date"]).dt.date

    merged = city.merge(
        weather[["weather_date", "weather_hour", "precipitation"]],
        left_on=["pickup_date", "pickup_hour"],
        right_on=["weather_date", "weather_hour"],
        how="inner",
    )
    merged = merged[merged["trips"] > 0].copy()
    merged["log_trips"] = np.log(merged["trips"].clip(lower=1))
    merged["precipitation"] = merged["precipitation"].fillna(0.0)
    stamps = pd.to_datetime(merged["pickup_date"]) + pd.to_timedelta(merged["pickup_hour"], unit="h")
    merged["hour_of_week"] = stamps.dt.dayofweek * 24 + stamps.dt.hour

    beta, se, r2 = _within_ols(
        merged["log_trips"].to_numpy(dtype=float),
        merged["precipitation"].to_numpy(dtype=float),
        merged["hour_of_week"].to_numpy(),
    )

    # Within transformation for the right-hand panel (same FWL projection).
    codes, _ = pd.factorize(merged["hour_of_week"].to_numpy())
    n_groups = int(codes.max()) + 1
    counts = np.bincount(codes, minlength=n_groups)
    y = merged["log_trips"].to_numpy(dtype=float)
    x = merged["precipitation"].to_numpy(dtype=float)
    y_t = y - (np.bincount(codes, weights=y, minlength=n_groups) / np.maximum(counts, 1))[codes]
    x_t = x - (np.bincount(codes, weights=x, minlength=n_groups) / np.maximum(counts, 1))[codes]

    fig, axes = plt.subplots(1, 2, figsize=(6.8, 3.6))

    ax = axes[0]
    ax.scatter(x, merged["trips"], s=3.0, color=cs.NAVY, alpha=0.20, linewidths=0, rasterized=True)
    edges = np.array([0.0, 0.05, 0.2, 0.5, 1.0, 2.0, 4.0, 8.0, 100.0])
    centres, means = [], []
    for low, high in zip(edges[:-1], edges[1:], strict=True):
        block = merged[(x >= low) & (x < high)]
        if len(block) < 10:
            continue
        centres.append(float(block["precipitation"].mean()))
        means.append(float(block["trips"].mean()))
    ax.plot(centres, means, marker="o", color=cs.GOLD, linewidth=1.2, markersize=4.0, zorder=5)
    ax.set_yscale("log")
    ax.set_xlabel(L["f05_a_x"])
    ax.set_ylabel(L["f05_a_y"])
    ax.set_title(L["f05_a_title"], loc="left",
                 fontfamily=cs.SERIF, fontsize=8.9, pad=5)
    ax.set_xlim(-0.3, 6.5)
    ax.set_ylim(100, 2.0e6)
    _style_axis(ax, grid_axis="both")

    # Right panel: the identification actually used by the estimator.  Bin the
    # within-transformed precipitation and show the mean within-transformed log
    # trips per bin with a 95% interval -- far more informative than 3,000 dots.
    ax = axes[1]
    bin_edges = np.array([-100.0, -0.05, 0.05, 0.25, 0.5, 1.0, 2.0, 4.0, 100.0])
    centres_t, means_t, errors_t = [], [], []
    for low, high in zip(bin_edges[:-1], bin_edges[1:], strict=True):
        mask = (x_t > low) & (x_t <= high)
        if mask.sum() < 15:
            continue
        values = y_t[mask]
        centres_t.append(float(x_t[mask].mean()))
        means_t.append(float(values.mean()))
        errors_t.append(float(1.96 * values.std(ddof=1) / np.sqrt(len(values))))
    ax.axhline(0.0, color=cs.GREY_LIGHT, linewidth=0.9, zorder=1)
    ax.errorbar(
        centres_t,
        means_t,
        yerr=errors_t,
        fmt="o",
        color=cs.NAVY,
        ecolor=cs.SLATE_LIGHT,
        elinewidth=0.9,
        capsize=2.0,
        markersize=3.8,
        zorder=5,
        label=L["f05_bin"],
    )
    grid_x = np.linspace(-0.8, 5.0, 40)
    ax.plot(grid_x, beta * grid_x, color=cs.RED, linewidth=1.4, zorder=4,
            label=L["f05_slope"].format(beta=f"{beta * 100:+.2f}"))
    ax.set_xlabel(L["f05_b_x"])
    ax.set_ylabel(L["f05_b_y"])
    ax.set_title(L["f05_b_title"], loc="left",
                 fontfamily=cs.SERIF, fontsize=8.9, pad=5)
    ax.set_xlim(-1.5, 5.5)
    ax.legend(loc="lower left", fontsize=6.6, handlelength=1.5)
    _style_axis(ax, grid_axis="both")

    t_stat = beta / se if se > 0 else float("nan")
    annotation = L["f05_annot"].format(
        beta=f"{beta * 100:+.2f}",
        se=f"{se * 100:.2f}",
        t=f"{t_stat:+.2f}",
        r2=f"{r2:.4f}",
        n=f"{len(merged):,}",
    )
    ax.text(
        0.985,
        0.96,
        annotation,
        transform=ax.transAxes,
        ha="right",
        va="top",
        fontsize=6.9,
        color=cs.NAVY,
        bbox={"facecolor": "white", "edgecolor": cs.GREY_LIGHT, "linewidth": 0.6, "pad": 3.0},
        zorder=8,
    )

    published = bundle.elasticity.get("elasticity_log_trips_per_mm")
    published_note = (
        L["f05_published"].format(
            beta=f"{float(published):+.2f}",
            se=f"{float(bundle.elasticity.get('std_error', float('nan'))):.2f}",
            r2=f"{float(bundle.elasticity.get('r_squared_within', float('nan'))):.4f}",
        )
        if published is not None
        else "weather_impact.json not found"
    )
    cs.decorate(
        fig,
        L["f05_title"],
        L["f05_sub"].format(window=bundle.window_label, n=f"{len(merged):,}"),
        f"{L['source']}: {bundle.source_stub} · {L['src_weather']} · "
        f"marts/city_hourly_demand.csv, marts/weather_hourly.parquet · {published_note}",
        note=L["f05_note"],
        rect=(0.012, 0.085, 0.995, 0.85),
    )
    return _serialize(fig, "fig05_weather_elasticity")


# ---------------------------------------------------------------------------
# fig06 -- Pareto of zone revenue
# ---------------------------------------------------------------------------


def fig06_pareto_zones(bundle: DataBundle) -> Path:
    """Cumulative driver-pay concentration, with the 80% crossing marked."""
    pareto = bundle.marts["pareto_zones"].sort_values("revenue_rank")
    crossings = pareto[pareto["cumulative_share"] >= 0.80]
    if crossings.empty:
        raise ValueError("pareto_zones.csv never reaches 80% cumulative revenue")
    crossing = crossings.iloc[0]

    x = pareto["cumulative_zone_share"].to_numpy(dtype=float) * 100.0
    y = pareto["cumulative_share"].to_numpy(dtype=float) * 100.0

    fig, ax = plt.subplots(figsize=FIGSIZE)
    ax.plot(x, y, color=cs.NAVY, linewidth=1.9, label=L["f06_curve"])
    ax.plot([0, 100], [0, 100], color=cs.GREY_LIGHT, linewidth=0.9, linestyle=(0, (4, 3)),
            label=L["f06_equal"])
    ax.axhline(80.0, color=cs.GOLD, linewidth=0.9, linestyle=(0, (3, 3)))
    ax.axvline(float(crossing["cumulative_zone_share"]) * 100.0, color=cs.GOLD, linewidth=0.9,
               linestyle=(0, (3, 3)))
    ax.plot(
        [float(crossing["cumulative_zone_share"]) * 100.0],
        [float(crossing["cumulative_share"]) * 100.0],
        marker="o",
        markersize=5.5,
        markerfacecolor=cs.GOLD,
        markeredgecolor=cs.NAVY,
        zorder=6,
    )
    ax.annotate(
        L["f06_annot"].format(
            count=int(crossing["revenue_rank"]),
            zones=len(pareto),
            share=f"{float(crossing['cumulative_zone_share']) * 100:.1f}",
        ),
        xy=(float(crossing["cumulative_zone_share"]) * 100.0, 80.0),
        xytext=(10.0, 92.0),
        ha="left",
        va="top",
        fontsize=7.2,
        color=cs.NAVY,
        arrowprops={"arrowstyle": "->", "linewidth": 0.7, "color": cs.SLATE},
    )
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 102)
    ax.set_xlabel(L["f06_x"])
    ax.set_ylabel(L["f06_y"])
    ax.legend(loc="lower right", fontsize=7.0)
    _style_axis(ax, grid_axis="both")

    top_three = pareto.nsmallest(3, "revenue_rank")
    cs.decorate(
        fig,
        L["f06_title"],
        L["f06_sub"].format(
            window=bundle.window_label,
            zones=len(pareto),
            share=f"{top_three['cumulative_share'].iloc[-1] * 100:.1f}",
        ),
        f"{L['source']}: {bundle.source_stub} · marts/pareto_zones.csv",
        rect=(0.012, 0.055, 0.995, 0.85),
    )
    return _serialize(fig, "fig06_pareto_zones")


# ---------------------------------------------------------------------------
# fig07 -- platform economics
# ---------------------------------------------------------------------------


def fig07_platform_bars(bundle: DataBundle) -> Path:
    """Driver pay, take rate and implied hourly by platform."""
    platform = bundle.marts["platform_economics"].copy()
    platform = platform.sort_values("trips", ascending=True).reset_index(drop=True)
    colours = [cs.GOLD if service == "yellow" else cs.NAVY for service in platform["service_type"]]

    fig, axes = plt.subplots(1, 3, figsize=(6.8, 3.3), sharey=True)
    panels = (
        ("driver_pay", 1e-9, L["f07_x_pay"], "{:.2f}", 1.0, L["f07_pay"]),
        ("take_rate", 100.0, L["f07_x_take"], "{:.1f}", 1.0, L["f07_take"]),
        ("implied_hourly_usd", 1.0, L["f07_x_hour"], "{:.0f}", 1.0, L["f07_hour"]),
    )
    labels = platform["platform"].tolist()

    for ax, (column, scale, axis_label, fmt, _pad, panel_title) in zip(axes, panels, strict=True):
        values = platform[column].to_numpy(dtype=float) * scale
        positions = np.arange(len(platform))
        finite = np.isfinite(values)
        bars = ax.barh(
            positions[finite],
            values[finite],
            color=[c for c, keep in zip(colours, finite, strict=True) if keep],
            height=0.62,
        )
        for bar, value in zip(bars, values[finite], strict=True):
            ax.text(
                bar.get_width() * 1.02,
                bar.get_y() + bar.get_height() / 2,
                fmt.format(value),
                va="center",
                ha="left",
                fontsize=6.9,
                color=cs.NAVY,
            )
        if not finite.all():
            for position in positions[~finite]:
                ax.text(
                    0.0,
                    position,
                    L["f07_na"],
                    va="center",
                    ha="left",
                    fontsize=6.6,
                    color=cs.GREY,
                    style="italic",
                )
        ax.set_xlabel(axis_label, fontsize=7.8)
        ax.set_title(panel_title, loc="left", fontfamily=cs.SERIF, fontsize=8.8, pad=5)
        top = float(np.nanmax(values)) if np.isfinite(values).any() else 1.0
        ax.set_xlim(0, top * 1.30)
        ax.tick_params(axis="y", length=0)
        _style_axis(ax, grid_axis="x")

    axes[0].set_yticks(range(len(labels)), labels, fontsize=7.8)
    axes[0].set_ylabel("")

    cs.decorate(
        fig,
        L["f07_title"],
        L["f07_sub"].format(
            window=bundle.window_label,
            trips=f"{int(platform['trips'].sum()):,}",
            n=len(platform),
        ),
        f"{L['source']}: {bundle.source_stub} · marts/platform_economics.csv; "
        f"{L['src_platform']}",
        rect=(0.012, 0.06, 0.995, 0.85),
    )
    return _serialize(fig, "fig07_platform_bars")


# ---------------------------------------------------------------------------
# fig08 -- vehicle economics
# ---------------------------------------------------------------------------


def fig08_vehicle_economics(bundle: DataBundle) -> Path:
    """Net hourly by vehicle type across weekly hours, with the lease break-even."""
    unit = bundle.marts["unit_economics"].copy()
    codes = ["ICE", "EV", "LEASE"]
    colours = {"ICE": cs.NAVY, "EV": cs.TEAL, "LEASE": cs.GOLD}
    hours = sorted(unit["weekly_hours"].unique())

    fig, axes = plt.subplots(1, 2, figsize=(6.8, 3.5))

    ax = axes[0]
    width = 0.26
    for offset, code in enumerate(codes):
        block = unit[unit["vehicle_code"] == code].sort_values("weekly_hours")
        positions = np.arange(len(hours)) + (offset - 1) * width
        values = block.set_index("weekly_hours").loc[hours, "net_hourly_usd"].to_numpy(dtype=float)
        ax.bar(positions, values, width=width, color=colours[code], label=code)
    ax.set_xticks(np.arange(len(hours)), [str(h) for h in hours])
    ax.set_xlabel(L["f08_x"])
    ax.set_ylabel(L["f08_y"])
    ax.set_ylim(0, 52)
    ax.set_title(L["f08_bars"], loc="left", fontfamily=cs.SERIF, fontsize=9.2, pad=5)
    ax.legend(loc="upper left", ncol=3, fontsize=6.8, handlelength=1.2)
    _style_axis(ax, grid_axis="y")

    # Crossover hours from the mart's own cost decomposition:
    #   net(h) = gross - v - F/h  =>  crossing of A and B at h* = (F_B - F_A)/(v_A - v_B)
    ax = axes[1]
    crossovers: list[tuple[str, float]] = []
    for code in codes:
        block = unit[unit["vehicle_code"] == code].sort_values("weekly_hours")
        ax.plot(
            block["weekly_hours"],
            block["net_hourly_usd"],
            marker="o",
            markersize=3.4,
            linewidth=1.5,
            color=colours[code],
            label=code,
        )
    for left, right in (("ICE", "LEASE"), ("EV", "LEASE")):
        a = unit[unit["vehicle_code"] == left].iloc[0]
        b = unit[unit["vehicle_code"] == right].iloc[0]
        fixed_a = float(a["fixed_cost_per_hour_usd"]) * float(a["weekly_hours"])
        fixed_b = float(b["fixed_cost_per_hour_usd"]) * float(b["weekly_hours"])
        variable_a = float(a["variable_cost_per_hour_usd"])
        variable_b = float(b["variable_cost_per_hour_usd"])
        if abs(variable_a - variable_b) > 1e-9:
            crossing_hours = (fixed_b - fixed_a) / (variable_a - variable_b)
            if 15.0 < crossing_hours < 80.0:
                crossovers.append((f"{left}/{right}", crossing_hours))
                ax.axvline(crossing_hours, color=cs.GREY, linewidth=0.8, linestyle=(0, (2, 3)))
                ax.annotate(
                    L["f08_cross"].format(left=left, hours=f"{crossing_hours:.0f}"),
                    xy=(crossing_hours, 34.5),
                    xytext=(crossing_hours - 14.5, 30.0),
                    fontsize=6.3,
                    color=cs.SLATE,
                    arrowprops={"arrowstyle": "-", "linewidth": 0.6, "color": cs.GREY},
                )
    ax.set_xlabel(L["f08_x"])
    ax.set_ylabel(L["f08_y"])
    ax.set_xlim(17, 63)
    ax.set_ylim(28, 48)
    ax.set_title(L["f08_lines"], loc="left",
                 fontfamily=cs.SERIF, fontsize=9.2, pad=5)
    _style_axis(ax, grid_axis="y")

    base = unit[(unit["vehicle_code"] == "ICE") & (unit["weekly_hours"] == 40)].iloc[0]
    cs.decorate(
        fig,
        L["f08_title"],
        L["f08_sub"].format(
            window=bundle.window_label,
            gross=f"{float(base['gross_hourly_usd']):.2f}",
            miles=f"{float(base['miles_per_hour']):.1f}",
        ),
        f"{L['source']}: {L['src_unit']}",
        rect=(0.012, 0.06, 0.995, 0.85),
    )
    return _serialize(fig, "fig08_vehicle_economics")


# ---------------------------------------------------------------------------
# fig09 -- deadhead vs demand
# ---------------------------------------------------------------------------


def fig09_deadhead_vs_demand(bundle: DataBundle) -> Path:
    """Deadhead wait against hail frequency, bubble-sized by zone volume."""
    risk = bundle.marts["zone_deadhead_risk"].copy()
    risk = risk[risk["pickups_per_hour"] > 0].dropna(
        subset=["expected_deadhead_mins", "pickups_per_hour"]
    )
    boroughs = sorted(risk["borough"].unique())
    palette = {b: cs.CATEGORICAL[i % len(cs.CATEGORICAL)] for i, b in enumerate(boroughs)}

    fig, ax = plt.subplots(figsize=FIGSIZE)
    sizes = 8.0 + 60.0 * (risk["trips"] / risk["trips"].max()) ** 0.5
    for borough in boroughs:
        block = risk[risk["borough"] == borough]
        ax.scatter(
            block["pickups_per_hour"],
            block["expected_deadhead_mins"],
            s=sizes.loc[block.index],
            color=palette[borough],
            alpha=0.55,
            linewidths=0.3,
            edgecolors="white",
            label=borough,
        )
    ax.set_xscale("log")
    ax.xaxis.set_major_formatter(FuncFormatter(_pickup_formatter))
    ax.xaxis.set_minor_formatter(NullFormatter())
    ax.set_xlabel(L["f09_x"])
    ax.set_ylabel(L["f09_y"])

    rho = float(risk["pickups_per_hour"].corr(risk["expected_deadhead_mins"], method="spearman"))
    median_wait = float(risk["expected_deadhead_mins"].median())
    ax.axhline(median_wait, color=cs.GREY, linewidth=0.8, linestyle=(0, (3, 3)))
    ax.annotate(
        L["f09_median"].format(value=f"{median_wait:.1f}"),
        xy=(risk["pickups_per_hour"].min() * 1.1, median_wait),
        xytext=(risk["pickups_per_hour"].min() * 1.1, median_wait + 0.5),
        fontsize=6.4,
        color=cs.GREY,
    )
    ax.text(
        0.985,
        0.94,
        L["f09_box"].format(rho=f"{rho:+.2f}", zones=len(risk)),
        transform=ax.transAxes,
        ha="right",
        va="top",
        fontsize=6.9,
        color=cs.NAVY,
        bbox={"facecolor": "white", "edgecolor": cs.GREY_LIGHT, "linewidth": 0.6, "pad": 3.0},
    )
    ax.legend(loc="upper left", ncol=3, fontsize=6.3, handletextpad=0.2, columnspacing=0.7)
    _style_axis(ax, grid_axis="both")

    cs.decorate(
        fig,
        L["f09_title"],
        L["f09_sub"].format(window=bundle.window_label, zones=len(risk)),
        f"{L['source']}: {bundle.source_stub} · marts/zone_deadhead_risk.csv · "
        f"{L['src_deadhead']}",
        rect=(0.012, 0.055, 0.995, 0.85),
    )
    return _serialize(fig, "fig09_deadhead_vs_demand")


# ---------------------------------------------------------------------------
# fig10 -- daily demand with precipitation
# ---------------------------------------------------------------------------


def fig10_daily_demand(bundle: DataBundle) -> Path:
    """Daily trips with precipitation on a secondary axis.

    The analysis window is four sampled months, so the date axis has real gaps.
    Each contiguous block is drawn separately: joining April to July with a
    straight line would invent three months of demand that were never ingested.
    """
    daily = bundle.marts["daily_demand"].copy()
    daily["date"] = pd.to_datetime(daily["date_key"], errors="coerce")
    daily = daily[daily["date"] >= pd.Timestamp("2025-01-01")].sort_values("date")
    daily = daily.dropna(subset=["date"]).reset_index(drop=True)
    # Keep only the four months the pipeline actually ingested.  A handful of
    # stray partial days exist in other months (1–10 rows each); plotting them
    # against a full month's volume would draw spurious vertical cliffs.
    sampled_months = bundle.audit.get("analysis_window", {}).get("months", [])
    if sampled_months:
        daily = daily[daily["date"].dt.month.isin(sampled_months)].reset_index(drop=True)
    daily["segment"] = (daily["date"].diff().dt.days.fillna(1) > 1).cumsum()

    fig, ax = plt.subplots(figsize=(6.8, 3.7))
    precipitation = ax.bar(
        daily["date"],
        daily["avg_precipitation_mm"].fillna(0.0),
        width=1.0,
        color=cs.GREY_LIGHT,
        linewidth=0,
        label=L["f10_precip"],
        zorder=1,
    )
    ax.set_ylabel(L["f10_y"])
    ax.set_ylim(0, max(float(daily["avg_precipitation_mm"].fillna(0).max()) * 1.8, 1.0))
    ax.tick_params(axis="y", colors=cs.GREY)

    trips_axis = ax.twinx()
    first_block = True
    for _, block in daily.groupby("segment"):
        trips_axis.plot(
            block["date"],
            block["trips"],
            color=cs.NAVY,
            linewidth=1.0,
            alpha=0.40,
            label=L["f10_daily"] if first_block else None,
            zorder=3,
        )
        rolling = block.set_index("date")["trips"].rolling("7D", min_periods=3).mean()
        trips_axis.plot(
            rolling.index,
            rolling.to_numpy(),
            color=cs.RED,
            linewidth=1.8,
            label=L["f10_mean"] if first_block else None,
            zorder=4,
        )
        first_block = False

    trips_axis.yaxis.set_major_formatter(FuncFormatter(cs.thousands))
    trips_axis.set_ylabel(L["f10_y2"])
    trips_axis.set_ylim(0, float(daily["trips"].max()) * 1.15)
    trips_axis.spines["right"].set_visible(True)
    trips_axis.spines["right"].set_color(cs.GREY_LIGHT)
    trips_axis.grid(False)

    ax.xaxis.set_major_locator(mdates.MonthLocator())
    ax.xaxis.set_major_formatter(FuncFormatter(_month_formatter))
    ax.set_xlabel(L["f10_x"])
    ax.grid(False)
    ax.spines["right"].set_visible(False)
    ax.margins(x=0.01)

    handles = [precipitation, trips_axis.lines[0], trips_axis.lines[1]]
    labels = [L["f10_precip"], L["f10_daily"], L["f10_mean"]]
    ax.legend(handles, labels, loc="upper left", fontsize=6.8, ncol=3, handlelength=1.6)

    weather_days = int((daily["any_precipitation"] == 1).sum())
    sampled = bundle.audit.get("analysis_window", {}).get("months", [])
    month_names = MONTH_NAMES[LANG] if sampled == [1, 4, 7, 10] else str(sampled)
    cs.decorate(
        fig,
        L["f10_title"],
        L["f10_sub"].format(
            window=bundle.window_label,
            days=len(daily),
            months=month_names,
            wet=weather_days,
        ),
        f"{L['source']}: {bundle.source_stub} · Open-Meteo ERA5 · marts/daily_demand.csv",
        note=L["f10_note"],
        rect=(0.012, 0.09, 0.995, 0.85),
    )
    return _serialize(fig, "fig10_daily_demand")


# ---------------------------------------------------------------------------
# fig11 -- retention waterfall
# ---------------------------------------------------------------------------


def fig11_retention_waterfall(bundle: DataBundle) -> Path:
    """Horizontal bars of every rejection rule in the cleaning waterfall."""
    cleaning = bundle.audit.get("cleaning", {})
    waterfall = cleaning.get("waterfall", [])
    if not waterfall:
        raise ValueError("data_quality_audit.json has no cleaning.waterfall block")

    rejections = [row for row in waterfall if str(row.get("reason", "")).upper() != "RETAINED"]
    rejections.sort(key=lambda row: float(row.get("rows", 0)))

    fig, ax = plt.subplots(figsize=(6.8, 3.9))
    labels = [_reason_label(str(row["reason"])) for row in rejections]
    values = np.asarray([float(row["rows"]) for row in rejections], dtype=float)
    shares = np.asarray([float(row.get("share", 0.0)) for row in rejections], dtype=float)
    positions = np.arange(len(values))

    ax.barh(positions, values, color=cs.SLATE_LIGHT, height=0.68)
    ax.set_xscale("log")
    ax.set_xlim(0.5, max(values.max() * 8.0, 10.0))
    ax.xaxis.set_major_formatter(FuncFormatter(cs.thousands))
    ax.xaxis.set_minor_formatter(NullFormatter())
    ax.set_yticks(positions, labels, fontsize=7.2)
    ax.set_xlabel(L["f11_x"])

    for position, value, share in zip(positions, values, shares, strict=True):
        share_text = f"{share * 100:.2f}%" if share >= 5e-5 else "<0.01%"
        ax.text(
            value * 1.12,
            position,
            f"{value:,.0f}  ({share_text})",
            va="center",
            ha="left",
            fontsize=6.4,
            color=cs.NAVY,
        )

    retained = float(cleaning.get("rows_out", 0))
    rows_in = float(cleaning.get("rows_in", 0))
    retention = float(cleaning.get("retention_rate", 0.0))
    _style_axis(ax, grid_axis="x")

    status = str(cleaning.get("contract_status", "n/a"))
    status = {"passed": "superado", "failed": "fallido"}.get(status, status) if LANG == "es" else status
    cs.decorate(
        fig,
        L["f11_title"],
        L["f11_sub"].format(
            start=bundle.audit.get("window_guard", ["n/a", "n/a"])[0],
            end=bundle.audit.get("window_guard", ["n/a", "n/a"])[-1],
            rules=len(rejections),
        ),
        f"{L['source']}: data/processed/data_quality_audit.json (run "
        f"{bundle.audit.get('run_id', 'n/a')}) · {L['src_waterfall']}",
        note=L["f11_note"].format(
            retained=f"{retained:,.0f}",
            total=f"{rows_in:,.0f}",
            rate=f"{retention * 100:.2f}",
            status=status,
        ),
        rect=(0.012, 0.085, 0.995, 0.85),
    )
    return _serialize(fig, "fig11_retention_waterfall")


# ---------------------------------------------------------------------------
# fig12 -- synthetic-era bias vs real data
# ---------------------------------------------------------------------------


def fig12_before_after_bias(bundle: DataBundle) -> Path:
    """Contrast the retired synthetic ranking with the real top-3 zones.

    The left panel is the *historical* artefact recorded in the previous README
    (synthetic dataset, 487,516 generated trips).  It is kept only to document
    the bias the rebuild removed; it is not evidence about New York.
    """
    zones = bundle.marts["zone_scores"]
    synthetic = pd.DataFrame(
        {
            "label": [
                "205 — Upper West Side South",
                "56 — East Flatbush/Farragut",
                "82 — Freshkills Park",
            ],
            "score": [1.156, 1.142, 1.142],
            "trips": [960, 2399, 2368],
        }
    )

    real = zones.nlargest(3, "total_trips").copy()
    total_trips = float(bundle.snapshot["total_trips"])
    real["share"] = real["total_trips"] / total_trips * 100.0

    fig, axes = plt.subplots(1, 2, figsize=(6.8, 3.7))
    # Explicit layout: two panels, no y tick labels (they live inside the bars),
    # and a reserved strip under the bars for the provenance notes.
    fig.subplots_adjust(left=0.055, right=0.985, top=0.795, bottom=0.20, wspace=0.22)

    ax = axes[0]
    ax.set_facecolor("#F7EDEE")
    positions = np.arange(len(synthetic))
    ax.barh(positions, synthetic["score"], color=cs.RED, height=0.52, alpha=0.88)
    for position, row in zip(positions, synthetic.itertuples(), strict=True):
        ax.text(
            0.022,
            position,
            row.label,
            va="center",
            ha="left",
            fontsize=6.2,
            color="white",
            zorder=4,
        )
        ax.text(
            row.score * 0.975,
            position,
            L["f12_trips"].format(n=f"{row.trips:,}"),
            va="center",
            ha="right",
            fontsize=5.8,
            color="white",
            alpha=0.9,
            zorder=4,
        )
        ax.text(
            row.score + 0.022,
            position,
            f"{row.score:.3f}",
            va="center",
            ha="left",
            fontsize=6.6,
            color=cs.SLATE,
        )
    ax.set_yticks(positions, [""] * len(positions))
    ax.set_ylim(2.95, -0.65)
    ax.set_xlim(0, 1.38)
    ax.set_xlabel(L["f12_x_left"])
    ax.set_title(L["f12_left"], loc="left",
                 fontfamily=cs.SERIF, fontsize=8.0, color=cs.RED, pad=6)
    ax.text(
        0.02,
        2.62,
        L["f12_note_left"],
        ha="left",
        va="center",
        fontsize=6.2,
        color=cs.RED,
        style="italic",
        zorder=4,
    )
    _style_axis(ax, grid_axis="x")

    ax = axes[1]
    ax.set_facecolor("#EDF4F0")
    positions = np.arange(len(real))
    ax.barh(positions, real["share"], color=cs.TEAL, height=0.52, alpha=0.92)
    for position, row in zip(positions, real.itertuples(), strict=True):
        ax.text(
            0.04,
            position,
            f"{int(row.pu_location_id)} — {row.zone}",
            va="center",
            ha="left",
            fontsize=6.2,
            color="white",
            zorder=4,
        )
        ax.text(
            row.share * 0.975,
            position,
            L["f12_mtrips"].format(n=f"{row.total_trips / 1e6:.2f}"),
            va="center",
            ha="right",
            fontsize=5.8,
            color="white",
            alpha=0.9,
            zorder=4,
        )
        ax.text(
            row.share + 0.045,
            position,
            f"{row.share:.2f}%",
            va="center",
            ha="left",
            fontsize=6.6,
            color=cs.SLATE,
        )
    ax.set_yticks(positions, [""] * len(positions))
    ax.set_ylim(2.95, -0.65)
    ax.set_xlim(0, float(real["share"].max()) * 1.42)
    ax.set_xlabel(L["f12_x_right"])
    ax.set_title(L["f12_right"], loc="left",
                 fontfamily=cs.SERIF, fontsize=8.0, color=cs.TEAL, pad=6)
    zone_82 = zones[zones["pu_location_id"] == 82]
    if not zone_82.empty:
        row = zone_82.iloc[0]
        rank = row["rank_eligible"]
        rank_text = f"{int(rank)}" if pd.notna(rank) else "n/a"
        ax.text(
            0.02,
            2.62,
            L["f12_note_right"].format(
                zone=row["zone"],
                borough=row["borough"],
                trips=int(row["total_trips"]),
                rank=rank_text,
            ),
            ha="left",
            va="center",
            fontsize=6.2,
            color=cs.NAVY,
            zorder=4,
            linespacing=1.3,
        )
    _style_axis(ax, grid_axis="x")

    cs.decorate(
        fig,
        L["f12_title"],
        L["f12_sub"].format(window=bundle.window_label),
        f"{L['source']}: {L['src_bias']}",
        layout=False,
        rect=(0.012, 0.055, 0.995, 0.845),
    )
    return _serialize(fig, "fig12_before_after_bias")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

BUILDERS: dict[str, Callable[[DataBundle], Path]] = {
    "fig01_zone_choropleth": fig01_zone_choropleth,
    "fig02_pay_violin": fig02_pay_violin,
    "fig03_heatmap_hour_dow": fig03_heatmap_hour_dow,
    "fig04_take_rate_surface": fig04_take_rate_surface,
    "fig05_weather_elasticity": fig05_weather_elasticity,
    "fig06_pareto_zones": fig06_pareto_zones,
    "fig07_platform_bars": fig07_platform_bars,
    "fig08_vehicle_economics": fig08_vehicle_economics,
    "fig09_deadhead_vs_demand": fig09_deadhead_vs_demand,
    "fig10_daily_demand": fig10_daily_demand,
    "fig11_retention_waterfall": fig11_retention_waterfall,
    "fig12_before_after_bias": fig12_before_after_bias,
}


def build_all_figures(bundle: DataBundle | None = None, lang: str = "en") -> list[Path]:
    """Render every figure for one language and return the twelve PDF paths.

    English goes to ``reports/assets/``, Spanish to ``reports/assets/es/``; the
    basenames are identical so the LaTeX bodies differ only by ``\\graphicspath``.
    """
    cs.apply_style()
    set_language(lang)
    bundle = bundle or load_bundle()
    OUTDIR.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    for name in FIGURE_NAMES:
        path = BUILDERS[name](bundle)
        size_kb = path.stat().st_size / 1024
        print(f"  [{lang}] {name:<28} PDF {size_kb:7.1f} KB   PNG "
              f"{path.with_suffix('.png').stat().st_size / 1024:8.1f} KB")
        if size_kb < 5.0:
            raise RuntimeError(f"{path.name} is suspiciously small ({size_kb:.1f} KB)")
        outputs.append(path)
    return outputs


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``python -m reports.generate_charts --lang both``."""
    argv = list(sys.argv[1:] if argv is None else argv)
    skip_wait = "--skip-wait" in argv
    lang = "both"
    for index, token in enumerate(argv):
        if token == "--lang" and index + 1 < len(argv):
            lang = argv[index + 1]
    langs = ["en", "es"] if lang == "both" else [lang]
    if any(value not in ("en", "es") for value in langs):
        print("--lang must be one of: en, es, both", file=sys.stderr)
        return 2

    print("NYC TLC executive charts — real-data build")
    bundle = load_bundle(wait=not skip_wait)
    print(
        f"marts: {len(bundle.marts)} files · zone_scores {bundle.status.rows} rows · "
        f"run {bundle.status.manifest_run_id or 'n/a'} · window {bundle.window_label}"
    )
    total = 0
    for language in langs:
        outputs = build_all_figures(bundle, language)
        total += len(outputs)
        print(f"\n{len(outputs)} {language} figures written to "
              f"{ASSETS_DIR if language == 'en' else ASSETS_DIR / 'es'}")
    print(f"\n{total} figures in total")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
