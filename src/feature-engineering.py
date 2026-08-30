"""
feature_engineering.py
-----------------------
Transforma los datos limpios de NYC TLC en features de alto valor analítico
para modelado de demanda, optimización de turnos y análisis de unit economics.
"""
import pandas as pd
import numpy as np
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Franjas horarias operativas
TIME_SLOTS = {
    "Late Night"  : (0, 5),
    "Early Morning": (5, 9),
    "Midday"      : (9, 16),
    "Rush Hour"   : (16, 20),
    "Evening"     : (20, 24),
}

DAY_NAMES = {0: "Monday", 1: "Tuesday", 2: "Wednesday",
             3: "Thursday", 4: "Friday", 5: "Saturday", 6: "Sunday"}


class FeatureEngineer:
    """
    Construye variables derivadas orientadas al análisis de demanda,
    rentabilidad del conductor y segmentación temporal-geoespacial.
    """

    def __init__(self, df: pd.DataFrame):
        self.df = df.copy()

    # ─────────────────────────────────────────────────────────────────────────
    # API pública
    # ─────────────────────────────────────────────────────────────────────────
    def process(self) -> pd.DataFrame:
        """Ejecuta el pipeline completo de feature engineering.
        Los timestamps raw se conservan para permitir agregaciones posteriores.
        Llama a `get_exportable()` para obtener la versión sin columnas de fecha raw.
        """
        logging.info("Iniciando Feature Engineering...")
        (
            self._time_features()
                ._speed_features()
                ._revenue_features()
                ._tip_features()
                ._categorical_labels()
                ._segment_efficiency()
        )
        logging.info(f"Feature Engineering completo. Shape final: {self.df.shape}")
        return self.df

    def get_exportable(self) -> pd.DataFrame:
        """Retorna el DataFrame sin columnas de timestamp raw (listo para exportar)."""
        return self.df.drop(columns=["pickup_datetime", "dropoff_datetime"], errors="ignore")

    def compute_zone_profiles(self) -> pd.DataFrame:
        """
        Genera tabla de perfiles de rentabilidad por zona de recogida (PULocationID).
        Útil como tabla agregada para Tableau o para el modelo estrella.
        """
        logging.info("Calculando perfiles de zona...")

        profile = (
            self.df.groupby("PULocationID")
            .agg(
                total_trips          = ("fare_amount", "count"),
                avg_fare             = ("fare_amount", "mean"),
                avg_revenue_per_min  = ("revenue_per_minute", "mean"),
                avg_revenue_per_mile = ("revenue_per_mile", "mean"),
                avg_tip_ratio        = ("tip_ratio", "mean"),
                avg_speed_mph        = ("avg_speed_mph", "mean"),
                p75_fare             = ("fare_amount", lambda x: x.quantile(0.75)),
                median_duration_mins = ("trip_duration_mins", "median"),
            )
            .reset_index()
            .assign(
                composite_score = lambda d: (
                    0.50 * d["avg_revenue_per_min"] +
                    0.30 * d["avg_tip_ratio"] * d["avg_fare"] +
                    0.20 * (1 / d["avg_speed_mph"].replace(0, np.nan))
                )
            )
            .sort_values("composite_score", ascending=False)
            .assign(zone_rank = lambda d: range(1, len(d) + 1))
        )
        return profile

    def compute_hourly_demand(self) -> pd.DataFrame:
        """Demanda horaria por zona: viajes, ingreso y velocidad media."""
        group_cols = ["PULocationID", "pickup_hour"]
        return (
            self.df.groupby(group_cols)
            .agg(
                trips        = ("fare_amount", "count"),
                avg_revenue  = ("total_amount", "mean"),
                avg_speed    = ("avg_speed_mph", "mean"),
            )
            .reset_index()
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Etapas de transformación privadas
    # ─────────────────────────────────────────────────────────────────────────
    def _time_features(self) -> "FeatureEngineer":
        """Variables derivadas de los timestamps de recogida."""
        pickup = pd.to_datetime(self.df["pickup_datetime"])

        self.df["pickup_hour"]        = pickup.dt.hour.astype("int8")
        self.df["pickup_day_of_week"] = pickup.dt.dayofweek.astype("int8")
        self.df["pickup_month"]       = pickup.dt.month.astype("int8")
        self.df["pickup_date"]        = pickup.dt.date

        # Indicadores binarios
        self.df["is_weekend"]   = self.df["pickup_day_of_week"].isin([5, 6]).astype("int8")
        self.df["is_rush_hour"] = (
            (self.df["is_weekend"] == 0) &
            (self.df["pickup_hour"].between(7, 9) | self.df["pickup_hour"].between(16, 19))
        ).astype("int8")

        # Franja horaria descriptiva
        def get_slot(hour: int) -> str:
            for slot, (lo, hi) in TIME_SLOTS.items():
                if lo <= hour < hi:
                    return slot
            return "Late Night"

        self.df["time_slot"] = self.df["pickup_hour"].map(get_slot).astype("category")
        return self

    def _speed_features(self) -> "FeatureEngineer":
        """Velocidad media en millas por hora."""
        hours = self.df["trip_duration_mins"] / 60.0
        self.df["avg_speed_mph"] = (self.df["trip_distance"] / hours.replace(0, np.nan)).round(2)
        return self

    def _revenue_features(self) -> "FeatureEngineer":
        """Métricas de ingreso del conductor por unidad de tiempo y distancia."""
        self.df["revenue_per_minute"] = (
            self.df["fare_amount"] / self.df["trip_duration_mins"].replace(0, np.nan)
        ).round(4)

        self.df["revenue_per_mile"] = (
            self.df["fare_amount"] / self.df["trip_distance"].replace(0, np.nan)
        ).round(4)

        # Ingreso total del conductor por hora trabajada (proxy)
        self.df["driver_gross_hourly"] = (self.df["revenue_per_minute"] * 60).round(2)
        return self

    def _tip_features(self) -> "FeatureEngineer":
        """Ratio de propina y categorización."""
        self.df["tip_ratio"] = (
            self.df["tip_amount"] / self.df["fare_amount"].replace(0, np.nan)
        ).round(4)

        # Segmento de propina
        self.df["tip_segment"] = pd.cut(
            self.df["tip_ratio"].fillna(0),
            bins=[-0.001, 0.001, 0.149, 0.199, 0.249, float("inf")],
            labels=["No Tip", "<15%", "15%", "20%", ">20%"]
        )
        return self

    def _categorical_labels(self) -> "FeatureEngineer":
        """Añade etiquetas descriptivas a variables categóricas."""
        self.df["day_name"] = self.df["pickup_day_of_week"].map(DAY_NAMES).astype("category")

        payment_map = {1: "Credit Card", 2: "Cash", 3: "No Charge", 4: "Dispute", 5: "Unknown"}
        self.df["payment_label"] = self.df["payment_type"].map(payment_map).astype("category")
        return self

    def _segment_efficiency(self) -> "FeatureEngineer":
        """
        Clasifica cada viaje por su eficiencia horaria en cuartiles.
        Quartile 4 = top 25% más rentable por minuto.
        """
        self.df["revenue_quartile"] = pd.qcut(
            self.df["revenue_per_minute"].clip(lower=0),
            q=4,
            labels=["Q1 - Low", "Q2 - Mid-Low", "Q3 - Mid-High", "Q4 - High"]
        )
        return self

    def _drop_raw_timestamps(self) -> "FeatureEngineer":
        """Elimina columnas de timestamp raw (ya no necesarias tras extraer features)."""
        self.df.drop(columns=["pickup_datetime", "dropoff_datetime"], errors="ignore", inplace=True)
        return self
