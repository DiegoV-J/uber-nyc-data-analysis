"""
main.py
-------
Script orquestador del pipeline completo:
  1. Genera datos sintéticos (si no existen datos raw)
  2. Ingesta y auditoría
  3. Limpieza estadística
  4. Feature engineering
  5. Exporta a CSV/Parquet (processed/) y opcionalmente a SQL Server
"""
import sys
import logging
import argparse
from pathlib import Path

# ─── Ajuste de PYTHONPATH para ejecutar desde la raíz del proyecto ────────────
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src_python"))

from generate_synthetic_data import generate
from ingestion          import DataIngestor
from data_cleaning      import DataCleaner
from feature_engineering import FeatureEngineer
from db_loader          import DatabaseLoader

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-8s │ %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# ─── Rutas del proyecto ───────────────────────────────────────────────────────
RAW_DIR       = ROOT / "data" / "raw"
PROCESSED_DIR = ROOT / "data" / "processed"
LOOKUP_DIR    = ROOT / "data" / "lookup_tables"

RAW_FILE      = "yellow_tripdata_synthetic.parquet"
CLEAN_OUT     = PROCESSED_DIR / "trips_clean.parquet"
FEATURES_OUT  = PROCESSED_DIR / "trips_features.parquet"
ZONE_PROFILE  = PROCESSED_DIR / "zone_profiles.csv"
HOURLY_DEMAND = PROCESSED_DIR / "hourly_demand.csv"


def run_pipeline(sample_size: int | None = None, sql_conn: str | None = None):
    logging.info("=" * 65)
    logging.info("  NYC TLC — PIPELINE DE ANÁLISIS DE MOVILIDAD URBANA")
    logging.info("=" * 65)

    # ── PASO 1: Generar datos si no existen ──────────────────────────────────
    raw_path = RAW_DIR / RAW_FILE
    if not raw_path.exists():
        logging.info("Datos raw no encontrados. Generando dataset sintético...")
        generate()
    else:
        logging.info(f"Dataset raw encontrado: {raw_path}")

    # ── PASO 2: Ingesta ───────────────────────────────────────────────────────
    logging.info("\n[PASO 2/5] INGESTA")
    ingestor = DataIngestor(str(RAW_DIR))
    df_raw = ingestor.load_data(RAW_FILE, sample_size=sample_size)

    # ── PASO 3: Limpieza ──────────────────────────────────────────────────────
    logging.info("\n[PASO 3/5] LIMPIEZA Y VALIDACIÓN")
    cleaner   = DataCleaner(df_raw)
    df_clean  = cleaner.clean()

    # ── PASO 4: Feature Engineering ───────────────────────────────────────────
    logging.info("\n[PASO 4/5] FEATURE ENGINEERING")
    engineer       = FeatureEngineer(df_clean)
    df_features    = engineer.process()
    zone_profiles  = engineer.compute_zone_profiles()
    hourly_demand  = engineer.compute_hourly_demand()
    df_export      = engineer.get_exportable()   # Sin timestamps raw → para CSV/Parquet/SQL

    # ── PASO 5: Exportar resultados ───────────────────────────────────────────
    logging.info("\n[PASO 5/5] EXPORTACIÓN")
    loader = DatabaseLoader(sql_conn)   # sql_conn=None → solo local

    loader.save_parquet(df_clean,    str(CLEAN_OUT))
    loader.save_parquet(df_export,   str(FEATURES_OUT))
    loader.save_csv(zone_profiles,   str(ZONE_PROFILE))
    loader.save_csv(hourly_demand,   str(HOURLY_DEMAND))

    if sql_conn:
        loader.load_to_sql(df_export,    "Staging_Trips",   if_exists="replace")
        loader.load_to_sql(zone_profiles, "Zone_Profiles",  if_exists="replace")

    # ── Resumen ejecutivo ─────────────────────────────────────────────────────
    _print_executive_summary(df_features, zone_profiles)

    logging.info("\n✅  Pipeline completado. Archivos disponibles en data/processed/")
    return df_features, zone_profiles, hourly_demand


def _print_executive_summary(df, zones):
    """Imprime KPIs de negocio cuantitativos calculados del dataset real."""
    top5 = zones.head(5)[["PULocationID", "composite_score", "avg_revenue_per_min",
                            "avg_tip_ratio", "total_trips"]].to_string(index=False)

    logging.info("\n" + "=" * 65)
    logging.info("  HALLAZGOS DE NEGOCIO — KPIs CUANTITATIVOS")
    logging.info("=" * 65)
    logging.info(f"  Total viajes analizados    : {len(df):>12,}")
    logging.info(f"  Ingreso total (USD)        : {df['total_amount'].sum():>12,.0f}")
    logging.info(f"  Ingreso bruto/hora promedio: {df['driver_gross_hourly'].mean():>11.2f}")
    logging.info(f"  Tarifa media/viaje (USD)   : {df['fare_amount'].mean():>11.2f}")
    logging.info(f"  Propina media/viaje (USD)  : {df['tip_amount'].mean():>11.2f}")
    logging.info(f"  Duración media (min)       : {df['trip_duration_mins'].mean():>11.1f}")
    logging.info(f"  Velocidad media (mph)      : {df['avg_speed_mph'].mean():>11.1f}")
    logging.info(f"  % viajes en hora pico      : {df['is_rush_hour'].mean()*100:>10.1f}%")
    logging.info(f"  % viajes fin de semana     : {df['is_weekend'].mean()*100:>10.1f}%")
    logging.info(f"\n  TOP 5 ZONAS MÁS RENTABLES (por Composite Score):\n")
    logging.info(top5)
    logging.info("=" * 65)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="NYC TLC — Pipeline de análisis de movilidad urbana")
    parser.add_argument("--sample",  type=int, default=None,
                        help="Número de filas a muestrear (ej. 100000 para modo prueba)")
    parser.add_argument("--sql",     type=str, default=None,
                        help="Cadena de conexión SQLAlchemy para SQL Server (opcional)")
    args = parser.parse_args()

    run_pipeline(sample_size=args.sample, sql_conn=args.sql)
