"""Executive publishing engine for the NYC TLC analytics platform.

This package turns the real-data marts under ``data/processed`` into a
publication-grade, bilingual (English/Spanish) PDF report:

``reports.chart_style``
    One shared matplotlib/seaborn corporate style so every figure in the
    document looks like it came from the same deck.
``reports.generate_charts``
    Renders the twelve vector figures (PDF for LaTeX, 300 dpi PNG for review).
``reports.generate_report``
    Renders the LaTeX bodies with Jinja2 and compiles them with tectonic.

Nothing here invents a number: every value is read from the marts, the KPI
snapshot or the data-quality audit produced by the real pipeline.  Run
``python -m reports.generate_report --lang both`` for the whole build.
"""

from __future__ import annotations

__all__ = ["__version__"]

#: Version of the publishing engine itself (independent of the pipeline version).
__version__ = "1.0.0"
