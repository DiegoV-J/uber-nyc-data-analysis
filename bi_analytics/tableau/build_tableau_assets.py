"""Generate a real Tableau workbook (``.twb``) from the live TLC marts.

Why hand-build XML instead of shipping a binary ``.twbx``?
    A ``.twb`` is the only Tableau artefact that can be reviewed, diffed and
    regenerated in CI.  Tableau itself cannot run on this build host, so the
    generator is written defensively: every ``<column>`` and
    ``<metadata-record>`` is derived from the CSV header that actually exists at
    build time, every calculated field is declared once in :data:`CALC_FIELDS`
    and rendered into both the workbook and ``calculated_fields_lod.md``, and
    the structural skeleton follows the layout Tableau 18.1/2024.x writes
    (``<datasources>`` -> ``<worksheets>`` -> ``<dashboards>`` -> ``<windows>``).

Design contract
---------------
* ``NYC TLC Warehouse`` is a ``federated`` data source whose root relation is a
  ``textscan`` over ``data/processed/marts/zone_scores.csv``.  Further
  textscan data sources cover the heatmap, platform and take-rate marts, and a
  ``spatial`` relation exposes ``taxi_zones.geojson`` as polygons.
* Four worksheets: a horizontal zone ranking bar chart, a filled zone map, a
  24x7 demand heatmap and a take-rate/net-hourly scatter.
* One dashboard lays the four sheets out in a 2x2 grid with real zone geometry.

The single ``generated_at`` attribute is the *mart build timestamp* (from
``marts_manifest.json``), never wall-clock time, so rebuilding the workbook
from unchanged data is byte-identical.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent.parent
BI_ROOT: Path = PROJECT_ROOT / "bi_analytics"
TABLEAU_DIR: Path = BI_ROOT / "tableau"
MARTS_DIR: Path = PROJECT_ROOT / "data" / "processed" / "marts"
MANIFEST_PATH: Path = MARTS_DIR / "marts_manifest.json"
GEOJSON_SOURCE: Path = PROJECT_ROOT / "data" / "lookup_tables" / "taxi_zones.geojson"
GEOJSON_COPY: Path = TABLEAU_DIR / "taxi_zones.geojson"
WORKBOOK_NAME: str = "NYC_TLC_Executive_Dashboard.twb"
LOD_DOC_NAME: str = "calculated_fields_lod.md"

#: Tableau file-format version.  18.1 is the frozen schema Tableau 2018.1+
#: writes and every desktop release still opens without a migration prompt.
WORKBOOK_VERSION: str = "18.1"
SOURCE_BUILD: str = "2024.1.0 (20241.24.0104.1543)"
SOURCE_PLATFORM: str = "win"

#: Datasource identifiers.  Readable names beat Tableau's opaque hashes: they
#: make the XML reviewable and keep regenerated diffs stable.
DS_WAREHOUSE = "federated.nyc_tlc_warehouse"
DS_HEATMAP = "federated.nyc_tlc_heatmap"
DS_PLATFORM = "federated.nyc_tlc_platform"
DS_SENSITIVITY = "federated.nyc_tlc_sensitivity"
DS_GEO = "federated.nyc_tlc_zone_geometry"
DS_PARAMETERS = "Parameters"

#: Tableau's numeric ``remote-type`` codes, used in metadata records.
_LOCAL_TO_REMOTE_TYPE: Mapping[str, int] = {
    "string": 129,
    "integer": 5,
    "real": 131,
    "boolean": 11,
    "date": 7,
    "datetime": 7,
}


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DatasetSpec:
    """One CSV-backed Tableau data source.

    ``columns`` is deliberately *not* authored here: the live CSV header is
    authoritative, which is what guarantees the workbook can never reference a
    column the pipeline stopped producing.
    """

    key: str
    caption: str
    csv_name: str
    measures: tuple[str, ...]  # role=measure, type=quantitative, real
    dimensions: tuple[str, ...]  # role=dimension, type=nominal, string
    integer_dimensions: tuple[str, ...] = ()  # discrete numeric (hour, dow)
    real_dimensions: tuple[str, ...] = ()  # continuous numeric dimension
    booleans: tuple[str, ...] = ()  # role=dimension, nominal, boolean


@dataclass(frozen=True)
class CalcField:
    """A calculated field, parameter or table calculation.

    ``kind`` drives the LOD documentation section, so every LOD and table calc
    is documented by construction rather than by memory.
    """

    datasource_key: str
    caption: str
    datatype: str
    role: str
    field_type: str
    formula: str
    kind: str  # lod-fixed | lod-include | table-calc | parameter | calculation
    rationale_en: str
    rationale_es: str

    @property
    def internal_name(self) -> str:
        """Tableau-internal identifier, stable across rebuilds."""
        slug = "".join(ch for ch in self.caption if ch.isalnum())
        return f"[Calculation_{slug}]"


@dataclass(frozen=True)
class WorksheetSpec:
    """A worksheet: which data source, which shelves, which mark."""

    name: str
    datasource_key: str
    mark: str
    rows: str
    cols: str
    encodings: tuple[tuple[str, str], ...]
    dependencies: tuple[tuple[str, str, str, str], ...]  # (ds, field, instance, kind)
    secondary_datasource: str | None = None
    filters: tuple[tuple[str, str], ...] = ()  # (field, member)
    sort: tuple[str, str, str] | None = None  # (dimension, direction, measure)
    caption: str = ""


@dataclass(frozen=True)
class DatasourceField:
    """Resolved column of a data source, ready to render."""

    name: str
    datatype: str
    role: str
    field_type: str


# ---------------------------------------------------------------------------
# Declarative model
# ---------------------------------------------------------------------------

DATASETS: tuple[DatasetSpec, ...] = (
    DatasetSpec(
        key=DS_WAREHOUSE,
        caption="NYC TLC Warehouse",
        csv_name="zone_scores.csv",
        measures=(
            "total_trips",
            "driver_pay_total",
            "tips_total",
            "trip_minutes_total",
            "trip_miles_total",
            "avg_fare",
            "avg_driver_pay",
            "avg_revenue_per_min",
            "avg_speed_mph",
            "earnings_per_working_hour",
            "composite_score",
            "expected_deadhead_mins",
            "p90_approach_mins",
            "p_no_trip_within_10min",
            "pickups_per_hour",
            "zone_rank",
            "avg_tip_ratio",
        ),
        dimensions=("zone", "borough"),
        integer_dimensions=("pu_location_id",),
        booleans=("is_nyc_zone", "eligible_for_ranking"),
    ),
    DatasetSpec(
        key=DS_HEATMAP,
        caption="NYC TLC Demand Heatmap",
        csv_name="heatmap_dow_hour.csv",
        measures=(
            "trips",
            "avg_revenue_per_min",
            "implied_hourly_usd",
            "avg_speed_mph",
            "avg_duration_mins",
        ),
        dimensions=("day_name",),
        integer_dimensions=("pickup_dow", "pickup_hour"),
    ),
    DatasetSpec(
        key=DS_PLATFORM,
        caption="NYC TLC Platform Economics",
        csv_name="platform_economics.csv",
        measures=(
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
        dimensions=("platform", "service_type"),
    ),
    DatasetSpec(
        key=DS_SENSITIVITY,
        caption="NYC TLC Take-Rate Sensitivity",
        csv_name="take_rate_sensitivity.csv",
        measures=(
            "gross_booking_per_hour_usd",
            "driver_gross_per_hour_usd",
            "net_hourly_usd",
            "net_weekly_40h_usd",
        ),
        dimensions=(),
        real_dimensions=("take_rate", "utilisation"),
    ),
)

#: Required columns per data source; validated against the live header.
REQUIRED_COLUMNS: Mapping[str, tuple[str, ...]] = {
    DS_WAREHOUSE: (
        "pu_location_id",
        "zone",
        "borough",
        "total_trips",
        "driver_pay_total",
        "tips_total",
        "trip_minutes_total",
        "trip_miles_total",
        "avg_driver_pay",
        "avg_fare",
        "avg_revenue_per_min",
        "avg_speed_mph",
        "avg_tip_ratio",
        "expected_deadhead_mins",
        "p90_approach_mins",
        "pickups_per_hour",
        "earnings_per_working_hour",
        "composite_score",
        "zone_rank",
        "is_nyc_zone",
        "eligible_for_ranking",
    ),
    DS_HEATMAP: (
        "pickup_dow",
        "day_name",
        "pickup_hour",
        "trips",
        "avg_revenue_per_min",
        "implied_hourly_usd",
        "avg_speed_mph",
        "avg_duration_mins",
    ),
    DS_PLATFORM: (
        "platform",
        "service_type",
        "trips",
        "driver_pay",
        "platform_gross",
        "take_rate",
        "implied_hourly_usd",
        "avg_tip_ratio",
        "avg_approach_minutes",
    ),
    DS_SENSITIVITY: (
        "take_rate",
        "utilisation",
        "gross_booking_per_hour_usd",
        "driver_gross_per_hour_usd",
        "net_hourly_usd",
        "net_weekly_40h_usd",
    ),
}

#: Every calculated field, LOD, table calculation and parameter.
CALC_FIELDS: tuple[CalcField, ...] = (
    # -- Parameters (rendered in the dedicated "Parameters" data source) ------
    CalcField(
        datasource_key=DS_PARAMETERS,
        caption="Minimum Hourly Wage",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="25",
        kind="parameter",
        rationale_en=(
            "Driver reservation wage; drives the Wage Gap KPI so the same "
            "dashboard can be re-read under a different policy target."
        ),
        rationale_es=(
            "Salario por hora que el conductor considera aceptable; alimenta el "
            "KPI de brecha salarial para releer el tablero con otro objetivo."
        ),
    ),
    # -- Zone-level business calculations ------------------------------------
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Passenger-On-Board Share (approach proxy)",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula=(
            "SUM([trip_minutes_total]) / (SUM([trip_minutes_total]) + "
            "SUM([expected_deadhead_mins] * [total_trips]))"
        ),
        kind="calculation",
        rationale_en=(
            "Productive minutes over productive plus measured approach minutes. "
            "Approach time is only a lower bound on deadhead, so this is an "
            "upper-bound proxy for passenger-on-board time, not a utilisation rate."
        ),
        rationale_es=(
            "Minutos productivos sobre minutos productivos m\u00e1s los de "
            "aproximaci\u00f3n medidos. El tiempo de aproximaci\u00f3n es solo una cota "
            "inferior del deadhead, as\u00ed que es un proxy por exceso del tiempo con "
            "pasajero, no una tasa de utilizaci\u00f3n."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Revenue per Mile",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="SUM([driver_pay_total]) / SUM([trip_miles_total])",
        kind="calculation",
        rationale_en=(
            "USD of driver pay per mile driven; separates dense-Manhattan yield "
            "from long airport runs."
        ),
        rationale_es=(
            "USD de pago al conductor por milla recorrida; separa el rendimiento "
            "de Manhattan del de trayectos largos al aeropuerto."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Take-Home per Trip",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="SUM([driver_pay_total]) / SUM([total_trips])",
        kind="calculation",
        rationale_en=(
            "Average driver pay per completed pickup in the zone; the fare "
            "denominator drivers actually compare across zones."
        ),
        rationale_es=(
            "Pago medio al conductor por recogida completada en la zona; el "
            "denominador que los conductores comparan entre zonas."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Wage Gap to Target",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="[earnings_per_working_hour] - [Minimum Hourly Wage]",
        kind="calculation",
        rationale_en=(
            "How far a zone's earnings per working hour sit above or below the "
            "Minimum Hourly Wage parameter."
        ),
        rationale_es=(
            "Distancia entre el ingreso por hora trabajada de la zona y el "
            "parámetro de salario mínimo por hora."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Tip Band",
        datatype="string",
        role="dimension",
        field_type="nominal",
        formula=(
            'IF [avg_tip_ratio] >= 0.10 THEN "High (>=10%)" '
            'ELSEIF [avg_tip_ratio] >= 0.05 THEN "Medium (5-10%)" '
            'ELSE "Low (<5%)" END'
        ),
        kind="calculation",
        rationale_en=(
            "Buckets zones by tip generosity to test whether hospitable areas "
            "already compensate for lower base pay."
        ),
        rationale_es=(
            "Agrupa las zonas por generosidad en propinas para comprobar si las "
            "zonas más amables ya compensan una tarifa base menor."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Rank Eligible Flag",
        datatype="string",
        role="dimension",
        field_type="nominal",
        formula='IF [eligible_for_ranking] = TRUE THEN "Ranked" ELSE "Excluded" END',
        kind="calculation",
        rationale_en=(
            "Makes the TLC ranking-exclusion rule visible instead of silently "
            "dropping zones 264/265 and low-volume outliers."
        ),
        rationale_es=(
            "Hace visible la regla de exclusión del ranking TLC en lugar de "
            "eliminar en silencio las zonas 264/265 y los outliers de bajo volumen."
        ),
    ),
    # -- Level of detail expressions ----------------------------------------
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Share of Citywide Driver Pay",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="SUM([driver_pay_total]) / { FIXED : SUM([driver_pay_total]) }",
        kind="lod-fixed",
        rationale_en=(
            "FIXED with no dimensions pins the citywide total, so every zone "
            "row can be read as a share of the whole market."
        ),
        rationale_es=(
            "FIXED sin dimensiones fija el total de la ciudad, de modo que cada "
            "zona se lee como proporción del mercado total."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Share of Borough Revenue",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula=(
            "SUM([driver_pay_total]) / { FIXED [borough] : SUM([driver_pay_total]) }"
        ),
        kind="lod-fixed",
        rationale_en=(
            "Normalises each zone against its own borough so Brooklyn and the "
            "Bronx can be compared with Manhattan without scale bias."
        ),
        rationale_es=(
            "Normaliza cada zona contra su propio borough para comparar Brooklyn "
            "y el Bronx con Manhattan sin sesgo de escala."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Borough Avg Zone Pay",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="{ FIXED [borough] : AVG([avg_driver_pay]) }",
        kind="lod-fixed",
        rationale_en=(
            "Borough-level average of zone averages, used as the benchmark in "
            "the pay-premium calculation."
        ),
        rationale_es=(
            "Media por borough de las medias por zona; es el punto de referencia "
            "para calcular la prima salarial."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Pay Premium vs Borough",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="[avg_driver_pay] / [Calculation_BoroughAvgZonePay]",
        kind="calculation",
        rationale_en=(
            "Multiplier on the borough benchmark: >1 means the zone pays above "
            "the local average, controlling for price level."
        ),
        rationale_es=(
            "Multiplicador sobre la referencia del borough: >1 indica que la "
            "zona paga por encima de la media local, controlando el nivel de precios."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Borough Avg Pay (INCLUDE)",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="{ INCLUDE [borough] : AVG([avg_driver_pay]) }",
        kind="lod-include",
        rationale_en=(
            "INCLUDE keeps borough in the grain even when the view is at zone "
            "level, so the borough benchmark rides along on the zone bars."
        ),
        rationale_es=(
            "INCLUDE mantiene el borough en el grano aunque la vista esté a nivel "
            "de zona, de modo que la referencia del borough acompaña a las barras."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Zone Revenue Rank",
        datatype="integer",
        role="measure",
        field_type="quantitative",
        formula="RANK(SUM([driver_pay_total]))",
        kind="table-calc",
        rationale_en=(
            "Table calculation ranking zones by driver pay inside the current "
            "view; recomputes with filters instead of freezing a static rank."
        ),
        rationale_es=(
            "Cálculo de tabla que ordena las zonas por pago dentro de la vista "
            "actual; se recalcula con los filtros en vez de congelar un ranking."
        ),
    ),
    CalcField(
        datasource_key=DS_WAREHOUSE,
        caption="Cumulative Revenue Share",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="RUNNING_SUM(SUM([driver_pay_total])) / TOTAL(SUM([driver_pay_total]))",
        kind="table-calc",
        rationale_en=(
            "Running share behind the 80/20 Pareto read: the row where it "
            "crosses 0.80 is the zone count that produces 80% of revenue."
        ),
        rationale_es=(
            "Proporción acumulada del Pareto 80/20: la fila donde cruza 0,80 "
            "indica cuántas zonas generan el 80% de los ingresos."
        ),
    ),
    # -- Heatmap calculations -------------------------------------------------
    CalcField(
        datasource_key=DS_HEATMAP,
        caption="Weekend Flag",
        datatype="string",
        role="dimension",
        field_type="nominal",
        formula='IF [pickup_dow] >= 5 THEN "Weekend" ELSE "Weekday" END',
        kind="calculation",
        rationale_en=(
            "Separates the Friday-night/Saturday regime from commuting days, "
            "which is the main source of 24x7 grid heterogeneity."
        ),
        rationale_es=(
            "Separa el régimen de viernes noche y sábado de los días laborables, "
            "la principal fuente de heterogeneidad en la rejilla 24x7."
        ),
    ),
    CalcField(
        datasource_key=DS_HEATMAP,
        caption="Hour Label",
        datatype="string",
        role="dimension",
        field_type="nominal",
        formula='STR([pickup_hour]) + ":00"',
        kind="calculation",
        rationale_en=(
            "Renders the hour as a clock label on the 24-column axis, so the "
            "heatmap needs no custom axis formatting."
        ),
        rationale_es=(
            "Muestra la hora como etiqueta de reloj en el eje de 24 columnas, "
            "así el mapa de calor no necesita formato de eje personalizado."
        ),
    ),
    # -- Platform / sensitivity calculations ---------------------------------
    CalcField(
        datasource_key=DS_PLATFORM,
        caption="Take Rate %",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="IF ISNULL([take_rate]) THEN NULL ELSE [take_rate] * 100 END",
        kind="calculation",
        rationale_en=(
            "Expresses the platform commission as a percentage and keeps the "
            "street-hail row (no platform) as NULL rather than a fake zero."
        ),
        rationale_es=(
            "Expresa la comisión de la plataforma en porcentaje y mantiene la "
            "fila de taxi en la calle (sin plataforma) como NULL, no como cero."
        ),
    ),
    CalcField(
        datasource_key=DS_PLATFORM,
        caption="Take-Rate Band",
        datatype="string",
        role="dimension",
        field_type="nominal",
        formula=(
            'IF ISNULL([take_rate]) THEN "Street-hail (no platform)" '
            'ELSEIF [take_rate] >= 0.25 THEN ">= 25%" ELSE "< 25%" END'
        ),
        kind="calculation",
        rationale_en=(
            "Bands platforms around the 25% HVFHV take-rate threshold used in "
            "the policy brief, keeping the missing-value case explicit."
        ),
        rationale_es=(
            "Agrupa las plataformas alrededor del umbral del 25% de take-rate "
            "HVFHV usado en el informe, dejando explícito el caso sin dato."
        ),
    ),
    CalcField(
        datasource_key=DS_SENSITIVITY,
        caption="Utilisation Band",
        datatype="string",
        role="dimension",
        field_type="nominal",
        formula='STR(INT([utilisation] * 100)) + "% utilised"',
        kind="calculation",
        rationale_en=(
            "Turns the utilisation axis into labels for the scatter legend; "
            "utilisation is the hidden driver behind apparent take-rate effects."
        ),
        rationale_es=(
            "Convierte la utilización en etiquetas para la leyenda del "
            "dispersión; la utilización explica el efecto aparente del take-rate."
        ),
    ),
    CalcField(
        datasource_key=DS_SENSITIVITY,
        caption="Annual Net Income at 40h",
        datatype="real",
        role="measure",
        field_type="quantitative",
        formula="[net_hourly_usd] * 40 * 52",
        kind="calculation",
        rationale_en=(
            "Translates the hourly sensitivity surface into the annual figure "
            "drivers actually budget with."
        ),
        rationale_es=(
            "Traduce la superficie horaria de sensibilidad a la cifra anual con "
            "la que el conductor realmente presupuesta."
        ),
    ),
)

#: Worksheets.  Instance suffixes follow Tableau's convention:
#: ``none:<field>:nk`` (discrete), ``none:<field>:qk`` (continuous dimension),
#: ``sum:<field>:qk`` / ``avg:<field>:qk`` (aggregated measure).
WORKSHEETS: tuple[WorksheetSpec, ...] = (
    WorksheetSpec(
        name="Zone Ranking",
        datasource_key=DS_WAREHOUSE,
        mark="Bar",
        rows="[none:zone:nk]",
        cols="[sum:earnings_per_working_hour:qk]",
        encodings=(
            ("color", "[sum:earnings_per_working_hour:qk]"),
            ("tooltip", "[sum:driver_pay_total:qk]"),
            ("tooltip", "[sum:expected_deadhead_mins:qk]"),
        ),
        dependencies=(
            (DS_WAREHOUSE, "zone", "[none:zone:nk]", "dimension"),
            (
                DS_WAREHOUSE,
                "earnings_per_working_hour",
                "[sum:earnings_per_working_hour:qk]",
                "measure-sum",
            ),
            (
                DS_WAREHOUSE,
                "driver_pay_total",
                "[sum:driver_pay_total:qk]",
                "measure-sum",
            ),
            (
                DS_WAREHOUSE,
                "expected_deadhead_mins",
                "[sum:expected_deadhead_mins:qk]",
                "measure-sum",
            ),
            (DS_WAREHOUSE, "is_nyc_zone", "[none:is_nyc_zone:nk]", "dimension"),
            (
                DS_WAREHOUSE,
                "eligible_for_ranking",
                "[none:eligible_for_ranking:nk]",
                "dimension",
            ),
        ),
        filters=(("is_nyc_zone", "true"), ("eligible_for_ranking", "true")),
        sort=("[none:zone:nk]", "DESC", "[sum:earnings_per_working_hour:qk]"),
        caption="Horizontal zone ranking by driver earnings per working hour.",
    ),
    WorksheetSpec(
        name="Zone Profitability Map",
        datasource_key=DS_WAREHOUSE,
        mark="Map",
        rows="",
        cols="",
        encodings=(
            ("color", "[sum:earnings_per_working_hour:qk]"),
            ("detail", "[none:zone:nk]"),
            ("tooltip", "[sum:total_trips:qk]"),
        ),
        dependencies=(
            (DS_WAREHOUSE, "zone", "[none:zone:nk]", "dimension"),
            (
                DS_WAREHOUSE,
                "earnings_per_working_hour",
                "[sum:earnings_per_working_hour:qk]",
                "measure-sum",
            ),
            (DS_WAREHOUSE, "total_trips", "[sum:total_trips:qk]", "measure-sum"),
            (DS_WAREHOUSE, "is_nyc_zone", "[none:is_nyc_zone:nk]", "dimension"),
        ),
        secondary_datasource=DS_GEO,
        filters=(("is_nyc_zone", "true"),),
        caption="Filled zone map coloured by earnings per working hour.",
    ),
    WorksheetSpec(
        name="Demand & Revenue Heatmap",
        datasource_key=DS_HEATMAP,
        mark="Square",
        rows="[none:day_name:nk]",
        cols="[none:pickup_hour:nk]",
        encodings=(
            ("color", "[avg:avg_revenue_per_min:qk]"),
            ("tooltip", "[sum:trips:qk]"),
            ("tooltip", "[avg:implied_hourly_usd:qk]"),
        ),
        dependencies=(
            (DS_HEATMAP, "day_name", "[none:day_name:nk]", "dimension"),
            (
                DS_HEATMAP,
                "pickup_hour",
                "[none:pickup_hour:nk]",
                "integer-dimension",
            ),
            (
                DS_HEATMAP,
                "avg_revenue_per_min",
                "[avg:avg_revenue_per_min:qk]",
                "measure-avg",
            ),
            (DS_HEATMAP, "trips", "[sum:trips:qk]", "measure-sum"),
            (
                DS_HEATMAP,
                "implied_hourly_usd",
                "[avg:implied_hourly_usd:qk]",
                "measure-avg",
            ),
        ),
        caption="24x7 demand grid: day of week x hour of day, revenue per minute.",
    ),
    WorksheetSpec(
        name="Take-Rate vs Net Hourly",
        datasource_key=DS_SENSITIVITY,
        mark="Circle",
        rows="[avg:net_hourly_usd:qk]",
        cols="[none:take_rate:qk]",
        encodings=(
            ("color", "[none:Calculation_UtilisationBand:nk]"),
            ("detail", "[none:utilisation:qk]"),
            ("tooltip", "[avg:net_weekly_40h_usd:qk]"),
        ),
        dependencies=(
            (DS_SENSITIVITY, "take_rate", "[none:take_rate:qk]", "real-dimension"),
            (
                DS_SENSITIVITY,
                "utilisation",
                "[none:utilisation:qk]",
                "real-dimension",
            ),
            (
                DS_SENSITIVITY,
                "net_hourly_usd",
                "[avg:net_hourly_usd:qk]",
                "measure-avg",
            ),
            (
                DS_SENSITIVITY,
                "net_weekly_40h_usd",
                "[avg:net_weekly_40h_usd:qk]",
                "measure-avg",
            ),
            (
                DS_SENSITIVITY,
                "Calculation_UtilisationBand",
                "[none:Calculation_UtilisationBand:nk]",
                "calc-dimension",
            ),
        ),
        caption=(
            "Scatter of take rate against net hourly income, coloured by utilisation."
        ),
    ),
)

DASHBOARD_NAME = "NYC TLC Executive Dashboard"

#: 2x2 grid in Tableau's 0..100000 dashboard coordinate space.
DASHBOARD_ZONES: tuple[tuple[str, int, int, int, int], ...] = (
    ("Zone Ranking", 0, 0, 50000, 50000),
    ("Zone Profitability Map", 50000, 0, 50000, 50000),
    ("Demand & Revenue Heatmap", 0, 50000, 50000, 50000),
    ("Take-Rate vs Net Hourly", 50000, 50000, 50000, 50000),
)


# ---------------------------------------------------------------------------
# Small XML helpers
# ---------------------------------------------------------------------------


def _element(parent: ET.Element, tag: str, **attrib: str | None) -> ET.Element:
    """Create a child element, dropping attributes whose value is ``None``."""
    clean = {key: value for key, value in attrib.items() if value is not None}
    return ET.SubElement(parent, tag, clean)


def _text_element(parent: ET.Element, tag: str, text: str) -> ET.Element:
    """Create a child element whose text content is ``text``."""
    element = ET.SubElement(parent, tag)
    element.text = text
    return element


def _read_header(path: Path) -> list[str]:
    """Read a CSV header (UTF-8, BOM tolerated) without loading the data."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        try:
            return [column.strip() for column in next(csv.reader(handle))]
        except StopIteration as exc:
            raise ValueError(f"empty CSV: {path}") from exc


