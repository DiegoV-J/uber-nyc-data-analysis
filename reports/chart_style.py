"""One corporate visual language for every chart in the executive report.

Why a shared style module
-------------------------
Twelve figures drawn by twelve ad-hoc scripts look like twelve different decks.
This module fixes the palette, the typography, the grid, the number formats and
the "title / subtitle / source" frame in one place, so ``generate_charts`` only
has to describe *data*, never *decoration*.

Typography
----------
Titles use DejaVu Serif (bundled with matplotlib, so no commercial font is
required); axis labels, ticks and legends use DejaVu Sans.  Both are embedded as
Type 42 (TrueType) outlines so the PDFs stay editable and searchable in LaTeX.

The palette is deliberately muted: navy for structure, gold and teal for
emphasis, red only for risk.  No figure uses more than five hues.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Final

import matplotlib as mpl
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.figure import Figure

__all__ = [
    "NAVY",
    "SLATE",
    "SLATE_LIGHT",
    "GOLD",
    "TEAL",
    "RED",
    "GREY",
    "GREY_LIGHT",
    "GRID",
    "PALETTE",
    "CATEGORICAL",
    "SEQ_CMAP",
    "RISK_CMAP",
    "DIVERGING_CMAP",
    "SERIF",
    "SANS",
    "apply_style",
    "decorate",
    "save_figure",
    "thousands",
    "thousands_usd",
    "fmt_int",
    "fmt_usd",
    "fmt_pct",
]

# ---------------------------------------------------------------------------
# Palette
# ---------------------------------------------------------------------------

NAVY: Final[str] = "#14213D"
SLATE: Final[str] = "#2B3A55"
SLATE_LIGHT: Final[str] = "#5A6B8C"
GOLD: Final[str] = "#C9A227"
TEAL: Final[str] = "#1B7F5A"
RED: Final[str] = "#A4303F"
GREY: Final[str] = "#8A8F98"
GREY_LIGHT: Final[str] = "#C8CCD2"
GRID: Final[str] = "#E4E7EB"

PALETTE: Final[dict[str, str]] = {
    "navy": NAVY,
    "slate": SLATE,
    "gold": GOLD,
    "teal": TEAL,
    "red": RED,
    "grey": GREY,
    "grey_light": GREY_LIGHT,
}

#: Fixed hue order for categorical series.  Colour is never the only encoding:
#: every chart also labels its series directly.
CATEGORICAL: Final[tuple[str, ...]] = (NAVY, GOLD, TEAL, SLATE_LIGHT, RED, GREY)

#: Sequential ramp for "more is better" quantities (earnings, speed, density).
SEQ_CMAP: Final[LinearSegmentedColormap] = LinearSegmentedColormap.from_list(
    "tlc_navy_gold", ["#E8EBF1", "#8FA0C0", SLATE, NAVY], N=256
)

#: Sequential ramp for "more is worse" quantities (deadhead, wait, risk).
RISK_CMAP: Final[LinearSegmentedColormap] = LinearSegmentedColormap.from_list(
    "tlc_risk", ["#F2E9E4", "#D9A9A6", "#B85A5E", "#6E1F2A"], N=256
)

#: Diverging ramp for signed quantities centred on zero.
DIVERGING_CMAP: Final[LinearSegmentedColormap] = LinearSegmentedColormap.from_list(
    "tlc_div", [RED, "#F2E9E4", "#FFFFFF", "#C9D6C8", TEAL], N=256
)

SERIF: Final[str] = "DejaVu Serif"
SANS: Final[str] = "DejaVu Sans"


# ---------------------------------------------------------------------------
# Global style
# ---------------------------------------------------------------------------


def apply_style() -> None:
    """Install the report-wide matplotlib defaults (idempotent)."""
    # Seaborn supplies the base "paper" context (font scale, tick padding);
    # every visual decision that matters is then overridden explicitly below,
    # so the figures do not depend on seaborn's own palette or grid choices.
    try:
        import seaborn as sns

        sns.set_theme(style="whitegrid", context="paper", font_scale=1.05)
    except ImportError:  # seaborn is optional; matplotlib alone renders the same output
        pass

    mpl.rcParams.update(
        {
            # Vector text as TrueType, never as Type 3 bitmaps: LaTeX keeps the
            # glyphs selectable and the PDF stays resolution independent.
            "pdf.fonttype": 42,
            "ps.fonttype": 42,
            "pdf.compression": 9,
            "svg.fonttype": "none",
            # Typography: sans by default, serif reserved for titles.
            "font.family": "sans-serif",
            "font.sans-serif": [SANS, "DejaVu Sans", "Arial", "sans-serif"],
            "font.serif": [SERIF, "DejaVu Serif", "serif"],
            "font.size": 9.0,
            "axes.titlesize": 10.0,
            "axes.labelsize": 9.0,
            "xtick.labelsize": 8.2,
            "ytick.labelsize": 8.2,
            "legend.fontsize": 8.2,
            "figure.titlesize": 13.0,
            # No chartjunk: only the bottom/left spines survive, gridlines are
            # light and sit behind the data.
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.edgecolor": SLATE_LIGHT,
            "axes.linewidth": 0.7,
            "axes.labelcolor": SLATE,
            "axes.titlecolor": NAVY,
            "axes.grid": True,
            "axes.axisbelow": True,
            "grid.color": GRID,
            "grid.linewidth": 0.6,
            "grid.alpha": 1.0,
            "xtick.color": SLATE,
            "ytick.color": SLATE,
            "xtick.major.width": 0.6,
            "ytick.major.width": 0.6,
            "legend.frameon": False,
            "lines.linewidth": 1.4,
            "patch.linewidth": 0.4,
            "figure.facecolor": "white",
            "axes.facecolor": "white",
            "savefig.facecolor": "white",
            "figure.dpi": 120,
            "savefig.dpi": 300,
        }
    )


# ---------------------------------------------------------------------------
# Figure furniture
# ---------------------------------------------------------------------------


def decorate(
    fig: Figure,
    title: str,
    subtitle: str,
    source: str,
    *,
    note: str | None = None,
    layout: bool = True,
    rect: tuple[float, float, float, float] = (0.012, 0.055, 0.995, 0.855),
) -> None:
    """Apply the standard title / subtitle / note / source frame and pack the axes.

    ``rect`` is the area left to the axes after the frame is reserved; it is
    passed to ``tight_layout`` so panels never collide with the furniture.
    Set ``layout=False`` when a figure needs an explicit ``subplots_adjust``.

    Long subtitles and source lines are wrapped to the physical width of the
    figure, because a footnote that runs off the page is worse than no footnote.
    """
    width_in = float(fig.get_figwidth())
    height_in = float(fig.get_figheight())
    # Average glyph width at the two footnote sizes; measured empirically on
    # DejaVu Sans and rounded down so the text never touches the right edge.
    subtitle = textwrap.fill(subtitle, width=int(width_in * 15.2))
    source = textwrap.fill(source, width=int(width_in * 18.6))
    note_text = textwrap.fill(note, width=int(width_in * 17.2)) if note else ""

    # Reserve enough room for the stacked footnote block before packing the axes,
    # otherwise a two-line note silently lands on top of the x-axis label.
    line_source = 6.9 * 1.22 / 72.0 / height_in  # figure fraction per source line
    line_note = 7.2 * 1.22 / 72.0 / height_in
    source_lines = source.count("\n") + 1
    note_lines = note_text.count("\n") + 1 if note_text else 0
    needed_bottom = 0.008 + source_lines * line_source + (0.012 + note_lines * line_note if note_text else 0)
    if layout:
        left, bottom, right, top = rect
        fig.tight_layout(rect=(left, max(bottom, needed_bottom + 0.012), right, top))

    fig.text(
        0.012,
        0.985,
        title,
        ha="left",
        va="top",
        fontsize=12.5,
        fontfamily=SERIF,
        fontweight="bold",
        color=NAVY,
    )
    fig.text(
        0.012,
        0.928,
        subtitle,
        ha="left",
        va="top",
        fontsize=8.4,
        fontfamily=SANS,
        color=SLATE_LIGHT,
    )
    # Stack the note immediately above the source line, measured from the top of
    # the (possibly multi-line) source block, so the two can never collide.
    source_top = 0.008 + source_lines * line_source
    fig.text(
        0.012,
        0.008,
        source,
        ha="left",
        va="bottom",
        fontsize=6.9,
        fontfamily=SANS,
        color=GREY,
        style="italic",
    )
    if note_text:
        fig.text(
            0.012,
            source_top + 0.012,
            note_text,
            ha="left",
            va="bottom",
            fontsize=7.2,
            fontfamily=SANS,
            color=NAVY,
        )


def save_figure(fig: Figure, name: str, outdir: Path) -> tuple[Path, Path]:
    """Write ``name.pdf`` (vector, primary) and ``name.png`` (300 dpi) to ``outdir``."""
    outdir.mkdir(parents=True, exist_ok=True)
    pdf_path = outdir / f"{name}.pdf"
    png_path = outdir / f"{name}.png"
    metadata = {
        "Title": name,
        "Creator": "NYC TLC executive publishing engine (matplotlib)",
        "Subject": "NYC TLC real-data analytics platform",
    }
    fig.savefig(pdf_path, format="pdf", metadata=metadata)
    fig.savefig(png_path, format="png", dpi=300, metadata=metadata)
    plt.close(fig)
    return pdf_path, png_path


# ---------------------------------------------------------------------------
# Number formatting for in-figure labels
# ---------------------------------------------------------------------------


def thousands(value: float, _pos: int | None = None) -> str:
    """Axis tick formatter: 1,234,567."""
    return f"{value:,.0f}"


def thousands_usd(value: float, _pos: int | None = None) -> str:
    """Axis tick formatter: $1,234."""
    return f"${value:,.0f}"


def fmt_int(value: float) -> str:
    """Label formatter for integer counts, with thousands separators."""
    return f"{value:,.0f}"


def fmt_usd(value: float, decimals: int = 2) -> str:
    """Label formatter for USD amounts."""
    return f"${value:,.{decimals}f}"


def fmt_pct(value: float, decimals: int = 1) -> str:
    """Label formatter for a percentage already expressed in percent units."""
    return f"{value:.{decimals}f}%"
