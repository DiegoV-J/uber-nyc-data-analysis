"""
generate_synthetic_data.py
--------------------------
Genera un dataset sintético de 500,000 viajes de NYC Yellow Taxi
estadísticamente realista, basado en los patrones documentados por el
NYC TLC (Taxi & Limousine Commission) para el año 2023.

Distribuciones de referencia:
  - Tarifa base media: ~$13.50 USD
  - Distancia media: ~2.9 millas
  - Duración media: ~14 minutos
  - Propina media/viaje: ~$3.40 USD (tarjeta)

Se usa como sustituto del dataset real TLC cuando no se dispone de
los archivos Parquet originales (~600 MB/mes).
"""
import numpy as np
import pandas as pd
from pathlib import Path
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

RANDOM_SEED = 42
np.random.seed(RANDOM_SEED)

N_TRIPS = 500_000
OUTPUT_PATH = Path(__file__).parent.parent / "data" / "raw" / "yellow_tripdata_synthetic.parquet"

# ─────────────────────────────────────────────────────────
# Zonas TLC válidas (1–263). Distribución sesgada a Manhattan
# ─────────────────────────────────────────────────────────
MANHATTAN_ZONES = list(range(4, 90)) + list(range(90, 166))  # ~Manhattan
OUTER_ZONES     = list(range(1, 4)) + list(range(166, 264))  # Bronx/Brooklyn/Queens/SI

def _weighted_zones(n: int) -> np.ndarray:
    """80% Manhattan, 20% outer boroughs."""
    choice = np.random.choice([0, 1], size=n, p=[0.80, 0.20])
    return np.where(
        choice == 0,
        np.random.choice(MANHATTAN_ZONES, size=n),
        np.random.choice(OUTER_ZONES, size=n)
    )

def generate(n_trips: int = N_TRIPS) -> pd.DataFrame:
    logging.info(f"Generando {n_trips:,} viajes sintéticos de NYC TLC...")

    # ── Timestamps ──────────────────────────────────────────────────────────
    start_date = pd.Timestamp("2023-01-01")
    end_date   = pd.Timestamp("2023-12-31 23:59:59")
    span_secs  = int((end_date - start_date).total_seconds())

    pickup_offsets = np.random.randint(0, span_secs, size=n_trips)
    pickup_dt = start_date + pd.to_timedelta(pickup_offsets, unit="s")

    # Duración del viaje: log-normal con media ~14 min, std ~10 min
    duration_mins = np.random.lognormal(mean=2.55, sigma=0.55, size=n_trips)
    duration_mins = np.clip(duration_mins, 1, 120)
    dropoff_dt = pickup_dt + pd.to_timedelta(duration_mins * 60, unit="s")

    # ── Distancias ───────────────────────────────────────────────────────────
    trip_distance = np.random.lognormal(mean=1.06, sigma=0.72, size=n_trips)
    trip_distance = np.clip(trip_distance, 0.1, 60.0)

    # ── Tarifas (metered fare) ───────────────────────────────────────────────
    base_rate   = 3.00
    per_mile    = 1.75
    per_min     = 0.35
    fare_amount = base_rate + (per_mile * trip_distance) + (per_min * duration_mins)
    fare_amount += np.random.normal(0, 0.80, size=n_trips)  # ruido
    fare_amount = np.clip(fare_amount, 2.50, 200.0)

    # ── Propinas (solo tarjeta; 0 en efectivo) ───────────────────────────────
    payment_type = np.random.choice([1, 2, 3, 4], size=n_trips, p=[0.67, 0.29, 0.02, 0.02])
    tip_pct = np.where(
        payment_type == 1,
        np.random.choice([0.0, 0.15, 0.20, 0.25, 0.30],
                         size=n_trips, p=[0.10, 0.30, 0.35, 0.15, 0.10]),
        0.0
    )
    tip_amount = np.round(fare_amount * tip_pct, 2)

    # ── Extras (rush-hour $1, overnight $0.50) ───────────────────────────────
    hour_of_day = pickup_dt.hour
    extra = np.where((hour_of_day >= 16) & (hour_of_day <= 19), 1.00,
            np.where((hour_of_day >= 20) | (hour_of_day <= 6),  0.50, 0.00))

    mta_tax    = np.full(n_trips, 0.50)
    tolls      = np.where(np.random.random(n_trips) < 0.08,
                          np.random.choice([6.55, 9.75, 15.00], size=n_trips), 0.0)
    improvement = np.full(n_trips, 0.30)

    total_amount = np.round(
        fare_amount + extra + mta_tax + tip_amount + tolls + improvement, 2
    )

    # ── Otros atributos ──────────────────────────────────────────────────────
    vendor_id      = np.random.choice([1, 2], size=n_trips)
    rate_code_id   = np.random.choice([1, 2, 3, 4, 5], size=n_trips,
                                       p=[0.88, 0.04, 0.03, 0.02, 0.03])
    passenger_cnt  = np.random.choice([1, 2, 3, 4, 5, 6], size=n_trips,
                                       p=[0.71, 0.15, 0.06, 0.04, 0.02, 0.02])
    store_flag     = np.random.choice(["N", "Y"], size=n_trips, p=[0.97, 0.03])
    pu_location_id = _weighted_zones(n_trips)
    do_location_id = _weighted_zones(n_trips)
    congestion_surcharge = np.where(
        (pu_location_id <= 166) | (do_location_id <= 166), 2.75, 0.0
    )

    df = pd.DataFrame({
        "VendorID"              : vendor_id.astype("int8"),
        "tpep_pickup_datetime"  : pickup_dt,
        "tpep_dropoff_datetime" : dropoff_dt,
        "passenger_count"       : passenger_cnt.astype("int8"),
        "trip_distance"         : np.round(trip_distance, 2),
        "RatecodeID"            : rate_code_id.astype("int8"),
        "store_and_fwd_flag"    : store_flag,
        "PULocationID"          : pu_location_id.astype("int16"),
        "DOLocationID"          : do_location_id.astype("int16"),
        "payment_type"          : payment_type.astype("int8"),
        "fare_amount"           : np.round(fare_amount, 2),
        "extra"                 : np.round(extra, 2),
        "mta_tax"               : np.round(mta_tax, 2),
        "tip_amount"            : tip_amount,
        "tolls_amount"          : np.round(tolls, 2),
        "improvement_surcharge" : np.round(improvement, 2),
        "total_amount"          : total_amount,
        "congestion_surcharge"  : np.round(congestion_surcharge, 2),
    })

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(OUTPUT_PATH, index=False)
    logging.info(f"Dataset guardado → {OUTPUT_PATH}  ({len(df):,} registros, {OUTPUT_PATH.stat().st_size/1e6:.1f} MB)")
    return df


if __name__ == "__main__":
    generate()