def _read_sample(path: Path) -> tuple[list[str], dict[str, str]]:
    """Header plus the first data row, used to type uncurated columns.

    Tableau re-infers textscan types on open, but the metadata records we write
    should already agree with the file; typing everything as ``string`` would
    make a numeric column look categorical until Tableau rescans it.
    """
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = [column.strip() for column in next(reader)]
        except StopIteration as exc:
            raise ValueError(f"empty CSV: {path}") from exc
        try:
            row = next(reader)
        except StopIteration:
            row = []
    sample = {
        column: (row[index].strip() if index < len(row) else "")
        for index, column in enumerate(header)
    }
    return header, sample


def _infer_datatype(value: str) -> str:
    """Infer a Tableau datatype from one raw CSV cell."""
    if value.lower() in {"true", "false"}:
        return "boolean"
    try:
        int(value)
    except ValueError:
        pass
    else:
        return "integer"
    try:
        float(value)
    except ValueError:
        return "string"
    return "real"


def _spec_for(key: str) -> DatasetSpec:
    for spec in DATASETS:
        if spec.key == key:
            return spec
    raise KeyError(f"unknown datasource {key}")


def _classify_columns(
    spec: DatasetSpec, header: Sequence[str], sample: Mapping[str, str]
) -> list[DatasourceField]:
    """Map a CSV header to Tableau roles using the declarative spec.

    Curated columns get an explicit role and type; anything else keeps its
    inferred type so Tableau's preview and our metadata agree from the start.
    """
    fields: list[DatasourceField] = []
    for column in header:
        if column in spec.measures:
            field = DatasourceField(column, "real", "measure", "quantitative")
        elif column in spec.booleans:
            field = DatasourceField(column, "boolean", "dimension", "nominal")
        elif column in spec.dimensions:
            field = DatasourceField(column, "string", "dimension", "nominal")
        elif column in spec.integer_dimensions:
            field = DatasourceField(column, "integer", "dimension", "nominal")
        elif column in spec.real_dimensions:
            field = DatasourceField(column, "real", "dimension", "quantitative")
        else:
            datatype = _infer_datatype(sample.get(column, ""))
            if datatype in {"integer", "real"}:
                field = DatasourceField(column, datatype, "dimension", "quantitative")
            else:
                field = DatasourceField(column, datatype, "dimension", "nominal")
        fields.append(field)
    return fields


