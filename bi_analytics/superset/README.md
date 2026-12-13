# Apache Superset stack for the NYC TLC warehouse

A deployable Superset 4.x environment over **real** NYC TLC data: the DuckDB
warehouse plus the CSV marts, four dashboards and twenty charts, all created
through Superset's REST API by an idempotent bootstrap script.

> **EN** — This stack is generated and validated by
> `python -m bi_analytics.build_bi_assets`, but it was **not launched in the
> build environment** (no Docker daemon there). What *was* validated: the
> compose file parses, every service has an image/build, every dataset SQL
> references an existing DuckDB table and column, and the export bundle is a
> real, readable zip. See [What is verified](#what-is-verified-and-what-is-not).

---

## 1. Files

| File | Purpose |
| --- | --- |
| `docker-compose.superset.yml` | Four services: `superset`, `superset-init`, `postgres`, `redis` |
| `Dockerfile.superset` | Superset 4.1.1 + `duckdb` + `duckdb-engine` + `psycopg2-binary` |
| `superset_config.py` | Runtime config loaded via `SUPERSET_CONFIG_PATH` |
| `init_superset.py` | REST bootstrap: database → datasets → charts → dashboards |
| `dashboard_export.zip` | Generated import bundle (one JSON per dashboard + `metadata.yaml`) |

---

## 2. Quick start

```powershell
# 1. Go to the stack folder
cd bi_analytics\superset

# 2. Create the secret key file (.env drives compose interpolation)
python -c "import secrets; print('SUPERSET_SECRET_KEY=' + secrets.token_hex(32))" | Set-Content .env
Add-Content .env "SUPERSET_ADMIN_PASSWORD=admin"
Add-Content .env "POSTGRES_PASSWORD=superset"

# 3. Seed the named volume with the CURRENT warehouse file
docker volume create nyc_tlc_duckdb
docker run --rm -v nyc_tlc_duckdb:/data -v "${PWD}\..\..\data\warehouse:/src:ro" `
    alpine sh -c "cp /src/nyc_tlc_dw.duckdb /data/nyc_tlc_dw.duckdb"

# 4. Build and start
docker compose -f docker-compose.superset.yml up -d --build

# 5. Wait for health and open the UI
docker compose -f docker-compose.superset.yml ps
# http://localhost:8088  ->  admin / $SUPERSET_ADMIN_PASSWORD
```

On bash the only difference is `-v "$(pwd)/../../data/warehouse:/src:ro"`.

### How the pieces connect

* `postgres` stores Superset metadata; `redis` is cache and Celery broker.
* `superset-init` runs `superset db upgrade`, creates the admin user and runs
  `superset init`, then exits. `superset` starts only after it completes
  (`service_completed_successfully`).
* `superset` starts gunicorn **and** a background
  `init_superset.py --wait-seconds 600`, which waits for `/health` and then
  creates/updates every object. Bootstrap logs go to
  `/app/superset_home/init_superset.log`.
* The DuckDB file is mounted **read-only** from the named volume
  `nyc_tlc_duckdb` at `/app/data/nyc_tlc_dw.duckdb`.
* The CSV marts are mounted read-only at `/app/data/marts`, which lets virtual
  datasets use DuckDB's `read_csv_auto()` for model outputs that only exist as
  CSV (take-rate sensitivity, unit economics, weather impact).
* `taxi_zones.geojson` is mounted read-only at
  `/app/superset/static/assets/taxi_zones.geojson` and consumed by the Deck.gl
  choropleth (chart parameter `geojson`).

### Connection

```
SQLAlchemy URI : duckdb:////app/data/nyc_tlc_dw.duckdb
Database name  : NYC TLC Warehouse (DuckDB)
```

The `duckdb-engine` package in `Dockerfile.superset` is the detail that makes
this work: without it Superset accepts the URI and then fails with
`Can't load plugin: sqlalchemy.dialects:duckdb`.

---

## 3. Dashboards and charts

| Dashboard | Charts |
| --- | --- |
| Executive Mobility Overview | 3 KPI big numbers, Top 15 zones by pay, borough mix, weekly heatmap, daily trend |
| Spatial Profitability & Deadhead Heatmap | Zone Deck.gl choropleth (earnings per working hour), approach-wait risk table (deadhead lower bound), wait-rank scatter, top zones by approach wait |
| Driver Unit Economics & Take-Rate Sensitivity | KPI modelling-utilisation assumption (62%), net hourly vs take rate, take-rate × utilisation surface, platform take rate, net weekly by vehicle |
| Weather & Surge Elasticity Analysis | Trips by regime, rain vs dry table, precipitation scatter, dual time series |

The KPI table is a first-class dataset (`tlc_kpi_table`) so the published
assumptions are visible instead of buried in a spreadsheet:
`KPI - Modelling Utilisation Assumption` shows the **62%** used by the financial
model, and the approach-wait charts are named as a **deadhead lower bound**
because `deadhead_share_of_working_time` (16.99%) covers request→pickup time
only. Never derive utilisation as `1 - 0.1699`; use 0.62 or the TLC's published
53.3% time utilisation and cite which one a model uses.

All chart/dataset definitions live in `init_superset.py` as plain data, so the
bootstrap and the generated export zip can never disagree.

### Re-running the bootstrap

```powershell
# From the host, against a running stack
python init_superset.py --url http://localhost:8088 --username admin --password admin

# Or from inside the container
docker compose -f docker-compose.superset.yml exec superset python /app/pythonpath/init_superset.py
```

It is idempotent: every object is looked up by name (database name, dataset
table name, chart name, dashboard slug) and updated in place. Changing a chart
definition and re-running updates the existing chart instead of duplicating it.

### Dry run

```powershell
python init_superset.py --dry-run
```

Prints the full declarative spec (datasets, charts, dashboards) as JSON without
connecting to anything. The build script imports the same spec to generate
`dashboard_export.zip`.

---

## 4. The import bundle

`dashboard_export.zip` is regenerated by `build_bi_assets.py` using the same
spec as the bootstrap. Layout:

```
metadata.yaml                              # Superset export metadata (version, type, timestamp)
dashboards/executive-mobility-overview.json
dashboards/spatial-profitability-deadhead-heatmap.json
dashboards/driver-unit-economics-take-rate-sensitivity.json
dashboards/weather-surge-elasticity-analysis.json
```

Each dashboard JSON has the import-ready shape

```json
{"dashboards": [...], "charts": [...], "datasets": [...], "databases": [...]}
```

with charts, datasets and the database expanded in full (params, SQL, column
types, uuids). This mirrors `superset export-dashboards` and is suitable for
version control and for a review of what the API is about to create.

**Known caveat:** a Superset export references chart ids inside
`position_json`. An offline bundle has no server ids, so the bundle numbers its
charts 1..n and the layout uses those numbers. Importing via the API (the
supported path here, `init_superset.py`) rewrites the layout with the real ids
right after creation. Treat the JSON bundle as the reviewable/versioned form and
the API bootstrap as the deployment mechanism.

---

## 5. Why the stack is structured this way

* **Read-only volume, not a bind mount.** DuckDB opens the database with a
  directory lock even for read-only queries; a named volume on the VM's native
  filesystem avoids Docker Desktop's 9p/grpcfuse locking quirks and makes the
  read-only contract explicit.
* **`duckdb-engine` pinned.** `duckdb==1.1.3` and `duckdb-engine==0.17.0` are a
  tested pair; the dialect is version-sensitive.
* **Metadata in Postgres.** SQLite breaks under concurrent Superset workers and
  is not a production choice.
* **Bootstrap after health.** The app mounts `init_superset.py` as a bind mount,
  so operators can fix the spec and re-run it without rebuilding the image.

---

## 6. What is verified and what is not

Verified on the build host:

* YAML parses; services `superset`, `superset-init`, `postgres`, `redis` exist,
  each with an `image` or `build`; every dependency target exists.
* The DuckDB mount is `:ro` and points at `/app/data`.
* Every dataset SQL either selects from an existing warehouse table
  (`fact_zone_score`, `fact_zone_dow_hour`, `fact_platform_daily`,
  `fact_zone_hour`) or reads an existing CSV mart with `read_csv_auto`.
* Every chart column (`x_axis`, `groupby`, metric columns, filter subjects)
  exists in the live warehouse/mart schema.
* `dashboard_export.zip` reopens with `zipfile`, contains the four dashboard
  JSONs plus `metadata.yaml`, and each JSON loads with `json.loads` and has the
  four required keys.

**Not** verified here: Docker was unavailable, so the image build, the gunicorn
startup, the Superset migrations and every REST call were **not executed**.
Chart `viz_type` strings follow Superset 4.x (`big_number_total`, `pie`,
`table`, `heatmap`, `echarts_timeseries_*`, `deck_geojson`); the Deck.gl
`geojson` parameter and the exact control names can shift between minor
Superset releases, so check the chart editor after the first deploy. The
basemap style points at Carto's keyless positron style, which requires outbound
internet from the browser.

---

## 7. Español

Stack de Apache Superset 4.x para el almacén DuckDB de NYC TLC: cuatro servicios
(`superset`, `superset-init`, `postgres`, `redis`), el fichero DuckDB montado en
**solo lectura** desde el volumen `nyc_tlc_duckdb`, y los marts CSV montados en
`/app/data/marts` para que los datasets virtuales usen `read_csv_auto()`.

Pasos: crear `.env` con `SUPERSET_SECRET_KEY`, copiar
`data/warehouse/nyc_tlc_dw.duckdb` al volumen, `docker compose up -d --build` y
abrir `http://localhost:8088`. `init_superset.py` crea la conexión, los
datasets, los 20 gráficos y los 4 tableros vía API REST; es idempotente y puede
re-ejecutarse sin duplicar nada.

Los cuatro tableros son: *Executive Mobility Overview*, *Spatial Profitability &
Deadhead Heatmap*, *Driver Unit Economics & Take-Rate Sensitivity* y *Weather &
Surge Elasticity Analysis*.

El tablero de economía unitaria muestra el supuesto de utilización del modelo
financiero (62 %) desde la tabla KPI, y los gráficos de espera de aproximación se
etiquetan como **cota inferior del deadhead**: el 16,99 % medido solo cubre el
tiempo desde la solicitud hasta la recogida, así que `1 - 0,1699` no es una
utilización. Usa 0,62 o el 53,3 % publicado por el TLC y cita cuál usaste.

Limitación importante: el stack **no se ha arrancado** en este entorno (no hay
Docker). Se validó el YAML, la estructura de servicios, la existencia de todas
las tablas y columnas referenciadas y la integridad del zip de exportación. Los
nombres exactos de algunos controles de Deck.gl pueden variar entre versiones
menores de Superset; conviene revisarlos en el editor tras el primer despliegue.
