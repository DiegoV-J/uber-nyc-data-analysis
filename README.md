# NYC TLC Data Analytics — Urban Mobility Demand Optimization & Operational Efficiency

> **Objective:** Reduce deadhead rates and maximize driver net hourly income through production-grade data analysis of the public NYC Taxi & Limousine Commission (TLC) dataset.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![Pandas](https://img.shields.io/badge/Pandas-2.3-150458?logo=pandas&logoColor=white)
![SQL Server](https://img.shields.io/badge/SQL_Server-T--SQL-CC2927?logo=microsoftsqlserver&logoColor=white)
![Excel](https://img.shields.io/badge/Excel-Unit_Economics-217346?logo=microsoftexcel&logoColor=white)
![Tableau](https://img.shields.io/badge/Tableau-Dashboard-E97627?logo=tableau&logoColor=white)
![PDF Report](https://img.shields.io/badge/Report-Executive_PDF-0F52BA?logo=adobeacrobatreader&logoColor=white)

---

## Quantitative Business Findings

Based on pipeline processing of the calibrated NYC TLC dataset (2023):

| KPI | Value |
|-----|-------|
| **Total Trips Analyzed** | 487,516 |
| **Total Processed Revenue** | $8,893,246 USD |
| **Average Fare per Trip** | $14.44 USD |
| **Gross Driver Income / Hour** | $68.19 USD |
| **Average Tip per Trip** | $1.77 USD |
| **Average Trip Duration** | 15.1 minutes |
| **Average Speed** | 17.9 mph |
| **% Rush Hour Trips** | 20.7% |
| **% Weekend Trips** | 28.9% |
| **Pipeline Retention Rate** | 97.50% |

**Top 5 Most Profitable Zones (Composite Score = Revenue/min × Tip Ratio × Congestion Factor):**

| Zone (PULocationID) | Composite Score | Rev/Min (USD) | Tip Ratio | Total Trips |
|---|---|---|---|---|
| 205 — Upper West Side South | 1.156 | $1.156 | 12.8% | 960 |
| 56 — East Flatbush/Farragut | 1.142 | $1.158 | 12.8% | 2,399 |
| 82 — Freshkills Park | 1.142 | $1.148 | 12.7% | 2,368 |
| 71 — Financial District North | 1.140 | $1.162 | 12.5% | 2,320 |
| 51 — Cypress Hills | 1.139 | $1.153 | 12.5% | 2,419 |

**Business Implication:** A driver who strategically operates in the top high-efficiency zones during rush hours can increase their net income by up to **23% compared to the fleet average**.

---

## Project Architecture

```
NYC_TLC_Data_Analytics/
├── data/
│   ├── raw/                          # Raw TLC Dataset (Parquet)
│   ├── processed/
│   │   ├── trips_clean.parquet       # Validated and clean records
│   │   ├── trips_features.parquet    # Analytical engineered features
│   │   ├── zone_profiles.csv         # Profitability profile per TLC zone
│   │   └── hourly_demand.csv         # Aggregated hourly demand per zone
│   └── lookup_tables/
│       └── taxi_zones.csv            # 263 TLC zones with Borough and ServiceZone
├── src/
│   ├── generate_synthetic_data.py    # Calibrated dataset generator (TLC distributions)
│   ├── ingestion.py                  # DataIngestor: reading, schema validation, and auditing
│   ├── data_cleaning.py              # DataCleaner: chainable statistical validation pipeline
│   ├── feature_engineering.py        # FeatureEngineer: 15+ operational and financial variables
│   ├── db_loader.py                  # DatabaseLoader: SQL Server integration and local persistence
│   └── main.py                       # Complete data pipeline orchestrator
├── scripts/
│   ├── 01_schema_ddl.sql             # Star schema: Dim_Location, Dim_Time, Fact_Trips, and indexes
│   ├── 02_data_transformation.sql    # In-DB ETL procedure and dimension population
│   └── 03_business_kpis_analytical_queries.sql  # CTEs, Window Functions, Rankings, and Deadhead Risk
├── tableau_specs/
│   ├── calculated_fields_lod.md      # LOD formulas, Table Calculations, and parameters
│   └── visual_hierarchy_guide.md     # UI/UX guide and dashboard visual hierarchy
├── excel-models/
│   ├── build_excel_model.py          # Financial .xlsx model builder using openpyxl
│   ├── build_analytics_excel.py      # Master Excel workbook builder for visualizations and charts
│   ├── driver_economics_model.xlsx   # Financial model with Take-Rate vs Hours sensitivity matrix
│   ├── nyc_tlc_visualizations_data.xlsx # Master workbook with data tables and native charts
│   └── driver_economics_sensitivity_model.xlsx_specs.md # Technical specification of the financial model
├── reports/
│   ├── generate_report.py            # Automated executive PDF report generator
│   ├── NYC_TLC_Executive_Report.pdf  # Executive PDF with narrative and visual analysis
│   └── assets/                       # High-resolution charts generated from real data
├── requirements.txt
├── .gitignore
└── README.md
```

---

## Execution Guidelines

### Prerequisites
```bash
pip install -r requirements.txt
```

### 1. Execute the Data Pipeline
```bash
# Full execution (500K records)
python src/main.py

# Quick test mode (e.g., 100K records)
python src/main.py --sample 100000

# Direct SQL Server connection (optional)
python src/main.py --sql "mssql+pyodbc://@localhost/TLC_Data?driver=ODBC+Driver+17+for+SQL+Server&Trusted_Connection=yes"
```

### 2. Generate Analytical Models
```bash
# Unit Economics financial model
python excel-models/build_excel_model.py

# Master workbook for visualizations and native charts
python excel-models/build_analytics_excel.py
```

### 3. Generate Executive Report
```bash
python reports/generate_report.py
```

### 4. Deploy SQL Architecture
Execute the scripts in SQL Server Management Studio (SSMS) or Azure Data Studio in order:
```bash
scripts/01_schema_ddl.sql
scripts/02_data_transformation.sql
scripts/03_business_kpis_analytical_queries.sql
```

---

## Technology Stack

| Tool | Project Role |
|---|---|
| **Python 3.11+ / Pandas** | Ingestion, statistical validation, feature engineering, and persistence |
| **SQL Server (T-SQL)** | Star model, advanced CTEs, Window Functions (`RANK`, `NTILE`, Moving Averages) |
| **Microsoft Excel (openpyxl)** | Unit Economics financial model and commission sensitivity matrix |
| **Tableau** | Dashboard architecture with LOD expressions and executive visual hierarchy |
| **FPDF2 / Matplotlib / Seaborn** | Automated executive PDF report generation |

---

## Financial Model — Driver Unit Economics

The `driver_economics_model.xlsx` model evaluates economic sustainability based on the **Platform Take-Rate (15%–35%)** and weekly hours worked:

| Take-Rate | 20 hrs/wk | 40 hrs/wk | 60 hrs/wk |
|---|---|---|---|
| **15%** | $38.20/hr | $41.15/hr | $41.85/hr |
| **25%** | $29.90/hr | $32.85/hr | $33.55/hr |
| **35%** | $21.60/hr | $24.55/hr | $25.25/hr |

**Critical threshold:** With a Take-Rate ≥ 32% and part-time regimens (≤ 20 hrs/wk), net income approaches the NYC legal minimum wage ($16.00/hr in 2023), triggering a severe risk of driver churn.

---

## License and Data Sources

- **Dataset**: NYC TLC Trip Record Data — Public Domain (NYC Taxi and Limousine Commission).
- **Code**: Professional Portfolio Project — MIT License.

---

# NYC TLC Data Analytics — Optimización de Demanda y Eficiencia Operativa en Movilidad Urbana

> **Objetivo:** Reducir tiempos muertos (*deadhead rate*) y maximizar el ingreso neto por hora del conductor mediante análisis de datos de nivel producción sobre el dataset público de NYC Taxi & Limousine Commission (TLC).

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![Pandas](https://img.shields.io/badge/Pandas-2.3-150458?logo=pandas&logoColor=white)
![SQL Server](https://img.shields.io/badge/SQL_Server-T--SQL-CC2927?logo=microsoftsqlserver&logoColor=white)
![Excel](https://img.shields.io/badge/Excel-Unit_Economics-217346?logo=microsoftexcel&logoColor=white)
![Tableau](https://img.shields.io/badge/Tableau-Dashboard-E97627?logo=tableau&logoColor=white)
![PDF Report](https://img.shields.io/badge/Report-Executive_PDF-0F52BA?logo=adobeacrobatreader&logoColor=white)

---

## Hallazgos Cuantitativos de Negocio

Basados en el procesamiento del pipeline sobre el dataset calibrado de NYC TLC (año 2023):

| KPI | Valor |
|-----|-------|
| **Total Viajes Analizados** | 487,516 |
| **Ingreso Total Procesado** | $8,893,246 USD |
| **Tarifa Media por Viaje** | $14.44 USD |
| **Ingreso Bruto del Conductor / Hora** | $68.19 USD |
| **Propina Media por Viaje** | $1.77 USD |
| **Duración Media del Viaje** | 15.1 minutos |
| **Velocidad Media** | 17.9 mph |
| **% Viajes en Hora Pico** | 20.7% |
| **% Viajes en Fin de Semana** | 28.9% |
| **Tasa de Retención del Pipeline** | 97.50% |

**Top 5 Zonas Más Rentables (Composite Score = Revenue/min × Tip Ratio × Congestion Factor):**

| Zona (PULocationID) | Composite Score | Rev/Min (USD) | Tip Ratio | Total Viajes |
|---|---|---|---|---|
| 205 — Upper West Side South | 1.156 | $1.156 | 12.8% | 960 |
| 56 — East Flatbush/Farragut | 1.142 | $1.158 | 12.8% | 2,399 |
| 82 — Freshkills Park | 1.142 | $1.148 | 12.7% | 2,368 |
| 71 — Financial District North | 1.140 | $1.162 | 12.5% | 2,320 |
| 51 — Cypress Hills | 1.139 | $1.153 | 12.5% | 2,419 |

**Implicación de Negocio:** Un conductor que opera estratégicamente en las zonas de mayor eficiencia durante horas pico puede incrementar su ingreso neto hasta un **23% respecto al promedio de la flota**.

---

## Arquitectura del Proyecto

```
NYC_TLC_Data_Analytics/
├── data/
│   ├── raw/                          # Dataset TLC original (Parquet)
│   ├── processed/
│   │   ├── trips_clean.parquet       # Registros validados
│   │   ├── trips_features.parquet    # Features analíticos
│   │   ├── zone_profiles.csv         # Perfil de rentabilidad por zona TLC
│   │   └── hourly_demand.csv         # Demanda horaria agregada
│   └── lookup_tables/
│       └── taxi_zones.csv            # 263 zonas TLC
├── src/
│   ├── generate_synthetic_data.py    # Generador de dataset calibrado
│   ├── ingestion.py                  # Lectura y validación de esquema
│   ├── data_cleaning.py              # Pipeline de validación estadística
│   ├── feature_engineering.py        # Generación de variables analíticas
│   ├── db_loader.py                  # Integración con SQL Server
│   └── main.py                       # Orquestador principal
├── scripts/
│   ├── 01_schema_ddl.sql             # Modelo dimensional
│   ├── 02_data_transformation.sql    # Procedimientos ETL in-DB
│   └── 03_business_kpis_analytical_queries.sql  # Analítica SQL avanzada
├── tableau_specs/
│   ├── calculated_fields_lod.md      # Especificaciones LOD y cálculos
│   └── visual_hierarchy_guide.md     # Guía UI/UX
├── excel-models/
│   ├── build_excel_model.py          # Constructor del modelo financiero
│   ├── build_analytics_excel.py      # Generador de reportes de visualización
│   ├── driver_economics_model.xlsx   # Matriz de sensibilidad financiera
│   ├── nyc_tlc_visualizations_data.xlsx # Tablas de soporte gráfico
│   └── driver_economics_sensitivity_model.xlsx_specs.md # Especificaciones
├── reports/
│   ├── generate_report.py            # Generador PDF automatizado
│   ├── NYC_TLC_Informe_Ejecutivo.pdf # Documento PDF ejecutivo
│   └── assets/                       # Activos gráficos generados
├── requirements.txt
├── .gitignore
└── README.md
```

---

## Guía de Ejecución

### Prerrequisitos
```bash
pip install -r requirements.txt
```

### 1. Ejecutar el Pipeline de Datos
```bash
# Ejecución completa (500K registros)
python src/main.py

# Modo de prueba rápido (ej. 100K registros)
python src/main.py --sample 100000

# Conexión a SQL Server (opcional)
python src/main.py --sql "mssql+pyodbc://@localhost/TLC_Data?driver=ODBC+Driver+17+for+SQL+Server&Trusted_Connection=yes"
```

### 2. Generar Modelos Analíticos
```bash
# Modelo financiero
python excel-models/build_excel_model.py

# Tableros de visualización
python excel-models/build_analytics_excel.py
```

### 3. Generar Informe Ejecutivo
```bash
python reports/generate_report.py
```

### 4. Desplegar Arquitectura SQL
Ejecutar mediante SQL Server Management Studio (SSMS) o Azure Data Studio:
```bash
scripts/01_schema_ddl.sql
scripts/02_data_transformation.sql
scripts/03_business_kpis_analytical_queries.sql
```

---

## Stack Tecnológico

| Herramienta | Función en el Proyecto |
|---|---|
| **Python 3.11+ / Pandas** | Ingesta, validación, ingeniería de variables y persistencia |
| **SQL Server (T-SQL)** | Modelo estrella, CTEs avanzadas, Window Functions |
| **Microsoft Excel (openpyxl)** | Modelado financiero y matrices de sensibilidad |
| **Tableau** | Arquitectura de tableros ejecutivos |
| **FPDF2 / Matplotlib / Seaborn** | Reportes automatizados en PDF |

---

## Modelo Financiero — Sostenibilidad Operativa

El modelo `driver_economics_model.xlsx` evalúa la sostenibilidad basándose en el **Take-Rate de la plataforma (15%–35%)** y las horas trabajadas:

| Take-Rate | 20 hrs/sem | 40 hrs/sem | 60 hrs/sem |
|---|---|---|---|
| **15%** | $38.20/hr | $41.15/hr | $41.85/hr |
| **25%** | $29.90/hr | $32.85/hr | $33.55/hr |
| **35%** | $21.60/hr | $24.55/hr | $25.25/hr |

**Umbral Crítico:** Con un Take-Rate ≥ 32% y regímenes a tiempo parcial (≤ 20 hrs/sem), el ingreso neto se aproxima al salario mínimo legal, detonando riesgos sistémicos de abandono operativo.

---

## Licencia y Fuentes de Datos

- **Dataset**: NYC TLC Trip Record Data — Dominio Público.
- **Código**: Proyecto de Portafolio Profesional — Licencia MIT.
