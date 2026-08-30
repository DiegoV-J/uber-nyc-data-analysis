"""
ingestion.py
------------
Módulo de ingesta de datos NYC TLC Trip Record.
Soporta archivos Parquet y CSV con auditoría completa de calidad post-carga.
"""
import pandas as pd
import logging
from pathlib import Path

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

EXPECTED_COLUMNS = [
    "VendorID", "tpep_pickup_datetime", "tpep_dropoff_datetime",
    "passenger_count", "trip_distance", "RatecodeID",
    "store_and_fwd_flag", "PULocationID", "DOLocationID",
    "payment_type", "fare_amount", "extra", "mta_tax",
    "tip_amount", "tolls_amount", "improvement_surcharge",
    "total_amount", "congestion_surcharge"
]


class DataIngestor:
    """
    Responsable de la ingesta de datos brutos (raw) de NYC TLC desde el filesystem.
    Soporta archivos Parquet y CSV con auditoría de calidad al momento de carga.
    """

    def __init__(self, data_path: str):
        self.data_path = Path(data_path)

    # ─────────────────────────────────────────────────────────────────────────
    # API pública
    # ─────────────────────────────────────────────────────────────────────────
    def load_data(self, file_name: str, sample_size: int | None = None) -> pd.DataFrame:
        """
        Carga datos desde un archivo Parquet o CSV.

        Args:
            file_name    : Nombre del archivo dentro del directorio `data_path`.
            sample_size  : Si se especifica, devuelve una muestra aleatoria de ese tamaño.

        Returns:
            pd.DataFrame con los datos cargados y auditados.
        """
        file_path = self.data_path / file_name
        self._assert_file_exists(file_path)

        logging.info(f"Cargando → {file_path}")
        df = self._read_file(file_path, sample_size)

        self._validate_schema(df)
        self._audit(df)
        return df

    def load_lookup_table(self, file_name: str) -> pd.DataFrame:
        """Carga una tabla de dimensiones/lookup desde `data/lookup_tables/`."""
        lookup_root = self.data_path.parent / "lookup_tables"
        file_path   = lookup_root / file_name
        self._assert_file_exists(file_path)
        logging.info(f"Cargando lookup → {file_path}")
        return pd.read_csv(file_path, dtype=str)

    # ─────────────────────────────────────────────────────────────────────────
    # Helpers privados
    # ─────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _assert_file_exists(path: Path) -> None:
        if not path.exists():
            raise FileNotFoundError(f"Archivo no encontrado: {path}")

    @staticmethod
    def _read_file(path: Path, sample_size: int | None) -> pd.DataFrame:
        """Despacha la lectura según la extensión del archivo."""
        if path.suffix == ".parquet":
            df = pd.read_parquet(path)
            if sample_size:
                df = df.sample(n=min(sample_size, len(df)), random_state=42)
        elif path.suffix == ".csv":
            if sample_size:
                df = pd.read_csv(path, nrows=sample_size)
            else:
                df = pd.read_csv(path)
        else:
            raise ValueError(f"Formato no soportado: {path.suffix}. Usa .parquet o .csv")
        return df

    @staticmethod
    def _validate_schema(df: pd.DataFrame) -> None:
        """Alerta sobre columnas faltantes respecto al esquema TLC estándar."""
        missing = set(EXPECTED_COLUMNS) - set(df.columns)
        if missing:
            logging.warning(f"Columnas faltantes respecto al esquema TLC: {missing}")
        else:
            logging.info("Esquema de columnas validado correctamente.")

    @staticmethod
    def _audit(df: pd.DataFrame) -> None:
        """Imprime estadísticas de calidad post-carga."""
        total_rows, total_cols = df.shape
        null_pct = (df.isnull().sum() / total_rows * 100).round(2)
        nulls_relevantes = null_pct[null_pct > 0]

        logging.info("=" * 55)
        logging.info(f"  AUDITORÍA DE INGESTA")
        logging.info("=" * 55)
        logging.info(f"  Filas        : {total_rows:>12,}")
        logging.info(f"  Columnas     : {total_cols:>12}")
        logging.info(f"  Memoria (MB) : {df.memory_usage(deep=True).sum() / 1e6:>12.2f}")
        if not nulls_relevantes.empty:
            logging.info(f"  Nulos (%)    :\n{nulls_relevantes.to_string()}")
        else:
            logging.info("  Nulos (%)    : 0% en todas las columnas")
        logging.info("=" * 55)


if __name__ == "__main__":
    ingestor = DataIngestor("../data/raw")
    df = ingestor.load_data("yellow_tripdata_synthetic.parquet", sample_size=5_000)
    print(df.head())
    print(df.describe())
