# Driver Economics Model — Workbook Specification

## Purpose

`driver_economics_model.xlsx` is the decision workbook of the NYC TLC analytics
platform. It answers three questions with data and live formulas:

1. What does a working hour actually net after vehicle costs?
2. How sensitive is that number to the platform take rate?
3. Does the NYC TLC minimum-pay floor cover a typical trip?

The workbook is generated from the validated marts. No KPI is typed by hand.
Only the light-blue input cells are editable; every derived value is a formula.

## Build contract

- Module: `excel_models/build_excel_model.py`
- Command: `python -m excel_models.build_excel_model`
- Output: `excel_models/driver_economics_model.xlsx`
- Inputs:
  - `data/processed/marts/zone_scores.csv`
  - `data/processed/marts/platform_economics.csv`
  - `data/processed/marts/unit_economics.csv`
  - `data/processed/marts/take_rate_sensitivity.csv`
  - `data/processed/marts/tlc_min_pay_sensitivity.csv`
  - `data/processed/kpi_snapshot.json`
  - `data/processed/data_quality_audit.json`
- Freshness gate: `excel_models/_wait.py` blocks until `zone_scores.csv`
  contains `is_nyc_zone`. It checks once, then every 60 seconds, up to 25 checks
  (1,500 seconds). Missing marts or a late schema produce a non-zero exit.
- Recalculation: `fullCalcOnLoad` is set, so Excel calculates the formulas when
  the workbook opens. openpyxl writes formulas without cached values.

## Sheet map

| # | Sheet | Contents | Controls / formulas |
|---|-------|----------|---------------------|
| 1 | `Cover` | Title, prepared-by, data and analysis windows, generated stamp, pipeline version, four-source provenance box, internal navigation index | Seven internal hyperlinks |
| 2 | `Executive Dashboard` | Ten KPI tiles (2 rows x 5) from `kpi_snapshot.json`; bar chart of driver pay by platform; column chart of net hourly income by vehicle at 40 h/week | Static KPI values; chart inputs written visibly at the bottom |
| 3 | `Unit Economics` | One block per weekly-hours level (20, 30, 40, 50, 60) and three vehicle types (ICE, EV, TLC lease) | `net/h = gross - variable - fixed`; `net/week = net/h * hours-cell`; `net/year = net/week * 50` |
| 4 | `Take-Rate Matrix` | 7 x 7 surface: rows take rate 15-45%, columns utilisation 45-75%, cells net hourly USD from the mart; red-gold-green scale; +5 pp shock block | Shock uses live formulas for gross booking, variable cost, net under base and shocked take rate, and hourly / weekly / annual impact |
| 5 | `TLC Min Pay` | The floor identity, three published rate schedules with coverage, a hypothetical-rate calculator, and a typical-trip comparison | Inputs are per-minute and per-mile cells (light blue, bordered); floor, headroom, implied hourly, published-floor comparison and per-schedule typical-trip floors are formulas |
| 6 | `Zone Ranking` | Top 40 eligible NYC zones with rank, zone, borough, trips, driver pay, deadhead minutes, earnings per working hour and composite score | Autofilter, frozen header, data bar on composite score |
| 7 | `Data Quality` | Rows in, rows retained, retention rate, unknown-zone trips, and the full `cleaning.waterfall` table | Values only; RETAINED row highlighted |
| 8 | `Assumptions & Sources` | Every modelling assumption with category, value, unit, evidence class, rationale and source | Values only; evidence colour-coded |

## Formula conventions

- Currency: `"$"#,##0.00`; large totals `"$"#,##0`.
- Percent: `0.0%`; integers `#,##0`.
- Unit-data inputs are written at the precision published by the mart (two
  decimals for hourly costs). Weekly and annual formulas therefore may differ
  from the mart's unrounded `net_weekly_usd` by a few cents. The workbook is
  internally consistent; the mart remains the authoritative unrounded record.
- No formula crosses sheets and no formula can produce `#REF!`.
- `net_annual` uses 50 working weeks, a documented convention.

## Evidence classes on `Assumptions & Sources`

- **Measured** — computed from the trip marts or `kpi_snapshot.json`.
- **Regulatory** — published TLC minimum-pay rule.
- **Regulatory assumption** — the utilisation figure used to gross up the
  per-trip floor.
- **Market estimate** — documented NYC market input (fuel, insurance,
  depreciation, lease), not observed in the trip records.
- **Derived** — arithmetic on another assumption row.
- **Model output** — read back from `unit_economics.csv`.
- **Modelling convention** — a structural choice of this model.

The sheet deliberately separates measured revenue from market cost estimates so
a reader can replace a cost assumption without touching data-derived KPIs.

## Visual system

- Palette: deep navy `#14213D`, slate `#2B3A55`, accent gold `#C9A227`, light
  grey `#F2F3F5`, positive green `#1B7F5A`, negative red `#A4303F`.
- Fonts: Georgia for titles, Calibri for body and tables.
- Gridlines are off on every sheet; tables use navy headers, white text,
  hairline rules and restrained zebra banding.
- Every sheet carries a footer with the pipeline version and run date.

## Verification contract

`python -m excel_models.build_excel_model` must return exit code 0 and print
each sheet with its row, column and formula counts. A verification pass must
confirm:

- all eight sheets exist in the order above;
- no cell contains `#REF!` or a bare `nan` token;
- formula cells really contain formulas (expected: 61);
- every formula reference points at a non-empty cell;
- the workbook opens with gridlines hidden and footers present.

## Relationship to the companion workbook

`nyc_tlc_analytics_workbook.xlsx` is the descriptive companion. This model
sheet is the scenario layer: it owns the input cells and forward-looking
sensitivity, while the analytics workbook owns the distributions, concentration
curves and descriptive cuts.
