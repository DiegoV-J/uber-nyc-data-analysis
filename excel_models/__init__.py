"""Excel modelling layer for the NYC TLC analytics platform.

Why: the analytical stack already produces validated CSV marts, but decision
makers consume those numbers in spreadsheets. This package turns the marts into
two presentation-grade workbooks without re-deriving any KPI: every figure is
read from ``data/processed`` and every derived column that a user may want to
flex is a live Excel formula.

The package is intentionally small and importable (no hyphen in the directory
name) so the builders can be executed with ``python -m``.
"""

from __future__ import annotations

__all__ = ["__version__"]
__version__ = "2.0.0"
