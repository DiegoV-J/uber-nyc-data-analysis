"""
data_cleaning.py
----------------
Pipeline de limpieza y normalización de datos NYC TLC.
Implementa validación estadística, gestión de nulos, corrección
de tipos y filtrado de anomalías operativas documentadas por TLC.
"""
import pandas as pd
import numpy as np
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Umbrales operativos documentados (NYC TLC data dictionary)
MIN_FARE          = 2.50       # Tarifa mínima regulada
MAX_FARE          = 500.00
MIN_DISTANCE_MI   = 0.01
MAX_DISTANCE_MI   = 100.0
MAX_DURATION_MINS = 300.0      # 5 horas máximo para un viaje
MIN_SPEED_MPH     = 0.5
MAX_SPEED_MPH     = 80.0
VALID_PU_LOCATIONS = set(range(1, 264))   # Zonas TLC 1-263


class DataCleaner:
    """
    Pipeline de limpieza estadística y validación de calidad para datos TLC.

    Uso:
        cleaner = DataCleaner(df_raw)
        df_clean = cleaner.clean()
    """

    def __init__(self, df: pd.DataFrame):
        self.df = df.copy()
        self._initial_rows = len(self.df)
        self._log_step("DataCleaner inicializado", 0)

    # ─────────────────────────────────────────────────────────────────────────
    # API pública
    # ─────────────────────────────────────────────────────────────────────────
    def clean(self) -> pd.DataFrame:
        """Ejecuta el pipeline completo de limpieza."""
        (
            self._cast_dtypes()
                ._drop_critical_nulls()
                ._impute_non_critical_nulls()
                ._filter_temporal_anomalies()
                ._filter_operational_anomalies()
                ._filter_geographic_anomalies()
                ._rename_for_warehouse()
        )
        self._summary()
        return self.df

    # ─────────────────────────────────────────────────────────────────────────
    # Etapas privadas (encadenables)
    # ─────────────────────────────────────────────────────────────────────────
    def _cast_dtypes(self) -> "DataCleaner":
        """Normaliza tipos de datos para eficiencia de memoria y consistencia."""
        logging.info("Normalizando tipos de datos...")
        self.df["tpep_pickup_datetime"]  = pd.to_datetime(self.df["tpep_pickup_datetime"],  errors="coerce")
        self.df["tpep_dropoff_datetime"] = pd.to_datetime(self.df["tpep_dropoff_datetime"], errors="coerce")

        int8_cols  = ["VendorID", "passenger_count", "RatecodeID", "payment_type"]
        int16_cols = ["PULocationID", "DOLocationID"]
        float_cols = ["trip_distance", "fare_amount", "extra", "mta_tax",
                      "tip_amount", "tolls_amount", "total_amount", "congestion_surcharge"]

        for col in int8_cols:
            if col in self.df.columns:
                self.df[col] = pd.to_numeric(self.df[col], errors="coerce").astype("Int8")
        for col in int16_cols:
            if col in self.df.columns:
                self.df[col] = pd.to_numeric(self.df[col], errors="coerce").astype("Int16")
        for col in float_cols:
            if col in self.df.columns:
                self.df[col] = pd.to_numeric(self.df[col], errors="coerce").astype("float32")
        return self

    def _drop_critical_nulls(self) -> "DataCleaner":
        """Elimina filas con nulos en columnas que no admiten imputación."""
        critical = [
            "tpep_pickup_datetime", "tpep_dropoff_datetime",
            "PULocationID", "DOLocationID",
            "trip_distance", "fare_amount"
        ]
        before = len(self.df)
        self.df.dropna(subset=critical, inplace=True)
        self._log_step("Eliminación de nulos críticos", before - len(self.df))
        return self

    def _impute_non_critical_nulls(self) -> "DataCleaner":
        """Imputa valores nulos en columnas no críticas con valores default razonables."""
        impute_map = {
            "RatecodeID"      : 1,    # Standard rate
            "payment_type"    : 5,    # Unknown
            "passenger_count" : 1,    # Imputación conservadora
            "extra"           : 0.0,
            "mta_tax"         : 0.50,
            "improvement_surcharge": 0.30,
            "congestion_surcharge" : 0.0,
            "tip_amount"      : 0.0,
            "tolls_amount"    : 0.0,
        }
        for col, val in impute_map.items():
            if col in self.df.columns:
                self.df[col] = self.df[col].fillna(val)
        logging.info("Imputación de nulos no críticos completada.")
        return self

    def _filter_temporal_anomalies(self) -> "DataCleaner":
        """Filtra viajes con timestamps inconsistentes."""
        before = len(self.df)
        duration_mins = (
            self.df["tpep_dropoff_datetime"] - self.df["tpep_pickup_datetime"]
        ).dt.total_seconds() / 60.0

        mask = (duration_mins > 0) & (duration_mins <= MAX_DURATION_MINS)
        self.df = self.df[mask].copy()
        self.df["trip_duration_mins"] = duration_mins[mask].astype("float32")
        self._log_step("Filtrado temporal (duración inválida)", before - len(self.df))
        return self

    def _filter_operational_anomalies(self) -> "DataCleaner":
        """Descarta viajes con tarifas, distancias o velocidades imposibles."""
        before = len(self.df)

        self.df = self.df[
            (self.df["fare_amount"]    >= MIN_FARE) &
            (self.df["fare_amount"]    <= MAX_FARE) &
            (self.df["trip_distance"]  >= MIN_DISTANCE_MI) &
            (self.df["trip_distance"]  <= MAX_DISTANCE_MI) &
            (self.df["total_amount"]   > 0)
        ].copy()

        # Velocidad media proxy
        speed = self.df["trip_distance"] / (self.df["trip_duration_mins"] / 60.0)
        self.df = self.df[(speed >= MIN_SPEED_MPH) & (speed <= MAX_SPEED_MPH)].copy()
        self._log_step("Filtrado operativo (velocidad/tarifa fuera de rango)", before - len(self.df))
        return self

    def _filter_geographic_anomalies(self) -> "DataCleaner":
        """Filtra zonas TLC fuera del rango válido 1-263."""
        before = len(self.df)
        self.df = self.df[
            self.df["PULocationID"].isin(VALID_PU_LOCATIONS) &
            self.df["DOLocationID"].isin(VALID_PU_LOCATIONS)
        ].copy()
        self._log_step("Filtrado geográfico (zonas inválidas)", before - len(self.df))
        return self

    def _rename_for_warehouse(self) -> "DataCleaner":
        """Renombra columnas a snake_case consistente para carga al Data Warehouse."""
        rename_map = {
            "VendorID"              : "vendor_id",
            "tpep_pickup_datetime"  : "pickup_datetime",
            "tpep_dropoff_datetime" : "dropoff_datetime",
            "RatecodeID"            : "rate_code_id",
            "store_and_fwd_flag"    : "store_and_fwd_flag",
        }
        self.df.rename(columns=rename_map, inplace=True)
        return self

    # ─────────────────────────────────────────────────────────────────────────
    # Utilidades de logging
    # ─────────────────────────────────────────────────────────────────────────
    def _log_step(self, step: str, dropped: int) -> None:
        remaining = len(self.df)
        if self._initial_rows > 0:
            pct = dropped / self._initial_rows * 100
            logging.info(f"[{step}] Descartados: {dropped:,} ({pct:.2f}%)  |  Restantes: {remaining:,}")

    def _summary(self) -> None:
        total_dropped = self._initial_rows - len(self.df)
        retention = (len(self.df) / self._initial_rows * 100) if self._initial_rows else 0
        logging.info("=" * 55)
        logging.info(f"  RESUMEN DE LIMPIEZA")
        logging.info(f"  Registros originales : {self._initial_rows:>10,}")
        logging.info(f"  Registros eliminados : {total_dropped:>10,}")
        logging.info(f"  Registros limpios    : {len(self.df):>10,}")
        logging.info(f"  Tasa de retención    : {retention:>9.2f}%")
        logging.info("=" * 55)