def _metadata_record(
    parent: ET.Element, field: DatasourceField, ordinal: int, parent_name: str
) -> None:
    """Append a Tableau ``<metadata-record class='column'>`` for one column.

    Tableau reconciles the textscan preview with these records; omitting them
    for a calculated field's source column is the usual cause of the "cannot
    find column" repair prompt.
    """
    record = _element(parent, "metadata-record", **{"class": "column"})
    _text_element(record, "remote-name", field.name)
    _text_element(
        record, "remote-type", str(_LOCAL_TO_REMOTE_TYPE.get(field.datatype, 129))
    )
    _text_element(record, "local-name", f"[{field.name}]")
    _text_element(record, "parent-name", f"[{parent_name}]")
    _text_element(record, "remote-alias", field.name)
    _text_element(record, "ordinal", str(ordinal))
    _text_element(record, "local-type", field.datatype)
    if field.role == "measure":
        _text_element(record, "aggregation", "Sum")
    _text_element(record, "contains-null", "true")


def _column_element(
    parent: ET.Element,
    field: DatasourceField,
    *,
    caption: str | None = None,
    formula: str | None = None,
) -> ET.Element:
    """Append a datasource ``<column>`` (plain or calculated)."""
    column = _element(
        parent,
        "column",
        caption=caption,
        datatype=field.datatype,
        name=f"[{field.name}]",
        role=field.role,
        type=field.field_type,
    )
    if formula is not None:
        _element(column, "calculation", **{"class": "tableau", "formula": formula})
    return column


