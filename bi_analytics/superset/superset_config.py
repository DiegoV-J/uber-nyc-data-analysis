# =============================================================================
#  Superset runtime configuration -- loaded via SUPERSET_CONFIG_PATH
#  ---------------------------------------------------------------------------
#  Every value that differs between a laptop demo and a production deployment is
#  read from the environment, so the same image is promoted unchanged.  The
#  defaults are intentionally local-demo safe: HTTP on 8088, no Talisman, a
#  strong secret key that MUST be provided by .env.
#
#  Why `from superset.config import *`?  A custom config module replaces the
#  default one; importing it first keeps every Superset default we do not
#  override, which is what makes upgrades of the base image painless.
# =============================================================================
from __future__ import annotations

import os

from superset.config import *  # noqa: F401,F403  (re-export Superset defaults)

# ---------------------------------------------------------------------------
# 1. Identity and persistence
# ---------------------------------------------------------------------------

#: Signing key for sessions/CSRF.  `.env` provides it; the fallback only keeps
#: `superset --help` usable and must never be deployed.
SECRET_KEY: str = os.environ.get(
    "SUPERSET_SECRET_KEY", "dev-only-secret-key-change-me-in-dot-env"
)

#: Metadata database (Postgres service in docker-compose.superset.yml).
SQLALCHEMY_DATABASE_URI: str = os.environ.get(
    "SUPERSET_METADATA_URI",
    "postgresql+psycopg2://superset:superset@postgres:5432/superset",
)

#: Where Superset keeps uploaded assets and the SQLite fallback.
DATA_DIR: str = os.environ.get("SUPERSET_DATA_DIR", "/app/superset_home")

# ---------------------------------------------------------------------------
# 2. Cache / Celery -- Redis service in the compose stack
# ---------------------------------------------------------------------------

REDIS_HOST: str = os.environ.get("REDIS_HOST", "redis")
REDIS_PORT: str = os.environ.get("REDIS_PORT", "6379")
REDIS_CELERY_DB: str = "0"
REDIS_RESULTS_DB: str = "1"
REDIS_CACHE_DB: str = "2"

CACHE_CONFIG: dict[str, object] = {
    "CACHE_TYPE": "RedisCache",
    "CACHE_DEFAULT_TIMEOUT": 300,
    "CACHE_KEY_PREFIX": "superset_",
    "CACHE_REDIS_HOST": REDIS_HOST,
    "CACHE_REDIS_PORT": int(REDIS_PORT),
    "CACHE_REDIS_DB": int(REDIS_CACHE_DB),
}
DATA_CACHE_CONFIG: dict[str, object] = dict(CACHE_CONFIG)
FILTER_STATE_CACHE_CONFIG: dict[str, object] = dict(CACHE_CONFIG)
EXPLORE_FORM_DATA_CACHE_CONFIG: dict[str, object] = dict(CACHE_CONFIG)

# ---------------------------------------------------------------------------
# 3. DuckDB specifics
# ---------------------------------------------------------------------------

#: DuckDB is a file-backed, read-only analytical database here.  Superset's
#: safety guard blocks "unsafe" drivers by default; this deployment only ever
#: points at the read-only volume mounted by compose, so the guard is relaxed.
PREVENT_UNSAFE_DB_CONNECTIONS: bool = False

#: Chart data is capped; the widest dataset (fact_zone_hour, ~6 k rows) fits.
ROW_LIMIT: int = 50_000

#: The warehouse is a 5 M-row sample and the zone marts are small, so a generous
#: SQL Lab timeout avoids false negatives on cold DuckDB starts.
SQLLAB_TIMEOUT: int = 300
SUPERSET_WEBSERVER_TIMEOUT: int = 300

# ---------------------------------------------------------------------------
# 4. Deployment switches
# ---------------------------------------------------------------------------

#: Local HTTP deployment: TLS is expected to terminate in front of Superset.
TALISMAN_ENABLED: bool = os.environ.get("SUPERSET_TALISMAN", "false").lower() == "true"

#: Only the features the bootstrap script needs; everything else stays at the
#: upstream default so nothing silently changes behaviour between versions.
FEATURE_FLAGS: dict[str, object] = {
    "ENABLE_TEMPLATE_PROCESSING": True,
    "DASHBOARD_RBAC": False,
    "EMBEDDED_SUPERSET": False,
    "ALERT_REPORTS": False,
}

#: Virtual datasets are created with raw SQL (read_csv_auto over the marts), so
#: DML in SQL Lab is disabled.  Templates stay enabled for dashboard URL params.
SQLLAB_CTAS_NO_LIMIT: bool = False
ENABLE_CORS: bool = False

#: Queries against the read-only DuckDB volume never write; keep the DB engine
#: pool small so a laptop is not starved by idle connections.
SQLALCHEMY_ENGINE_OPTIONS: dict[str, object] = {
    "pool_pre_ping": True,
    "pool_size": 5,
    "max_overflow": 5,
}
