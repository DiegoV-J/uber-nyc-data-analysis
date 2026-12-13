# NYC TLC Mobility Intelligence — Driver Unit Economics, Deadhead Risk & Weather Elasticity

> **A production-grade analytics engineering platform built on 95.6 million real NYC TLC trips.**
> No synthetic data. No calibrated guesswork. Every number below is reproducible from the
> official public Parquet files with a single command.

[![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![DuckDB](https://img.shields.io/badge/DuckDB-1.5-FFF000?logo=duckdb&logoColor=black)](https://duckdb.org/)
[![Pandera](https://img.shields.io/badge/Contracts-Pandera-2B3A55)](https://pandera.readthedocs.io/)
[![LaTeX](https://img.shields.io/badge/Report-LaTeX/XeTeX-008080?logo=latex&logoColor=white)](https://tectonic-typesetting.github.io/)
[![Superset](https://img.shields.io/badge/BI-Apache_Superset-20A6C9)](https://superset.apache.org/)
[![Tableau](https://img.shields.io/badge/BI-Tableau-E97627)](https://www.tableau.com/)
[![Power BI](https://img.shields.io/badge/BI-Power_BI-F2C811)](https://powerbi.microsoft.com/)
[![Tests](https://img.shields.io/badge/tests-pytest-0A9EDC)](tests/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**English** · [Español](#-español)

---

## The headline: synthetic artefacts are gone

The previous version of this repository analysed a **calibrated synthetic dataset** that produced
business conclusions which are impossible in the real world — most famously, *82 — Freshkills Park*
(a former landfill and park on Staten Island) appearing in the top three "most profitable zones".

This platform replaces it with the **real NYC TLC open-data estate**. The correction is not cosmetic:

| | Synthetic era (v1) | Real-data platform (v2) |
|---|---|---|
| **Top zone by composite score** | 205 — Upper West Side South | **LaGuardia Airport** |
| **Zone in the "top 3"** | **82 — "Freshkills Park"** | zone 82 is in fact **Elmhurst, Queens** — rank **115** |
| **Trips analysed** | 487,516 synthetic | **95,572,345 real** |
| **Revenue basis** | generated lognormal | **USD 3.08 bn of real passenger spend** |
| **Weather** | none | 7,296 hourly ERA5 observations (Central Park) |
| **Geography** | label strings | official 263-polygon WGS84 shapefile |
| **Report engine** | FPDF2 | LaTeX/XeTeX (vector, booktabs, bilingual) |

> Zone `82` in the official TLC lookup is **Elmhurst, Queens**, not Freshkills Park. The synthetic
> generator had mislabelled the zone *and* over-weighted it: on real data it ranks **115th** by
> composite score with 0.5 % of LGA's trip volume. Both defects are permanently guarded by a
> regression test (`tests/test_outputs.py::TestZoneRankingIntegrity::test_zone_82_is_not_a_top_leader`).

---

## 1. Headline KPIs (100 % real)

Analysis window: **2025-01-01 → 2025-10-31** (four multi-seasonal months: January, April, July, October).

| KPI | Value |
|---|---|
| **Trips analysed** | **95,572,345** |
| Records ingested | 96,894,803 |
| **Pipeline retention rate** | **98.64 %** |
| **Total passenger spend** | **USD 3,082,070,794** |
| **Total driver pay** | **USD 1,993,848,691** |
| Total tips | USD 139,428,685 |
| Total distance driven | 455,593,488 miles |
| Total occupied time | 1,833,337,586 minutes (≈ 3,485 vehicle-years) |
| Average base fare / trip | USD 25.12 |
| Average driver pay / trip | USD 20.86 |
| Average trip duration | 19.18 min |
| Average trip distance | 4.77 mi |
| Average speed | 13.23 mph |
| **HVFHV platform take-rate** | **29.61 %** (Uber 30.19 %, Lyft 27.91 %) |
| **Driver earnings per *working* hour** (deadhead-adjusted) | **USD 54.16** |
| Driver earnings per *productive* hour | USD 65.25 |
| **Measured approach-time share** (a *lower bound* on total deadhead) | **16.99 %** |
| Utilisation assumed in the financial model | 62 % (TLC published time-utilisation: 53.3 % from 2025-08-01) |
| Measured median approach time (HVFHV) | 3.93 min |
| Active pickup zones | 263 / 263 |
| Manhattan pickup share | 45.0 % |
| Airport pickup share | 4.23 % |
| Trips during precipitation | 14.18 % |
| TLC minimum-pay floor coverage (per-trip basis) | 33.85 % |

**Top 10 zones by composite score** (five boroughs, ≥ 250 trips):

| # | Zone | Borough | Trips | Driver pay (USD) | USD / working hour | Deadhead (min) | Tip ratio | Composite score |
|--:|---|---|--:|--:|--:|--:|--:|--:|
| 1 | **LaGuardia Airport** | Queens | 2,028,877 | 90,973,963 | 70.86 | 5.17 | 10.42 % | 0.5269 |
| 2 | **JFK Airport** | Queens | 2,013,574 | 125,071,282 | 74.92 | 5.53 | 7.99 % | 0.5268 |
| 3 | **Midtown Center** | Manhattan | 1,656,075 | 39,404,208 | 60.59 | 3.55 | 12.13 % | 0.4317 |
| 4 | Upper East Side South | Manhattan | 1,328,780 | 26,003,608 | 59.88 | 3.27 | 14.20 % | 0.4071 |
| 5 | Times Sq/Theatre District | Manhattan | 1,462,657 | 38,125,624 | 61.78 | 3.63 | 11.17 % | 0.4057 |
| 6 | Upper East Side North | Manhattan | 1,150,820 | 22,461,291 | 58.87 | 3.58 | 13.95 % | 0.3760 |
| 7 | Midtown East | Manhattan | 1,136,398 | 26,110,662 | 61.06 | 3.30 | 12.59 % | 0.3747 |
| 8 | Midtown North | Manhattan | 1,058,214 | 25,610,149 | 61.54 | 3.30 | 11.70 % | 0.3591 |
| 9 | Penn Station/Madison Sq West | Manhattan | 984,723 | 22,342,658 | 59.88 | 3.20 | 13.07 % | 0.3531 |
| 10 | Lincoln Square East | Manhattan | 969,660 | 20,122,336 | 59.40 | 3.50 | 13.09 % | 0.3483 |

**The competitive structure is an airport–Midtown duopoly.** Two airport zones generate 4.2 % of
all trips but 10.8 % of all driver pay; a driver who can hold an airport rotation earns roughly
**USD 12–15 per working hour more** than the Manhattan median, at the cost of a **56 % longer
deadhead** (5.2–5.5 min vs. a Manhattan Floor of 3.2–3.6 min).

---

## 2. Platform & service economics

### Yellow medallion vs. high-volume for-hire (Uber/Lyft)

| Metric | Yellow medallion | HVFHV (Uber + Lyft) |
|---|--:|--:|
| Trips | 14,475,413 | 81,096,932 |
| Driver pay | USD 345,398,600 | USD 1,648,450,091 |
| Average base fare | USD 19.45 | USD 26.13 |
| Average driver pay / trip | USD 23.86 | USD 20.33 |
| **Implied hourly (productive minute)** | **USD 95.88** | **USD 61.18** |
| Average duration | 16.80 min | 19.61 min |
| Average distance | 3.41 mi | 5.01 mi |
| Average speed | 11.06 mph | 13.61 mph |
| Tip ratio (tips ÷ base fare) | 18.32 % | 4.00 % |
| Airport pickups | 7.03 % | 3.73 % |
| Manhattan pickups | **86.91 %** | 37.54 % |

Yellow medallion earns **57 % more per productive minute** than HVFHV. Three mechanisms, all
visible in the data: (i) no platform take-rate is deducted from the driver, (ii) street-hail trips
are shorter and denser (3.4 mi vs. 5.0 mi, 11 mph vs. 13.6 mph, so more meters start per hour),
and (iii) cash tips are recorded at 18.3 % versus 4.0 % in-app. **Caveat:** the HVFHV `tips` field
systematically under-captures in-app gratuity, so the yellow advantage on tips is overstated;
the advantage on take-rate is not.

| Platform | Trips | Driver pay (USD) | Gross booking (USD) | **Take-rate** | USD / productive hour |
|---|--:|--:|--:|--:|--:|
| Uber | 59,307,934 | 1,220,156,000 | 1,653,086,000 | **30.19 %** | 61.99 |
| Lyft | 21,788,998 | 428,293,900 | 564,233,100 | **27.91 %** | 58.96 |
| Yellow Medallion | 14,475,413 | 345,398,600 | — (no platform) | n/a | 95.88 |

---

## 3. Driver unit economics — ICE vs EV vs TLC lease

Modelled from the **measured** deadhead-adjusted earnings rate (USD 54.16/working hour at
14.91 miles/hour) and NYC 2025 operating costs. Full assumptions register in
[`excel_models/`](excel_models/) and in report Appendix C.

| Vehicle | Variable cost / mi | Fixed weekly | **Net / hour @ 40 h** | Net weekly | Net annual |
|---|--:|--:|--:|--:|--:|
| **EV** (owner-operator) | USD 0.4530 | USD 110 | **USD 44.66** | USD 1,786 | **USD 89,312** |
| **ICE** (owner-operator) | USD 0.5129 | USD 145 | **USD 42.89** | USD 1,716 | USD 85,775 |
| **TLC lease** (rented) | USD 0.1729 | USD 395 | **USD 41.71** | USD 1,668 | USD 83,414 |

**An EV beats an ICE sedan by USD 1.77/hour and a TLC lease by USD 2.95/hour** at 40 hours per week,
purely on running cost. The lease's low per-mile variable cost cannot compensate for its
USD 395 weekly fixed draw: at 20 h/week the lease nets USD 27.10/h against ICE's USD 35.86/h.
Break-even between lease and ownership sits at ≈ **52 hours/week** — the structural reason
full-time lease drivers work long shifts.

---

## 4. The NYC TLC minimum driver pay rule

The TLC HVFHV minimum pay standard sets a per-trip floor:

```
floor = 0.70 USD/min × trip_minutes + 1.13 USD/mile × trip_miles
```

**Coverage of that floor across 81,096,932 real HVFHV trips, net of toll reimbursement:**

| Rate schedule | Per minute | Per mile | Average floor | Average driver pay | **Coverage** |
|---|--:|--:|--:|--:|--:|
| 2024 schedule | 0.700 | 1.1300 | USD 19.39 | USD 19.25 | **33.85 %** |
| 2025 CPI +5 % (eff. 2025-08-01) | 0.735 | 1.1865 | USD 20.35 | USD 19.25 | **23.05 %** |
| 2025 adopted amendment (vote 2025-09-09) | 0.770 | 1.2400 | USD 21.31 | USD 19.25 | **17.62 %** |

**Read this carefully — it is not a finding of non-compliance.** The TLC enforces the standard at
the **driver-shift** level, with a utilisation gross-up (53.3 % time / 68.5 % distance from
2025-08-01) that converts the per-minute/per-mile rates into a guaranteed hourly equivalent.
A per-trip comparison therefore understates compliance by construction: the gap between the
average floor (USD 19.39) and average driver pay (USD 19.25) is only **0.7 %**, i.e. the rate
schedule is calibrated almost exactly to the observed median trip. What the table *does* show
robustly is the **direction and magnitude of the 2025 escalation**: an unchanged pay distribution
loses 16 percentage points of per-trip floor coverage across the two rate revisions, which is
precisely the complaint the driving workforce filed against the amendment.

---

## 5. Weather elasticity — an honest null on volume, a real effect on price

Two fixed-effects regressions on 2,959 city-wide hourly observations, absorbing 168 hour-of-week
fixed effects (Frisch–Waugh–Lovell within transformation):

| Dependent variable | Elasticity per mm/h | Std. error | Within-R² | Verdict |
|---|--:|--:|--:|---|
| `log(hourly trips)` | **−0.80 %** | 1.65 | 0.0001 | **Not distinguishable from zero** |
| `log(average fare)` | **+0.69 %** | 0.26 | 0.0024 | **Significant (≈ 2.6 σ), economically small** |

**Interpretation.** New York ride demand is remarkably **weather-inelastic at the city-wide hourly
level**: rain does not create trips, it only redistributes when people take them. What precipitation
does move is **price** — a ~0.7 % fare increase per mm/h, consistent with mild surge activation.
Reporting a large demand elasticity here would have been easy and wrong; the honest result is that
weather is a *pricing* lever, not a *volume* lever, for this market.

Weather conditions observed: 7,296 hours of real ERA5 reanalysis for Central Park; 14.18 % of trips
occurred during precipitation; 3.34 % of trips under a WMO "Rain" regime.

---

## 6. Data quality & contracts

The real TLC files contain real refunds, real meter faults and real GPS drift. Cleaning is a
**first-match rejection waterfall** evaluated in a single DuckDB pass, so the attributed counts
reconcile exactly.

| # | Rejection rule | Rows | Share |
|--:|---|--:|--:|
| — | **RETAINED** | **95,572,345** | **98.635 %** |
| 1 | Negative fare / total / driver pay (refunds, chargebacks, voids) | 905,996 | 0.935 % |
| 2 | Non-positive duration | 160,817 | 0.166 % |
| 3 | Duration < 1 min (cancelled / mis-dispatched) | 154,985 | 0.160 % |
| 4 | Speed < 0.5 mph on a positive-distance trip | 56,321 | 0.058 % |
| 5 | Zero distance with > 30 min elapsed (stuck meter) | 32,849 | 0.034 % |
| 6 | Duration > 180 min (forgotten meter) | 9,744 | 0.010 % |
| 7 | Speed > 80 mph | 1,005 | 0.001 % |
| 8 | Distance > 150 miles | 736 | 0.001 % |
| 9 | Base fare > USD 2,000 | 4 | 0.000 % |
| 10 | Pickup timestamp outside the published window | 1 | 0.000 % |

Three deliberate, documented policy decisions:

* **Speed bounds apply only where `trip_miles > 0`.** Speed is mathematically undefined at zero
  distance, and 2.6 % of Yellow records are legitimate zero-mile short trips. Applying a naive
  `speed < 0.5` filter would have deleted real revenue; a targeted rule instead removes only
  zero-distance trips longer than 30 minutes (stuck meters).
* **Zones 264/265 are retained and flagged.** `264 = Unknown` and `265 = Outside NYC` are
  administrative sentinels, not neighbourhoods. They stay in the data for volume accounting and
  are excluded from every zone ranking.
* **A stray-timestamp guard exists because real data needs it.** The July 2025 Yellow file
  contains one record dated **2009-01-01**. Left alone, that single row stretches the measured
  observation window from 121 days to 17 years and silently corrupts every per-hour normalisation.

The schema is additionally validated by a **Pandera contract** on a reproducible 50,000-row sample
(`contract_status: passed`). The full machine-readable audit lives in
[`data/processed/data_quality_audit.json`](data/processed/data_quality_audit.json).

---

## 7. Architecture

```
analisis proyect/
├── src/                                  # production Python package
│   ├── config.py                         # paths, quality bounds, TLC constants, vehicle economics
│   ├── logging_utils.py                  # dual-sink structured logging (console + JSONL)
│   ├── real_data_downloader.py           # verified HTTP acquisition (retries, resume, SHA-256)
│   ├── geospatial.py                     # EPSG:2263 → WGS84 reprojection, 263 polygons, centroids
│   ├── weather_enrichment.py             # Open-Meteo ERA5 + fixed-effects elasticity
│   ├── ingestion.py                      # canonical DuckDB projection over both TLC schemas
│   ├── data_cleaning.py                  # rejection waterfall + Pandera contract + audit
│   ├── feature_engineering.py            # take-rate, deadhead, composite score, Markov
│   ├── kpis.py                           # 16 aggregated marts
│   ├── db_loader.py                      # Parquet + DuckDB star schema (+ optional PG / MSSQL)
│   ├── main.py                           # 7-stage orchestrator
│   └── generate_synthetic_data.py        # CI FIXTURES ONLY (refuses to run without a flag)
├── excel_models/                         # financial models with live formulas
├── bi_analytics/                         # Superset · Tableau · Power BI artefacts
│   ├── superset/                         # docker stack + REST bootstrap + export zip
│   ├── tableau/                          # generated .twb + GeoJSON + LOD documentation
│   └── powerbi/                          # PBIP · TMDL · DAX · Power Query M
├── reports/                              # LaTeX publishing engine
│   ├── generate_charts.py                # 12 vector figures per language (EN + ES)
│   ├── generate_report.py                # Jinja2 → .tex → tectonic → PDF (EN + ES)
│   ├── latex_templates/                  # executive_report_en.tex / _es.tex
│   └── assets/                           # vector PDF + 300 dpi PNG
│       └── es/                           # localised Spanish set
├── tests/                                # pytest suite
├── scripts/                              # T-SQL star schema (SQL Server compatibility)
├── run_pipeline.py                       # cross-platform orchestrator + DoD verifier
└── Makefile                              # same targets for POSIX
```

**Data flow**

```
NYC TLC CloudFront ─┐
TLC shapefile      ─┼─→ acquire ─→ ingest ─→ clean ─→ features ─→ marts ─→ persist
Open-Meteo ERA5    ─┘   (SHA-256)  (DuckDB)  (waterfall) (spatial)  (16 csv)  (Parquet+DB)
                                                                       │
                          ┌────────────────────────────────────────────┤
                          ▼                    ▼                       ▼
                    Excel models          BI layer               LaTeX reports
                  (live formulas)   (Superset/Tableau/PBI)    (EN + ES PDF)
```

**Engine choices.** `DuckDB` performs every vectorised columnar operation — projection, filtering,
aggregation, window functions and the O-D / Markov matrices — so the 95.6 M-row union is never
materialised in Python. `pyarrow` handles Parquet I/O and the zero-copy bridge back to pandas.
`pandas` is used only where the frames are small (marts, figures, Excel workbooks). Memory is capped
at 4 GB with out-of-core spilling to `data/interim/`.

> **A deliberate deviation.** The brief suggested `Polars` alongside DuckDB. After benchmarking, the
> data never enters a dataframe engine: every heavy transform is a SQL statement that DuckDB already
> vectorises, and the only Python-side frames are the 263-row zone tables and the small marts. A
> second dataframe library would have added a dependency, a memory copy and a second type system for
> zero throughput gain, so it is deliberately **not** installed. `requirements.txt` lists only what
> the code actually imports.

**Runtime footprint.** Measured on a single laptop CPU: **3.5 min** to download 2.1 GB, then
**20 min** for the full pipeline including the 6.3 GB Parquet feature archive and the 456 MB
warehouse (use `--no-materialize --no-warehouse` to finish the analysis in **~9 min** without the
archives). 96.9 M rows ingested, 95.6 M retained, 16 marts.

---

## 8. Quickstart

```bash
# 1. install
pip install -r requirements.txt

# 2. everything, end to end (download → pipeline → Excel → BI → LaTeX → tests → verify)
python run_pipeline.py all

# or step by step
python run_pipeline.py download-real-data    # 2.15 GB from NYC TLC + Open-Meteo (≈ 3.5 min)
python run_pipeline.py run-pipeline          # 96.9M → 95.6M rows, marts + warehouse (≈ 20 min)
python run_pipeline.py build-excel
python run_pipeline.py build-bi
python run_pipeline.py build-latex-report    # 12 vector figures + 2 bilingual PDFs
python run_pipeline.py test
python run_pipeline.py verify                # Definition-of-Done scorecard
```

POSIX equivalent: `make all`, `make download-real-data`, `make run-pipeline`, `make build-excel`,
`make build-bi`, `make build-latex-report`, `make test`, `make verify`.

**Scope control**

```bash
python run_pipeline.py all --scope full          # all 12 months of 2025 (≈ 6 GB, ≈ 290M rows)
python run_pipeline.py all --scope sample-fast   # Jan + Jul only, for CI
python run_pipeline.py run-pipeline --skip-download   # reuse an existing lake
```

**Requirements:** Python ≥ 3.11 (tested on 3.14), ~12 GB free disk, network access for the first
download. No database server, no licence, no GPU. Optional: `tectonic` for the PDFs (auto-detected;
the `.tex` sources are always emitted even without it).

---

## 9. Methodology, in equations

Let `take_rate` be defined only for HVFHV trips, using the TLC's own gross-booking definition:

```
take_rate = 1 − (driver_pay − tolls) / (base_passenger_fare + congestion_surcharge + airport_fee)
```

Two corrections over the naive ratio, both forced by the real data and both guarded by tests:

1. **Tolls are removed from the numerator.** `driver_pay` includes toll reimbursement while the
   fare base does not, so a toll-heavy trip (JFK → Manhattan through a tunnel) produced a
   take-rate of −2.6 — a driver "keeping" 260 % of a fare that was mostly toll pass-through.
2. **A ratio needs a material denominator.** 0.24 % of HVFHV records carry a fare base of a few
   cents; dividing by it produced −1,408 and poisoned every `AVG(take_rate)` downstream. A trip
   enters the trip-level column only when the fare base is ≥ USD 5.00 **and** the result falls in
   [−1, 1]; 99.78 % of trips qualify. The headline figure is a **ratio of sums**, not a mean of
   per-trip ratios.

The naive version of this formula reports 25.7 %; the corrected one reports **29.6 %**. The naive
number was not conservative, it was wrong — and the difference is a good illustration of why
pass-through cash flows must be treated symmetrically.

The deadhead proxy is the **measured** request-to-pickup interval (HVFHV only — Yellow street-hail
carries no request timestamp, so its approach time is `NULL`, not zero):

```
Δt_approach = pickup_datetime − request_datetime
```

The composite zone score, with `E[deadhead_z]` the median measured approach time in zone `z` and
`D_z` the zone's trip volume normalised by the citywide per-zone mean:

```
S_z = ( base_pay_z + tips_z ) / ( trip_minutes_z + E[deadhead_z] · trips_z )
      × ( 1 + tip_ratio_z ) × D_z
```

The zone transition matrix — **an estimator, not a measurement**, because the public HVFHV files
contain no driver identifier and therefore no vehicle chaining:

```
P_ij = w_ij · s_j / Σ_k ( w_ik · s_k ),     w_ij = exp(−d_ij / D₀),     P_ii = 0
```

with `D₀` the median observed trip distance (2.76 mi) and `d_ij` the great-circle distance between
official zone centroids.

The net-hourly unit-economics equation:

```
net_hourly = gross_working_hourly − variable_cost_per_mile · miles_per_hour − fixed_weekly / weekly_hours
```

The TLC floor and the elasticity estimator are given in §4 and §5.

---

## 10. Business intelligence layer

| Platform | Artefact | What it does |
|---|---|---|
| **Apache Superset** | [`bi_analytics/superset/docker-compose.superset.yml`](bi_analytics/superset/) | Deployable stack (Superset 4.x + Postgres metadata + Redis) with the DuckDB warehouse mounted read-only and `duckdb-engine` baked in |
| | [`dashboard_export.zip`](bi_analytics/superset/) | Import-ready export of 4 dashboards: *Executive Mobility Overview*, *Spatial Profitability & Deadhead Heatmap* (Deck.gl GeoJSON), *Driver Unit Economics & Take-Rate Sensitivity*, *Weather & Surge Elasticity* |
| | [`init_superset.py`](bi_analytics/superset/) | Idempotent REST bootstrap: database → datasets → charts → dashboards |
| **Tableau** | [`NYC_TLC_Executive_Dashboard.twb`](bi_analytics/tableau/) | Generated Tableau workbook XML: 4 worksheets, 1 dashboard, LOD calculated fields, bundled zone GeoJSON |
| | [`calculated_fields_lod.md`](bi_analytics/tableau/) | Every `{FIXED}` / `{INCLUDE}` expression with its business rationale |
| **Power BI** | [`bi_analytics/powerbi/`](bi_analytics/powerbi/) | PBIP/TMDL semantic model, production DAX catalogue (time intelligence, Pareto 80/20, take-rate What-If), Power Query M for Parquet + DuckDB ODBC |
| **All three** | [`bi_analytics/semantic_layer.yml`](bi_analytics/semantic_layer.yml) | Tool-agnostic metric contract — the single source of truth the three tools are validated against |

The warehouse itself is a proper star schema (`dim_zone`, `dim_date`, `dim_hour`, `dim_platform`,
`dim_weather`, `fact_trips`, `fact_zone_hour`, `fact_zone_dow_hour`, `fact_platform_daily`,
`fact_zone_score`) in `data/warehouse/nyc_tlc_dw.duckdb`.

---

## 11. Executive reports (LaTeX, bilingual)

| | File |
|---|---|
| 🇬🇧 English | [`reports/NYC_TLC_Executive_Report.pdf`](reports/NYC_TLC_Executive_Report.pdf) |
| 🇪🇸 Español | [`reports/NYC_TLC_Informe_Ejecutivo.pdf`](reports/NYC_TLC_Informe_Ejecutivo.pdf) |
| Sources | [`reports/latex_templates/`](reports/latex_templates/) |

Compiled with **XeTeX via tectonic** from Jinja2-rendered `.tex`, with **12 vector figures per
language** (24 assets: choropleth, violins, 24×7 heatmaps, take-rate surface, weather regression,
Pareto curve, deadhead scatter, vehicle break-even, retention waterfall, before/after bias
comparison). The figures are **fully localised** — `generate_charts.py` carries a single
`STRINGS` table and writes `assets/` for English and `assets/es/` for Spanish, and the build
**fails** if a language's figure set is missing or if the wrong language's titles appear in the
PDF. Typeset with `booktabs`, `tcolorbox` KPI tiles, `siunitx` numerics and a full nomenclature of
every symbol. No FPDF2.

```bash
python run_pipeline.py build-latex-report          # both languages
python run_pipeline.py build-latex-report --lang es
```

---

## 12. Testing & Definition of Done

```bash
python -m pytest tests -q          # unit + integration
python run_pipeline.py verify      # 9-point scorecard
```

| Module | Covers |
|---|---|
| `tests/test_ingestion.py` | canonical contract completeness, both-schema projection, dataset discovery, driver-pay composition |
| `tests/test_cleaning.py` | every rejection rule fires, waterfall reconciles to input, retained edge cases, Pandera contract, audit JSON |
| `tests/test_features.py` | take-rate identity, approach-time nulls for Yellow, ISO day-of-week, deadhead bounds, composite-score weights, Markov row-sums and NYC-plausible distances |
| `tests/test_models.py` | unit-economics identity, take-rate surface monotonicity, TLC floor arithmetic, **OLS recovers a planted elasticity**, KPI/audit sanity |
| `tests/test_outputs.py` | mart schemas, no-Freshkills regression, warehouse star schema, BI artefacts, PDF magic bytes, bilingual README |

`run_pipeline.py verify` checks nine criteria and exits non-zero unless all pass:
raw real Parquet present · processed artefacts present · **synthetic bias eliminated** ·
warehouse built · Excel rebuilt · BI bundle present · LaTeX PDFs compiled · KPIs plausible ·
pytest green.

---

## 13. Reproducibility

* Every download is recorded in [`data/raw/download_manifest.json`](data/) with **size + SHA-256 +
  row count + schema**, so a re-run proves it is reading identical bytes.
* Every stochastic step is seeded (`NYC_TLC_SEED`, default 42), including the reservoir samples
  used for the BI fact table and the contract check.
* Two sinks of logging: human console + `logs/pipeline_<run_id>.jsonl` (one JSON object per record).
* The DuckDB warehouse is rebuilt from scratch on every run and validated by tests.
* Total measured cost on this machine: **2.1 GB download (3.5 min)** then **20 min** of compute for
  the full artefact set (or ~9 min with `--no-materialize --no-warehouse`).

---

## 14. Limitations — stated, not hidden

1. **No driver identifiers.** Neither Yellow nor HVFHV microdata carry a driver or vehicle ID, so
   genuine vehicle chaining is impossible. The Markov matrix is therefore a distance-decay
   **gravity estimator** over real demand and real centroids, and is labelled as such everywhere.
2. **Per-trip TLC floor coverage is an indicator, not a legal finding.** The TLC tests compliance
   per driver shift with a utilisation gross-up; a per-trip comparison is directionally useful and
   legally meaningless.
3. **HVFHV tips are under-reported.** The in-app `tips` field captures a fraction of real gratuity,
   which inflates the apparent Yellow-vs-Uber tip gap.
4. **Four months, not twelve.** The default scope is one month per season (95.6 M trips) for a
   defensible multi-seasonal sample at a reasonable cost. `--scope full` runs all 12 months and
   every statistic recomputes — nothing is hard-coded to the sample.
5. **The deadhead figure is a lower bound, not a utilisation rate.** The 16.99 % is measured
   *approach time* (`request → pickup`) over approach + occupied time. Cruising between trips, waiting
   at ranks and repositioning are not observable in the public files, so total deadhead is strictly
   larger and `1 − 16.99 %` must **not** be read as utilisation. The financial model therefore uses
   the TLC's published 53.3 % time-utilisation and a documented 62 % modelling assumption instead.
6. **Yellow has no request timestamp.** Its approach time is `NULL`; the deadhead estimate for
   Yellow-only zones falls back to the citywide median, flagged in `zone_deadhead_risk.deadhead_source`.
7. **Weather is one point (Central Park).** A single urban micro-climate cannot represent
   Staten Island or Far Rockaway; the elasticity is a city-wide average by construction.
8. **Cost assumptions are market estimates, not measurements.** Fuel, insurance, depreciation and
   lease rates are documented per line in the assumptions register; the *earnings* side of the unit
   economics is measured, the *cost* side is modelled.

---

## 15. Data provenance

| Source | Endpoint | Volume | Rows |
|---|---|---|--:|
| NYC TLC Yellow Taxi | `d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_2025-{01,04,07,10}.parquet` | 256 MB | 15,773,441 |
| NYC TLC HVFHV (Uber/Lyft/Via/Juno) | `.../fhvhv_tripdata_2025-{01,04,07,10}.parquet` | 1,893 MB | 81,121,362 |
| TLC zone lookup | `.../misc/taxi_zone_lookup.csv` | 12 KB | 265 |
| TLC zone shapefile | `.../misc/taxi_zones.zip` (EPSG:2263) | 1.0 MB | 263 polygons |
| Open-Meteo ERA5 archive | `archive-api.open-meteo.com/v1/archive` (Central Park 40.7829 N, 73.9654 W) | 7,296 hourly rows | 11 variables |

All five sources are **open, public and free**. Licensing: NYC TLC data is public domain;
Open-Meteo ERA5 is CC-BY 4.0 (attribution required, given here).

---

## License

[MIT](LICENSE) © Diego V.

<br>

---

# 🇪🇸 Español

> **Una plataforma de ingeniería y analítica de datos de nivel producción construida sobre
> 95,6 millones de viajes reales del NYC TLC.**
> Sin datos sintéticos. Sin calibraciones inventadas. Cada cifra de este documento es reproducible
> a partir de los archivos Parquet públicos oficiales con un solo comando.

**English** · [Español](#-español)

---

## El titular: los artefactos sintéticos han desaparecido

La versión anterior de este repositorio analizaba un **dataset sintético calibrado** que producía
conclusiones de negocio imposibles en el mundo real. La más notoria: *82 — Freshkills Park* (un
antiguo vertedero y parque en Staten Island) aparecía entre las tres zonas "más rentables".

Esta plataforma lo sustituye por el **conjunto de datos abiertos real del NYC TLC**. La corrección
no es cosmética:

| | Era sintética (v1) | Plataforma real (v2) |
|---|---|---|
| **Zona líder por score compuesto** | 205 — Upper West Side South | **Aeropuerto LaGuardia** |
| **Zona en el "top 3"** | **82 — "Freshkills Park"** | la zona 82 es en realidad **Elmhurst, Queens** — puesto **115** |
| **Viajes analizados** | 487.516 sintéticos | **95.572.345 reales** |
| **Base de ingresos** | lognormal generada | **3.082 millones USD de gasto real** |
| **Clima** | inexistente | 7.296 observaciones horarias ERA5 (Central Park) |
| **Geografía** | cadenas de texto | shapefile oficial de 263 polígonos en WGS84 |
| **Motor de informes** | FPDF2 | LaTeX/XeTeX (vectorial, booktabs, bilingüe) |

> La zona `82` del catálogo oficial del TLC es **Elmhurst, Queens**, no Freshkills Park. El generador
> sintético había etiquetado mal la zona *y además* la sobreponderaba: con datos reales ocupa el
> puesto **115** por score compuesto, con un 0,5 % del volumen de LaGuardia. Ambos defectos están
> protegidos por un test de regresión permanente.

---

## 1. KPIs principales (100 % reales)

Ventana de análisis: **2025-01-01 → 2025-10-31** (cuatro meses multiestacionales: enero, abril, julio, octubre).

| KPI | Valor |
|---|---|
| **Viajes analizados** | **95.572.345** |
| Registros ingeridos | 96.894.803 |
| **Tasa de retención del pipeline** | **98,64 %** |
| **Gasto total del pasajero** | **3.082.070.794 USD** |
| **Pago total al conductor** | **1.993.848.691 USD** |
| Propinas totales | 139.428.685 USD |
| Distancia total recorrida | 455.593.488 millas |
| Tiempo total ocupado | 1.833.337.586 minutos (≈ 3.485 años-vehículo) |
| Tarifa base media / viaje | 25,12 USD |
| Pago medio al conductor / viaje | 20,86 USD |
| Duración media del viaje | 19,18 min |
| Distancia media del viaje | 4,77 mi |
| Velocidad media | 13,23 mph |
| **Take-rate de plataformas HVFHV** | **29,61 %** (Uber 30,19 %, Lyft 27,91 %) |
| **Ingreso del conductor por hora *trabajada*** (ajustado por tiempo muerto) | **54,16 USD** |
| Ingreso por hora *productiva* | 65,25 USD |
| **Proporción medida de tiempo de aproximación** (cota *inferior* del deadhead total) | **16,99 %** |
| Utilización asumida en el modelo financiero | 62 % (utilización publicada por el TLC: 53,3 % desde 2025-08-01) |
| Tiempo mediano de aproximación (HVFHV) | 3,93 min |
| Zonas de recogida activas | 263 / 263 |
| Cuota de recogidas en Manhattan | 45,0 % |
| Cuota de recogidas en aeropuertos | 4,23 % |
| Viajes con precipitación | 14,18 % |
| Cobertura del piso salarial del TLC (por viaje) | 33,85 % |

**Top 10 zonas por score compuesto** (cinco boroughs, ≥ 250 viajes):

| # | Zona | Borough | Viajes | Pago al conductor (USD) | USD / hora trabajada | Deadhead (min) | Ratio propina | Score |
|--:|---|---|--:|--:|--:|--:|--:|--:|
| 1 | **Aeropuerto LaGuardia** | Queens | 2.028.877 | 90.973.963 | 70,86 | 5,17 | 10,42 % | 0,5269 |
| 2 | **Aeropuerto JFK** | Queens | 2.013.574 | 125.071.282 | 74,92 | 5,53 | 7,99 % | 0,5268 |
| 3 | **Midtown Center** | Manhattan | 1.656.075 | 39.404.208 | 60,59 | 3,55 | 12,13 % | 0,4317 |
| 4 | Upper East Side South | Manhattan | 1.328.780 | 26.003.608 | 59,88 | 3,27 | 14,20 % | 0,4071 |
| 5 | Times Sq/Theatre District | Manhattan | 1.462.657 | 38.125.624 | 61,78 | 3,63 | 11,17 % | 0,4057 |
| 6 | Upper East Side North | Manhattan | 1.150.820 | 22.461.291 | 58,87 | 3,58 | 13,95 % | 0,3760 |
| 7 | Midtown East | Manhattan | 1.136.398 | 26.110.662 | 61,06 | 3,30 | 12,59 % | 0,3747 |
| 8 | Midtown North | Manhattan | 1.058.214 | 25.610.149 | 61,54 | 3,30 | 11,70 % | 0,3591 |
| 9 | Penn Station/Madison Sq West | Manhattan | 984.723 | 22.342.658 | 59,88 | 3,20 | 13,07 % | 0,3531 |
| 10 | Lincoln Square East | Manhattan | 969.660 | 20.122.336 | 59,40 | 3,50 | 13,09 % | 0,3483 |

**La estructura competitiva es un duopolio aeropuerto–Midtown.** Dos zonas aeroportuarias generan el
4,2 % de todos los viajes pero el 10,8 % de todo el pago al conductor; un conductor que consigue
mantener una rotación aeroportuaria gana aproximadamente **12–15 USD más por hora trabajada** que la
mediana de Manhattan, a cambio de un **56 % más de tiempo muerto** (5,2–5,5 min frente a 3,2–3,6 min).

---

## 2. Economía de plataformas y servicios

### Medallón amarillo frente a vehículos de alquiler con conductor (Uber/Lyft)

| Métrica | Taxi amarillo | HVFHV (Uber + Lyft) |
|---|--:|--:|
| Viajes | 14.475.413 | 81.096.932 |
| Pago al conductor | 345.398.600 USD | 1.648.450.091 USD |
| Tarifa base media | 19,45 USD | 26,13 USD |
| Pago medio por viaje | 23,86 USD | 20,33 USD |
| **Hora implícita (minuto productivo)** | **95,88 USD** | **61,18 USD** |
| Duración media | 16,80 min | 19,61 min |
| Distancia media | 3,41 mi | 5,01 mi |
| Velocidad media | 11,06 mph | 13,61 mph |
| Ratio de propina (propinas ÷ tarifa base) | 18,32 % | 4,00 % |
| Recogidas en aeropuerto | 7,03 % | 3,73 % |
| Recogidas en Manhattan | **86,91 %** | 37,54 % |

El taxi amarillo ingresa **un 57 % más por minuto productivo** que las plataformas HVFHV. Tres
mecanismos, todos visibles en los datos: (i) no se le descuenta take-rate de plataforma, (ii) los
viajes al aire libre son más cortos y densos (3,4 mi frente a 5,0 mi; 11 mph frente a 13,6 mph, es
decir más taxímetros arrancados por hora), y (iii) las propinas en efectivo se registran al 18,3 %
frente al 4,0 % en aplicación. **Advertencia:** el campo `tips` de HVFHV infraregistra
sistemáticamente la gratificación en aplicación, por lo que la ventaja del amarillo en propinas está
sobreestimada; la ventaja en take-rate no lo está.

| Plataforma | Viajes | Pago al conductor (USD) | Reserva bruta (USD) | **Take-rate** | USD / hora productiva |
|---|--:|--:|--:|--:|--:|
| Uber | 59.307.934 | 1.220.156.000 | 1.653.086.000 | **30,19 %** | 61,99 |
| Lyft | 21.788.998 | 428.293.900 | 564.233.100 | **27,91 %** | 58,96 |
| Medallón amarillo | 14.475.413 | 345.398.600 | — (sin plataforma) | n/a | 95,88 |

---

## 3. Economía unitaria del conductor — combustión, eléctrico y arrendamiento TLC

Modelada a partir de la tasa de ingreso **medida** y ajustada por tiempo muerto (54,16 USD/hora
trabajada a 14,91 millas/hora) y de los costes operativos de Nueva York en 2025.

| Vehículo | Coste variable / mi | Fijo semanal | **Neto / hora @ 40 h** | Neto semanal | Neto anual |
|---|--:|--:|--:|--:|--:|
| **Eléctrico** (propietario) | 0,4530 USD | 110 USD | **44,66 USD** | 1.786 USD | **89.312 USD** |
| **Combustión** (propietario) | 0,5129 USD | 145 USD | **42,89 USD** | 1.716 USD | 85.775 USD |
| **Arrendamiento TLC** (rentado) | 0,1729 USD | 395 USD | **41,71 USD** | 1.668 USD | 83.414 USD |

**Un vehículo eléctrico supera a un sedán de combustión en 1,77 USD/hora y al arrendamiento TLC en
2,95 USD/hora** a 40 horas semanales, únicamente por coste de explotación. El bajo coste variable del
arrendamiento no compensa su desembolso fijo de 395 USD semanales: a 20 h/semana el arrendamiento
deja 27,10 USD/h frente a los 35,86 USD/h de la propiedad. El punto de equilibrio entre alquiler y
propiedad se sitúa en ≈ **52 horas semanales**, la razón estructural por la que los conductores de
arrendamiento trabajan turnos largos.

---

## 4. La regla de pago mínimo del NYC TLC

El estándar de pago mínimo para HVFHV fija un piso por viaje:

```
piso = 0,70 USD/min × minutos_del_viaje + 1,13 USD/milla × millas_del_viaje
```

**Cobertura de ese piso sobre 81.096.932 viajes HVFHV reales, neta de peajes:**

| Esquema tarifario | Por minuto | Por milla | Piso medio | Pago medio | **Cobertura** |
|---|--:|--:|--:|--:|--:|
| Esquema 2024 | 0,700 | 1,1300 | 19,39 USD | 19,25 USD | **33,85 %** |
| 2025 IPC +5 % (vigor 2025-08-01) | 0,735 | 1,1865 | 20,35 USD | 19,25 USD | **23,05 %** |
| Enmienda adoptada 2025 (votada 2025-09-09) | 0,770 | 1,2400 | 21,31 USD | 19,25 USD | **17,62 %** |

**Léase con cuidado: esto no es una conclusión de incumplimiento.** El TLC verifica el estándar a
nivel de **turno del conductor**, con un ajuste por utilización (53,3 % de tiempo / 68,5 % de
distancia desde el 2025-08-01) que convierte las tarifas por minuto y por milla en un equivalente
horario garantizado. Por tanto, una comparación por viaje subestima el cumplimiento por
construcción: la brecha entre el piso medio (19,39 USD) y el pago medio (19,25 USD) es solo del
**0,7 %**, es decir, la tarifa está calibrada casi exactamente a la mediana observada. Lo que la
tabla sí demuestra con robustez es la **dirección y magnitud de la escalada de 2025**: con una
distribución de pagos sin cambios, se pierden 16 puntos porcentuales de cobertura entre las dos
revisiones tarifarias, precisamente la queja que el colectivo de conductores presentó contra la
enmienda.

---

## 5. Elasticidad climática — un nulo honesto en volumen, un efecto real en precio

Dos regresiones con efectos fijos sobre 2.959 observaciones horarias de toda la ciudad, absorbiendo
168 efectos fijos de hora-de-semana (transformación intra-grupo de Frisch–Waugh–Lovell):

| Variable dependiente | Elasticidad por mm/h | Error estándar | R² intra | Veredicto |
|---|--:|--:|--:|---|
| `log(viajes por hora)` | **−0,80 %** | 1,65 | 0,0001 | **Indistinguible de cero** |
| `log(tarifa media)` | **+0,69 %** | 0,26 | 0,0024 | **Significativo (≈ 2,6 σ), económicamente pequeño** |

**Interpretación.** La demanda de movilidad en Nueva York es notablemente **inelástica al clima a
nivel horario y de ciudad**: la lluvia no crea viajes, solo redistribuye cuándo se toman. Lo que la
precipitación sí mueve es el **precio** — un incremento de tarifa de ~0,7 % por mm/h, coherente con
una activación suave del *surge*. Habría sido fácil reportar aquí una gran elasticidad de demanda, y
habría sido falso: el resultado honesto es que el clima es una palanca de **precio**, no de
**volumen**, en este mercado.

---

## 6. Calidad de datos y contratos

Los archivos reales del TLC contienen devoluciones reales, fallos de taxímetro reales y deriva GPS
real. La limpieza es una **cascada de rechazo por primera coincidencia** evaluada en una sola pasada
de DuckDB, de modo que los recuentos atribuidos cuadran exactamente.

| # | Regla de rechazo | Filas | Proporción |
|--:|---|--:|--:|
| — | **RETENIDAS** | **95.572.345** | **98,635 %** |
| 1 | Tarifa / total / pago negativos (devoluciones, contracargos, anulaciones) | 905.996 | 0,935 % |
| 2 | Duración no positiva | 160.817 | 0,166 % |
| 3 | Duración < 1 min (cancelados / mal despachados) | 154.985 | 0,160 % |
| 4 | Velocidad < 0,5 mph con distancia positiva | 56.321 | 0,058 % |
| 5 | Distancia cero con más de 30 min transcurridos (taxímetro bloqueado) | 32.849 | 0,034 % |
| 6 | Duración > 180 min (taxímetro olvidado) | 9.744 | 0,010 % |
| 7 | Velocidad > 80 mph | 1.005 | 0,001 % |
| 8 | Distancia > 150 millas | 736 | 0,001 % |
| 9 | Tarifa base > 2.000 USD | 4 | 0,000 % |
| 10 | Marca temporal fuera de la ventana publicada | 1 | 0,000 % |

Tres decisiones de política deliberadas y documentadas:

* **Los límites de velocidad se aplican solo cuando `trip_miles > 0`.** La velocidad es
  matemáticamente indefinida a distancia cero, y el 2,6 % de los registros del taxi amarillo son
  viajes cortos legítimos de cero millas. Un filtro ingenuo `velocidad < 0,5` habría eliminado
  ingresos reales; en su lugar, una regla específica elimina solo los viajes de distancia cero
  superiores a 30 minutos.
* **Las zonas 264/265 se retienen y se marcan.** `264 = Desconocido` y `265 = Fuera de NYC` son
  centinelas administrativos, no barrios. Permanecen en los datos para la contabilidad de volumen y
  se excluyen de toda clasificación por zona.
* **Existe una salvaguarda de marcas temporales extraviadas porque los datos reales la necesitan.**
  El archivo amarillo de julio de 2025 contiene un registro fechado el **2009-01-01**. Sin
  protección, esa única fila estira la ventana de observación medida de 121 días a 17 años y corrompe
  silenciosamente toda normalización por hora.

El esquema se valida además con un **contrato de Pandera** sobre una muestra reproducible de 50.000
filas (`contract_status: passed`). La auditoría completa legible por máquina está en
[`data/processed/data_quality_audit.json`](data/processed/data_quality_audit.json).

---

## 7. Arquitectura y puesta en marcha

La estructura de carpetas y el flujo de datos son los descritos en la sección inglesa (§7). Los
módulos de `src/` son los mismos; la documentación de cada uno está en su docstring.

```bash
# 1. instalar
pip install -r requirements.txt

# 2. todo, de principio a fin
python run_pipeline.py all

# o paso a paso
python run_pipeline.py download-real-data    # 2,15 GB del NYC TLC + Open-Meteo (≈ 3,5 min)
python run_pipeline.py run-pipeline          # 96,9 M → 95,6 M filas, marts + almacén (≈ 12 min)
python run_pipeline.py build-excel
python run_pipeline.py build-bi
python run_pipeline.py build-latex-report    # 12 figuras vectoriales + 2 PDF bilingües
python run_pipeline.py test
python run_pipeline.py verify                # tarjeta de verificación de criterios
```

Equivalente POSIX: `make all`, `make run-pipeline`, `make build-latex-report`, `make verify`, etc.

**Requisitos:** Python ≥ 3,11 (probado en 3,14), ~12 GB de disco libre, red para la primera descarga.
Sin servidor de base de datos, sin licencias, sin GPU.

**Nota sobre el motor columnar.** El enunciado sugería `Polars` junto a DuckDB. Tras medirlo, los datos
nunca entran en un motor de dataframes: cada transformación pesada es una sentencia SQL que DuckDB ya
vectoriza, y los únicos marcos en Python son las tablas de 263 zonas y los marts pequeños. Una segunda
librería de dataframes habría añadido una dependencia, una copia en memoria y un segundo sistema de
tipos sin ninguna ganancia de rendimiento, así que **no** se instala. `requirements.txt` solo enumera
lo que el código importa de verdad.

---

## 8. Metodología, en ecuaciones

La definición de `take_rate` (solo HVFHV), el proxy de tiempo muerto medido
(`Δt_approach = pickup − request`), el score compuesto por zona, la matriz de transición de Markov
(estimador gravitacional, no medición), la ecuación de economía unitaria neta, el piso del TLC y el
estimador de elasticidad con efectos fijos están formulados en la sección inglesa (§9) y en el
informe ejecutivo en español, con nomenclatura completa de símbolos.

---

## 9. Capa de inteligencia de negocio e informes

Idéntica a la sección inglesa (§10 y §11): Superset desplegable con `docker compose`, exportación de
4 dashboards, libro de Tableau `.twb` generado, proyecto Power BI (PBIP/TMDL/DAX/M), capa semántica
común, y dos informes ejecutivos LaTeX compilados con XeTeX. Las **12 figuras vectoriales están
localizadas**: `assets/` para inglés y `assets/es/` para español, y la compilación falla si falta el
juego del idioma correspondiente o si aparecen títulos en el otro idioma.

| | Archivo |
|---|---|
| 🇬🇧 Inglés | [`reports/NYC_TLC_Executive_Report.pdf`](reports/NYC_TLC_Executive_Report.pdf) |
| 🇪🇸 Español | [`reports/NYC_TLC_Informe_Ejecutivo.pdf`](reports/NYC_TLC_Informe_Ejecutivo.pdf) |

---

## 10. Pruebas y criterios de aceptación

```bash
python -m pytest tests -q
python run_pipeline.py verify
```

La suite cubre: contrato canónico y proyección de ambos esquemas; que cada regla de rechazo se
dispare y que la cascada cuadre; la identidad del take-rate; que el tiempo de aproximación sea nulo
para el taxi amarillo; los límites de tiempo muerto; el score compuesto; que las filas de Markov
sumen ≤ 1 y que las distancias sean plausibles para NYC; las identidades de economía unitaria; que
la regresión OLS recupere una elasticidad plantada; los esquemas de los marts; **la regresión que
impide que la zona 82 vuelva al top**; el esquema estrella del almacén; y que los PDF empiecen por
`%PDF-`.

`run_pipeline.py verify` comprueba nueve criterios y devuelve código de salida distinto de cero si
alguno falla.

---

## 11. Limitaciones — declaradas, no ocultas

1. **Sin identificadores de conductor.** Ni el taxi amarillo ni HVFHV incluyen ID de conductor o
   vehículo, por lo que el encadenamiento real de viajes es imposible. La matriz de Markov es por
   tanto un **estimador gravitacional** de decaimiento por distancia sobre demanda y centroides
   reales, y así se etiqueta en todas partes.
2. **La cobertura por viaje del piso del TLC es un indicador, no una conclusión jurídica.** El TLC
   verifica el cumplimiento por turno con ajuste de utilización.
3. **Las propinas de HVFHV están infraregistradas**, lo que infla la brecha aparente de propinas
   entre amarillo y Uber.
4. **Cuatro meses, no doce.** El alcance por defecto es un mes por estación (95,6 M de viajes).
   `--scope full` ejecuta los 12 meses y todas las estadísticas se recalculan: nada está fijado a la
   muestra.
5. **La cifra de deadhead es una cota inferior, no una tasa de utilización.** El 16,99 % es el tiempo
   de *aproximación* medido (`solicitud → recogida`) sobre el tiempo de aproximación más el ocupado.
   El recorrido en vacío entre viajes, la espera en paradas y el reposicionamiento no son observables
   en los archivos públicos, por lo que el deadhead total es estrictamente mayor y `1 − 16,99 %` **no**
   debe leerse como utilización. Por eso el modelo financiero usa la utilización publicada del TLC
   (53,3 %) y un supuesto documentado del 62 %.
6. **El amarillo no tiene marca de solicitud**, así que su tiempo de aproximación es `NULL`; las
   zonas solo-amarillas usan la mediana de la ciudad como respaldo, señalado en
   `zone_deadhead_risk.deadhead_source`.
7. **El clima es un único punto (Central Park).** No representa Staten Island ni Far Rockaway.
8. **Los supuestos de coste son estimaciones de mercado, no mediciones.** El lado de *ingresos* de
   la economía unitaria está medido; el de *costes*, modelado y documentado línea a línea.

---

## 12. Procedencia de los datos

| Fuente | Endpoint | Volumen | Filas |
|---|---|---|--:|
| NYC TLC Taxi Amarillo | `d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_2025-{01,04,07,10}.parquet` | 256 MB | 15.773.441 |
| NYC TLC HVFHV (Uber/Lyft/Via/Juno) | `.../fhvhv_tripdata_2025-{01,04,07,10}.parquet` | 1.893 MB | 81.121.362 |
| Catálogo de zonas TLC | `.../misc/taxi_zone_lookup.csv` | 12 KB | 265 |
| Shapefile de zonas TLC | `.../misc/taxi_zones.zip` (EPSG:2263) | 1,0 MB | 263 polígonos |
| Archivo ERA5 de Open-Meteo | `archive-api.open-meteo.com/v1/archive` (Central Park) | 7.296 filas horarias | 11 variables |

Las cinco fuentes son **abiertas, públicas y gratuitas**. Licencias: los datos del NYC TLC son de
dominio público; Open-Meteo ERA5 es CC-BY 4.0 (atribución exigida, facilitada aquí).

---

## Licencia

[MIT](LICENSE) © Diego V.