def _parameter_column(parent: ET.Element, field: CalcField) -> None:
    """Render one Tableau parameter (``param-domain-type='range'``).

    The parameter's internal name is its caption, because Tableau formulas
    reference parameters by that name (``[Minimum Hourly Wage]``), not by an
    opaque ``[Parameter N]`` identifier.
    """
    column = _element(
        parent,
        "column",
        caption=field.caption,
        datatype=field.datatype,
        name=f"[{field.caption}]",
        **{"param-domain-type": "range", "role": "measure", "type": "quantitative"},
        value="25",
    )
    _element(column, "range", granularity="1", max="60", min="10")


# ---------------------------------------------------------------------------
# Data source rendering
# ---------------------------------------------------------------------------


def _render_datasource(
    parent: ET.Element,
    spec: DatasetSpec,
    fields: Sequence[DatasourceField],
) -> None:
    """Render a CSV-backed federated data source for one mart."""
    connection_name = f"textscan.{spec.key.split('.')[-1]}"
    datasource = _element(
        parent,
        "datasource",
        caption=spec.caption,
        inline="true",
        name=spec.key,
        version=WORKBOOK_VERSION,
    )
    connection = _element(datasource, "connection", **{"class": "federated"})
    named_connections = _element(connection, "named-connections")
    named = _element(
        named_connections,
        "named-connection",
        caption=spec.caption,
        name=connection_name,
    )
    _element(
        named,
        "connection",
        **{
            "class": "textscan",
            "directory": str(MARTS_DIR),
            "filename": spec.csv_name,
            "server": "",
        },
    )
    relation = _element(
        connection,
        "relation",
        connection=connection_name,
        name=spec.csv_name,
        table=f"[{spec.csv_name.split('.')[0]}#csv]",
        type="table",
    )
    columns = _element(
        relation,
        "columns",
        **{"character-set": "UTF-8", "header": "yes", "separator": ","},
    )
    for ordinal, field in enumerate(fields):
        _element(
            columns,
            "column",
            datatype=field.datatype,
            name=field.name,
            ordinal=str(ordinal),
        )
    records = _element(connection, "metadata-records")
    for ordinal, field in enumerate(fields):
        _metadata_record(records, field, ordinal, spec.csv_name)

    for field in fields:
        _column_element(datasource, field)
    _element(
        datasource,
        "extract",
        count="-1",
        enabled="false",
        units="records",
    )
    for calc in CALC_FIELDS:
        if calc.datasource_key != spec.key:
            continue
        virtual = DatasourceField(
            calc.internal_name.strip("[]"),
            calc.datatype,
            calc.role,
            calc.field_type,
        )
        _column_element(datasource, virtual, caption=calc.caption, formula=calc.formula)


