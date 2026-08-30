"""
db_loader.py
------------
Exporta los datos procesados a SQL Server (vía SQLAlchemy / pyodbc)
y genera snapshots CSV/Parquet para auditoría y conexión directa a Tableau.
"""
import pandas as pd
from sqlalchemy import create_engine, text
import logging
from pathlib import Path

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

CHUNK_SIZE = 50_000  # Registros por lote (optimizado para SQL Server BCP-style)


class DatabaseLoader:
    """
    Exporta DataFrames limpios y enriquecidos a:
      - SQL Server (vía SQLAlchemy + pyodbc con fast_executemany=True)
      - Archivos locales (CSV / Parquet) para uso directo en Tableau

    Autenticación Windows (trusted connection):
        connection_string = (
            "mssql+pyodbc://@SERVER/DATABASE"
            "?driver=ODBC+Driver+17+for+SQL+Server"
            "&Trusted_Connection=yes"
        )

    Autenticación SQL:
        connection_string = (
            "mssql+pyodbc://<TU_USUARIO_DE_BASE_DE_DATOS>:<TU_PASSWORD_DE_BASE_DE_DATOS>@<IP_DEL_SERVIDOR_INTERNO>/<NOMBRE_DE_TU_BASE_DE_DATOS>"
            "?driver=ODBC+Driver+17+for+SQL+Server"
        )
    """

    def __init__(self, connection_string: str | None = None):
        self.engine = None
        if connection_string:
            self.engine = create_engine(
                connection_string,
                fast_executemany=True,
                echo=False,
            )
            self._test_connection()

    # ─────────────────────────────────────────────────────────────────────────
    # SQL Server
    # ─────────────────────────────────────────────────────────────────────────
    def load_to_sql(
        self,
        df: pd.DataFrame,
        table_name: str,
        schema: str = "dbo",
        if_exists: str = "append",
        chunksize: int = CHUNK_SIZE,
    ) -> None:
        """
        Inserta el DataFrame en SQL Server en lotes optimizados.

        Args:
            df         : DataFrame a insertar.
            table_name : Nombre de la tabla destino (debe existir en la BD).
            schema     : Esquema SQL (default = 'dbo').
            if_exists  : 'append' | 'replace' | 'fail'.
            chunksize  : Registros por lote.
        """
        if not self.engine:
            raise RuntimeError("No se configuró connection_string. Inicializa DatabaseLoader con una cadena de conexión válida.")

        n_chunks = (len(df) // chunksize) + 1
        logging.info(f"Cargando {len(df):,} registros → [{schema}].[{table_name}] en {n_chunks} lotes...")

        df.to_sql(
            name=table_name,
            con=self.engine,
            schema=schema,
            if_exists=if_exists,
            index=False,
            chunksize=chunksize,
            method="multi",
        )
        logging.info(f"Carga completada exitosamente → [{schema}].[{table_name}]")

    def execute_sql(self, sql: str) -> None:
        """Ejecuta SQL raw (útil para poblar dimensiones estáticas tras la carga)."""
        if not self.engine:
            raise RuntimeError("Motor de BD no inicializado.")
        with self.engine.begin() as conn:
            conn.execute(text(sql))
        logging.info("SQL ejecutado correctamente.")

    # ─────────────────────────────────────────────────────────────────────────
    # Persistencia local
    # ─────────────────────────────────────────────────────────────────────────
    def save_csv(self, df: pd.DataFrame, file_path: str) -> None:
        """Guarda el DataFrame en CSV con índice deshabilitado."""
        out = Path(file_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(out, index=False)
        logging.info(f"CSV guardado → {out}  ({out.stat().st_size / 1e6:.2f} MB)")

    def save_parquet(self, df: pd.DataFrame, file_path: str) -> None:
        """Guarda el DataFrame en Parquet (columnar, comprimido con snappy)."""
        out = Path(file_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(out, index=False, compression="snappy")
        logging.info(f"Parquet guardado → {out}  ({out.stat().st_size / 1e6:.2f} MB)")

    # ─────────────────────────────────────────────────────────────────────────
    # Helpers
    # ─────────────────────────────────────────────────────────────────────────
    def _test_connection(self) -> None:
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            logging.info("Conexión a SQL Server establecida correctamente.")
        except Exception as exc:
            logging.warning(f"No se pudo conectar a SQL Server: {exc}")
            self.engine = None
