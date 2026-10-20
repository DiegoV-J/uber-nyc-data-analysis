"""
NYC TLC Real-Data Analytics Platform
====================================

Production-grade, reproducible analytics engineering package for the New York
City Taxi & Limousine Commission open-data estate.

Layers
------
``config``                 Central paths, business rules and regulatory constants.
``logging_utils``          Structured dual-sink logging (console + JSONL).
``real_data_downloader``   Verified HTTP acquisition of the official TLC data.
``geospatial``             Official shapefile -> GeoJSON, zones, centroids.
``weather_enrichment``     Open-Meteo hourly weather joined to trip demand.
``ingestion``              DuckDB/Polars readers over the raw Parquet lake.
``data_cleaning``          Pandera data contracts, statistical filters, audit.
``feature_engineering``    Take-rate, deadhead, composite score, Markov matrix.
``kpis``                   Aggregated marts for Excel / BI / LaTeX consumers.
``db_loader``              Multi-engine persistence (DuckDB, PostgreSQL, MSSQL).
``main``                   End-to-end orchestrator.
"""

from __future__ import annotations

__all__ = ["PIPELINE_VERSION"]

from src.config import PIPELINE_VERSION

__version__ = PIPELINE_VERSION