def _render_geometry_datasource(parent: ET.Element) -> None:
    """Render the spatial data source over the copied taxi-zone GeoJSON.

    Tableau's spatial connection type is ``spatial``; the geometry is exposed as
    a single ``geometry`` column that the polygon/map mark consumes.
    """
    spatial_columns = (
        DatasourceField("LocationID", "integer", "dimension", "nominal"),
        DatasourceField("zone", "string", "dimension", "nominal"),
        DatasourceField("borough", "string", "dimension", "nominal"),
        DatasourceField("geometry", "string", "dimension", "nominal"),
    )
    datasource = _element(
        parent,
        "datasource",
        caption="NYC TLC Zone Geometry (GeoJSON)",
        inline="true",
        name=DS_GEO,
        version=WORKBOOK_VERSION,
    )
    connection = _element(datasource, "connection", **{"class": "federated"})
    named_connections = _element(connection, "named-connections")
    named = _element(
        named_connections,
        "named-connection",
        caption=GEOJSON_COPY.name,
        name="spatial.nyc_tlc_zones",
    )
    _element(
        named,
        "connection",
        **{
            "class": "spatial",
            "directory": str(TABLEAU_DIR),
            "filename": GEOJSON_COPY.name,
            "server": "",
        },
    )
    relation = _element(
        connection,
        "relation",
        connection="spatial.nyc_tlc_zones",
        name=GEOJSON_COPY.name,
        table="[taxi_zones#geojson]",
        type="table",
    )
    columns = _element(
        relation,
        "columns",
        **{"character-set": "UTF-8", "header": "yes", "separator": ","},
    )
    for ordinal, field in enumerate(spatial_columns):
        _element(
            columns,
            "column",
            datatype=field.datatype,
            name=field.name,
            ordinal=str(ordinal),
        )
    records = _element(connection, "metadata-records")
    for ordinal, field in enumerate(spatial_columns):
        _metadata_record(records, field, ordinal, GEOJSON_COPY.name)
    for field in spatial_columns:
        _column_element(datasource, field)


