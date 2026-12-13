"""Business-intelligence artefacts for the NYC TLC analytics platform.

This package turns the *already materialised* marts and the DuckDB warehouse
into the three deliverables a BI team actually needs:

* :mod:`bi_analytics.build_bi_assets` -- one idempotent entry point that
  validates the data contract and regenerates every artefact below.
* :mod:`bi_analytics.superset` -- a deployable Superset 4.x stack (compose,
  DuckDB dialect, REST bootstrap, import-ready dashboard export).
* :mod:`bi_analytics.tableau` -- a real ``.twb`` workbook with calculated
  fields, worksheets and a dashboard, plus the LOD documentation.
* :mod:`bi_analytics.powerbi` -- a PBIP/TMDL project with Power Query M and a
  production DAX measure catalogue.

Why a dedicated package?
    The BI layer is *derived* from the data contract in
    ``data/processed/marts/marts_manifest.json``.  Keeping it in its own
    package means it can be regenerated, tested and reviewed without touching
    the ingestion pipeline, and it makes the semantic layer the single source
    of truth that all three tools are validated against.

Design rules enforced by the build script
-----------------------------------------
* Real data only: every number, column and row count comes from the marts or
  the warehouse at build time; nothing is invented.
* Fails loudly: a missing column aborts the build with the exact column name
  instead of emitting a plausible-looking but wrong artefact.
* Idempotent: repeated runs over the same marts produce byte-identical output
  (the single ``generated_at`` stamp is the mart build time, not wall clock).
"""

from __future__ import annotations

__all__ = ["__version__", "BI_PACKAGE_VERSION"]

#: Version of the BI toolkit itself (independent from the pipeline version in
#: :mod:`src.config`, which versions the data contract).
__version__ = "1.0.0"

#: Kept under a second, more explicit name for readability inside generators.
BI_PACKAGE_VERSION: str = __version__
