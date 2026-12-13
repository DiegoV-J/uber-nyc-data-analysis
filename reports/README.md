# `reports/` — executive publishing engine

Turns the real-data marts into a bilingual, investment-bank-grade PDF report.
Nothing here invents a number: every figure and table is generated from the
pipeline artefacts, and the build fails rather than print a stale or missing
value.

```
reports/
├── __init__.py                  # package marker + engine version
├── _wait.py                     # freshness gate: block until the marts are rebuilt
├── chart_style.py               # shared matplotlib/seaborn corporate style
├── generate_charts.py           # 12 figures → assets/*.pdf (vector) + *.png (300 dpi)
├── generate_report.py           # Jinja2 → LaTeX → tectonic → PDF
├── latex_templates/
│   ├── preamble.tex             # packages, fonts, colours, boxes, headings, header/footer
│   ├── executive_report_en.tex  # English body (Jinja2 template)
│   ├── executive_report_es.tex  # Spanish body (Jinja2 template)
│   └── build/                  # rendered .tex, .log and compiled .pdf (generated)
├── assets/                      # the 12 figures (generated)
├── NYC_TLC_Executive_Report.pdf
└── NYC_TLC_Informe_Ejecutivo.pdf
```

## Build

```powershell
$env:PYTHONPATH = (Get-Location).Path

python -m reports.generate_charts                  # figures only
python -m reports.generate_report --lang both      # figures + both PDFs
python -m reports.generate_report --lang en --skip-charts   # recompile English only
python -m reports.generate_report --charts-only    # alias for the first command
python -m reports.generate_report --keep-build     # keep .aux/.out/.log
```

Equivalent make target: `make build-latex-report`.

`python reports/generate_report.py --lang both` also works: the module bootstraps
its own package path.

## Data contract

| Input | Used for |
|---|---|
| `data/processed/marts/*.csv` | every table and most figures |
| `data/processed/kpi_snapshot.json` | KPI tiles, prose figures, assumptions stamp |
| `data/processed/data_quality_audit.json` | waterfall, quality rules, retention, contract status |
| `data/processed/marts/marts_manifest.json` | mart inventory (appendix) |
| `data/processed/marts/weather_hourly.parquet` | weather elasticity and source table |
| `data/processed/marts/weather_impact.json` | published elasticity (β, SE, R², n) |
| `data/processed/marts/markov_transition_matrix.parquet` | edge count quoted in §4 |
| `data/lookup_tables/taxi_zones.geojson` | 263 polygons for the choropleth |
| `data/lookup_tables/taxi_boroughs.geojson` | borough outlines |
| `data/lookup_tables/taxi_zone_centroids.csv` | top-5 callouts |

### Freshness gate (`_wait.py`)

The pipeline may still be writing when the report starts. Three witnesses are
required before anything is rendered:

1. `zone_scores.csv` has the `is_nyc_zone` column (only the new SQL produces it);
2. the file holds at least 260 data rows (pandas writes the header long before the
   body — a six-row file is a mart in flight);
3. the file size and mtime are unchanged across a 3-second interval.

The gate probes once a minute for up to 25 attempts (25 minutes) and then aborts
with the file, the expected column and the row count actually seen.

## Design decisions

* **Jinja2 delimiters are `<< >>`** (blocks `<% %>`). LaTeX is made of braces;
  using `{{ }}` would make every table a parsing hazard.
* **`latex_escape` is character-by-character**, so an escaped backslash is never
  escaped twice. Every injected string passes through it; numbers never do.
* **Number filters are language-aware**: `int`, `num`, `num1`–`num3`, `usd`,
  `usd2`, `pct`, `pct2`, `pct3`. English prints `95,572,345` / `$54.16`; Spanish
  prints `95.572.345` / `54,16 USD`. Inside `siunitx` `S` columns the generator
  writes plain dot-decimal numbers and lets `siunitx` apply the locale.
* **Percentage units are asserted, not assumed**: `pct_cell()` only accepts a
  fraction in `[0, 1]`, because `service_comparison` stores shares as fractions
  while `kpi_snapshot` stores percentages. A wrong unit now raises instead of
  printing `0.3`.
* **Fonts are TeX Gyre Termes / Heros addressed by filename** (`texgyretermes-regular.otf`),
  so the build does not depend on fonts installed on the host.
* **Floats are placed with `[htbp]` plus `placeins` + `needspace` barriers**, so a
  table never drifts past its own subsection and no heading is left orphaned.
* **`preamble.tex` is both `\input`-able and standalone**: with `\DSHBodyMode`
  undefined it issues `\documentclass` and typesets a one-page smoke test;
  `tectonic -X compile latex_templates/preamble.tex` verifies the toolchain.
* **Verification is part of the build**: PDF magic bytes, ≥ 12 pages, the
  total-trips figure found in the extracted text (via `pypdf`), no `<<`, `\VAR{`,
  `None`, `nan`, `NaN`, `{:.2f}` or `??` in the rendered source, and no "undefined
  reference" warnings in the log. A failed compile never overwrites the previous
  PDF.

## Figures (`assets/`)

The figure set is **localised per edition**: English in `assets/`, Spanish in
`assets/es/`, identical basenames. Every user-visible string (suptitle, subtitle,
panel titles, axis labels, legends, annotations, source footnote) lives in the
`STRINGS` table in `generate_charts.py`; units, tick numbers, file paths and
acronyms are deliberately not translated.

```powershell
python -m reports.generate_charts --lang en     # assets/*.pdf|png
python -m reports.generate_charts --lang es     # assets/es/*.pdf|png
python -m reports.generate_charts --lang both   # both sets
```

`executive_report_es.tex` sets `\graphicspath{{../../assets/es/}...}`; the English
body keeps `assets/`. `generate_report.py` refuses to build a language whose
figure set is missing, so an edition can never silently inherit the other
language's pictures.

| File | Content | Section |
|---|---|---|
| `fig01_zone_choropleth` | 263-zone WGS84 choropleth: earnings/h and deadhead | 4 |
| `fig02_pay_violin` | hourly pay distribution, HVFHV/Yellow × peak/off-peak | 3 |
| `fig03_heatmap_hour_dow` | 7×24 speed and implied hourly income | 6 |
| `fig04_take_rate_surface` | net income over take rate × utilisation | 5 |
| `fig05_weather_elasticity` | precipitation vs demand, raw + within-transformed | 6 |
| `fig06_pareto_zones` | cumulative driver-pay concentration | 4 |
| `fig07_platform_bars` | pay, take rate, implied hourly by platform | 3 |
| `fig08_vehicle_economics` | ICE/EV/lease net hourly and break-even | 5 |
| `fig09_deadhead_vs_demand` | deadhead vs pickups per hour | 4 |
| `fig10_daily_demand` | daily trips with precipitation | 6 |
| `fig11_retention_waterfall` | cleaning rejection waterfall | 2 |
| `fig12_before_after_bias` | synthetic-era claim vs real ranking | 2 |

Each figure is written as a vector PDF (primary, used by LaTeX) and a 300 dpi PNG
(review and slide reuse).

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `MartsNotReadyError` | The pipeline is still running or failed. Re-run `python run_pipeline.py all`. |
| `tectonic was not found` | Install tectonic or put it on `PATH`. |
| `File 'preamble.tex' not found` | The preamble is copied next to the rendered body by `render_document`; do not compile `build/*.tex` from another directory. |
| Figures missing in the PDF | Build with charts enabled, or run `python -m reports.generate_charts --lang <en\|es>` first and then `--skip-charts`. |
| `UndefinedError: 'X' is undefined` | A template variable is missing from `build_context()`; add it there rather than editing the template. |