def _render_parameters(parent: ET.Element) -> None:
    """Render the ``Parameters`` pseudo-data-source (Tableau keeps it last)."""
    datasource = _element(
        parent,
        "datasource",
        hasconnection="false",
        inline="true",
        name=DS_PARAMETERS,
        version=WORKBOOK_VERSION,
    )
    for calc in CALC_FIELDS:
        if calc.datasource_key == DS_PARAMETERS:
            _parameter_column(datasource, calc)


# ---------------------------------------------------------------------------
# Worksheet rendering
# ---------------------------------------------------------------------------

#: Map a dependency kind to (datatype, role, type, Tableau derivation).
_DEPENDENCY_KINDS: Mapping[str, tuple[str, str, str, str]] = {
    "dimension": ("string", "dimension", "nominal", "None"),
    "integer-dimension": ("integer", "dimension", "nominal", "None"),
    "real-dimension": ("real", "dimension", "quantitative", "None"),
    "measure-sum": ("real", "measure", "quantitative", "Sum"),
    "measure-avg": ("real", "measure", "quantitative", "Avg"),
    "calc-dimension": ("string", "dimension", "nominal", "None"),
}


def _dependency_column(
    parent: ET.Element,
    field: DatasourceField | None,
    field_name: str,
    kind: str,
) -> None:
    """Render the ``<column>`` a worksheet needs inside its dependencies block.

    Calculated fields must be repeated with their formula: Tableau resolves a
    worksheet's columns from the dependency block, not from the data source.
    """
    for calc in CALC_FIELDS:
        if calc.internal_name.strip("[]") == field_name:
            column = _element(
                parent,
                "column",
                caption=calc.caption,
                datatype=calc.datatype,
                name=calc.internal_name,
                role=calc.role,
                type=calc.field_type,
            )
            _element(
                column, "calculation", **{"class": "tableau", "formula": calc.formula}
            )
            return
    if field is not None:
        _element(
            parent,
            "column",
            datatype=field.datatype,
            name=f"[{field.name}]",
            role=field.role,
            type=field.field_type,
        )
        return
    datatype, role, field_type, _ = _DEPENDENCY_KINDS[kind]
    _element(
        parent,
        "column",
        datatype=datatype,
        name=f"[{field_name}]",
        role=role,
        type=field_type,
    )


def _render_worksheet(
    parent: ET.Element,
    spec: WorksheetSpec,
    schema: Mapping[str, Mapping[str, DatasourceField]],
) -> None:
    """Render one ``<worksheet>`` with view, pane, shelves and mark."""
    datasource_spec = _spec_for(spec.datasource_key)
    worksheet = _element(parent, "worksheet", name=spec.name)
    _element(worksheet, "layout-options")
    table = _element(worksheet, "table")
    view = _element(table, "view")

    datasources = _element(view, "datasources")
    _element(
        datasources,
        "datasource",
        caption=datasource_spec.caption,
        name=datasource_spec.key,
    )
    if spec.secondary_datasource:
        _element(
            datasources,
            "datasource",
            caption="NYC TLC Zone Geometry (GeoJSON)",
            name=spec.secondary_datasource,
        )

    dependencies = _element(
        view, "datasource-dependencies", datasource=datasource_spec.key
    )
    for ds_key, field_name, instance, kind in spec.dependencies:
        field = schema.get(ds_key, {}).get(field_name)
        _dependency_column(dependencies, field, field_name, kind)
        if field is not None:
            instance_type = field.field_type
        else:
            instance_type = (
                "quantitative"
                if kind.startswith("measure") or kind == "real-dimension"
                else "nominal"
            )
        _element(
            dependencies,
            "column-instance",
            column=f"[{field_name}]",
            derivation=_DEPENDENCY_KINDS[kind][3],
            name=instance,
            pivot="key",
            type=instance_type,
        )
    if spec.secondary_datasource:
        secondary = _element(
            view, "datasource-dependencies", datasource=spec.secondary_datasource
        )
        for name, datatype in (
            ("LocationID", "integer"),
            ("zone", "string"),
            ("borough", "string"),
            ("geometry", "string"),
        ):
            _element(
                secondary,
                "column",
                datatype=datatype,
                name=f"[{name}]",
                role="dimension",
                type="nominal",
            )

    for field_name, member in spec.filters:
        column_instance = f"[none:{field_name}:nk]"
        filter_element = _element(
            view, "filter", **{"class": "categorical", "column": column_instance}
        )
        _element(
            filter_element,
            "groupfilter",
            function="member",
            level=column_instance,
            member=member,
        )
    if spec.sort:
        dimension, direction, measure = spec.sort
        _element(
            view,
            "sort",
            **{
                "class": "computed",
                "column": dimension,
                "direction": direction,
                "using": measure,
            },
        )
    _element(view, "slices")

    _element(table, "style")
    panes = _element(table, "panes")
    pane = _element(panes, "pane", id="0")
    pane_view = _element(pane, "view")
    _element(pane_view, "breakdown", value="auto")
    _element(pane, "mark", **{"class": spec.mark})
    encodings = _element(pane, "encodings")
    for channel, instance in spec.encodings:
        # Tableau calls the Marks-card "Detail" shelf <lod>.
        tag = "lod" if channel == "detail" else channel
        _element(encodings, tag, column=instance)

    _text_element(table, "rows", spec.rows)
    _text_element(table, "cols", spec.cols)

    # Sheet title: Tableau stores it as formatted-text so rich text survives.
    title = _element(worksheet, "title")
    formatted = _element(title, "formatted-text")
    _text_element(formatted, "run", spec.caption)


def _render_dashboard(parent: ET.Element) -> None:
    """Render the 2x2 dashboard with real zone geometry."""
    dashboards = _element(parent, "dashboards")
    dashboard = _element(dashboards, "dashboard", name=DASHBOARD_NAME)
    _element(dashboard, "style")
    _element(
        dashboard,
        "size",
        maxheight="1000",
        maxwidth="1600",
        minheight="1000",
        minwidth="1600",
    )
    zones = _element(dashboard, "zones")
    root_zone = _element(
        zones,
        "zone",
        h="100000",
        id="1",
        type="layout-basic",
        w="100000",
        x="0",
        y="0",
    )
    children = _element(root_zone, "zones")
    for index, (sheet, x, y, width, height) in enumerate(DASHBOARD_ZONES, start=2):
        _element(
            children,
            "zone",
            h=str(height),
            id=str(index),
            name=sheet,
            w=str(width),
            x=str(x),
            y=str(y),
        )
    _element(dashboard, "devicelayouts")


def _render_windows(parent: ET.Element) -> None:
    """Render ``<windows>``: sheet windows first, dashboard window last."""
    windows = _element(parent, "windows", **{"source-height": "30"})
    for spec in WORKSHEETS:
        window = _element(
            windows, "window", **{"class": "worksheet", "name": spec.name}
        )
        cards = _element(window, "cards")
        edge = _element(cards, "edge", name="left")
        _element(edge, "card", id="0", **{"pane-color": "#ffffff", "type": "mark"})
        viewpoints = _element(window, "viewpoints")
        _element(viewpoints, "viewpoint", name=spec.name)
        _element(window, "active", id="-1")
        _element(window, "sheetview")
    dashboard_window = _element(
        windows, "window", **{"class": "dashboard", "name": DASHBOARD_NAME}
    )
    viewpoints = _element(dashboard_window, "viewpoints")
    for spec in WORKSHEETS:
        viewpoint = _element(viewpoints, "viewpoint", name=spec.name)
        _element(viewpoint, "zoom", type="entire-view")
    _element(dashboard_window, "active", id="-1")


# ---------------------------------------------------------------------------
# Public builder
# ---------------------------------------------------------------------------


def validate_inputs() -> dict[str, list[str]]:
    """Assert every declared column exists in the live mart, before writing.

    Returns ``csv_name -> header`` so the caller does not read twice.
    """
    headers: dict[str, list[str]] = {}
    problems: list[str] = []
    for spec in DATASETS:
        path = MARTS_DIR / spec.csv_name
        if not path.exists():
            problems.append(f"missing mart: {path}")
            continue
        header = _read_header(path)
        headers[spec.csv_name] = header
        missing = [
            column for column in REQUIRED_COLUMNS[spec.key] if column not in header
        ]
        if missing:
            problems.append(f"{spec.csv_name} is missing column(s): {', '.join(missing)}")
    if not GEOJSON_SOURCE.exists():
        problems.append(f"missing GeoJSON: {GEOJSON_SOURCE}")
    if problems:
        raise ValueError(
            "Tableau assets cannot be built from the current marts:\n  - "
            + "\n  - ".join(problems)
        )
    return headers


def _manifest_stamp() -> str:
    """Mart build timestamp, used as the single ``generated_at`` value."""
    if MANIFEST_PATH.exists():
        payload = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        return str(payload.get("generated_at", ""))
    return ""


def build_workbook(
    output_dir: Path = TABLEAU_DIR,
    *,
    generated_at: str | None = None,
) -> Path:
    """Build the ``.twb``, copy the GeoJSON and return the workbook path.

    ``generated_at`` defaults to the mart build timestamp so the output is
    reproducible; the value is written once, on the workbook root.
    """
    headers = validate_inputs()
    samples = {
        spec.csv_name: _read_sample(MARTS_DIR / spec.csv_name)[1] for spec in DATASETS
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = generated_at or _manifest_stamp()

    workbook = ET.Element(
        "workbook",
        {
            "generated_at": stamp,
            "original-version": WORKBOOK_VERSION,
            "source-build": SOURCE_BUILD,
            "source-platform": SOURCE_PLATFORM,
            "version": WORKBOOK_VERSION,
        },
    )
    preferences = _element(workbook, "preferences")
    _element(preferences, "preference", name="ui.locale", value="en_US")

    datasources = _element(workbook, "datasources")
    schema: dict[str, dict[str, DatasourceField]] = {}
    for spec in DATASETS:
        fields = _classify_columns(
            spec, headers[spec.csv_name], samples[spec.csv_name]
        )
        schema[spec.key] = {field.name: field for field in fields}
        _render_datasource(datasources, spec, fields)
    _render_geometry_datasource(datasources)
    _render_parameters(datasources)

    worksheets = _element(workbook, "worksheets")
    for spec in WORKSHEETS:
        _render_worksheet(worksheets, spec, schema)

    _render_dashboard(workbook)
    _render_windows(workbook)

    tree = ET.ElementTree(workbook)
    ET.indent(tree, space="  ")
    workbook_path = output_dir / WORKBOOK_NAME
    tree.write(workbook_path, encoding="utf-8", xml_declaration=True)

    # Self-contained deployment: Tableau cannot resolve a relative spatial
    # connection reliably, so the GeoJSON travels with the workbook.
    if GEOJSON_SOURCE.resolve() != GEOJSON_COPY.resolve():
        shutil.copyfile(GEOJSON_SOURCE, GEOJSON_COPY)

    write_lod_documentation(output_dir / LOD_DOC_NAME, stamp)
    return workbook_path


def write_lod_documentation(path: Path, generated_at: str) -> Path:
    """Write ``calculated_fields_lod.md`` from the same field registry.

    Generating the document from :data:`CALC_FIELDS` is the only way to
    guarantee the prose and the XML never disagree.
    """
    kind_titles = {
        "parameter": "Parameters",
        "lod-fixed": "Level of Detail -- { FIXED }",
        "lod-include": "Level of Detail -- { INCLUDE }",
        "table-calc": "Table Calculations",
        "calculation": "Row and aggregate calculations",
    }
    lines: list[str] = [
        "# Tableau calculated fields, LOD expressions and parameters",
        "",
        "Generated by `bi_analytics/tableau/build_tableau_assets.py` -- do not",
        "edit by hand. Every formula below is the exact text embedded in",
        f"`{WORKBOOK_NAME}`, and every field is validated against the live mart",
        "columns at build time.",
        "",
        f"- Workbook: `bi_analytics/tableau/{WORKBOOK_NAME}`",
        f"- Mart vintage (`generated_at`): `{generated_at}`",
        f"- Calculated fields: {sum(1 for c in CALC_FIELDS if c.kind != 'parameter')}",
        f"- Parameters: {sum(1 for c in CALC_FIELDS if c.kind == 'parameter')}",
        "",
    ]
    for kind, title in kind_titles.items():
        fields = [field for field in CALC_FIELDS if field.kind == kind]
        if not fields:
            continue
        lines.extend([f"## {title}", ""])
        for field in fields:
            lines.extend(
                [
                    f"### `{field.caption}`",
                    "",
                    f"- **Data source:** `{field.datasource_key}`",
                    f"- **Internal name:** `{field.internal_name}`",
                    f"- **Type:** {field.datatype} ({field.role}, {field.field_type})",
                    f"- **Formula:** `{field.formula}`",
                    f"- **Why it exists (EN):** {field.rationale_en}",
                    f"- **Para qué sirve (ES):** {field.rationale_es}",
                    "",
                ]
            )
    lines.extend(
        [
            "## Layering notes",
            "",
            "1. `{ FIXED [borough] : ... }` ignores the view's filter on zone,",
            "   which is exactly what a benchmark needs; `{ INCLUDE [borough] : ... }`",
            "   keeps the borough in the grain while the view stays at zone level.",
            "2. Table calculations (`RANK`, `RUNNING_SUM`, `TOTAL`) run after the",
            "   aggregate query returns, so they react to quick filters.",
            "3. `Minimum Hourly Wage` is a parameter, not a measure: it is compared",
            "   against `earnings_per_working_hour` in `Wage Gap to Target`.",
            "4. `Utilisation Band` is a discrete colour, not a continuous ramp, so",
            "   the reader can count marks per utilisation level on the scatter.",
            "   The utilisation axis is the financial model's scenario grid; it is",
            "   not derived from the measured approach-time share (a deadhead lower",
            "   bound). Cite 62% (model assumption) or the TLC's 53.3% if needed.",
            "5. The GeoJSON copy at `bi_analytics/tableau/taxi_zones.geojson` is",
            "   the official TLC shapefile reprojected to EPSG:4326 by",
            "   `src/geospatial.py`; the spatial data source points at it so the",
            "   workbook stays self-contained.",
            "",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for a standalone Tableau rebuild."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=TABLEAU_DIR,
        help="Directory for the .twb, GeoJSON copy and LOD document.",
    )
    args = parser.parse_args(argv)
    workbook = build_workbook(args.output_dir)
    print(f"[tableau] wrote {workbook} ({workbook.stat().st_size / 1024:,.1f} KiB)")
    print(
        f"[tableau] copied {GEOJSON_COPY.name} "
        f"({GEOJSON_COPY.stat().st_size / 1024:,.1f} KiB)"
    )
    print(f"[tableau] wrote {args.output_dir / LOD_DOC_NAME}")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via python -m
    raise SystemExit(main())
