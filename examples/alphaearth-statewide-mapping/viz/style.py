# Copyright 2026 The Google Earth Engine Community Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Shared figure style for the blog figures.

Every figure is 6.4 in wide at 250 dpi (1600 px) with a 16:9 or 3:2 aspect.
At a 700 px blog column, 1 pt of font renders at about 1.5 px, so the 9.5 pt
minimum used here displays at 14 px or more. Fonts are Roboto. Categorical
contrasts use Okabe-Ito blue and orange, and sequential ramps are single-hue
with monotonic lightness, so encodings survive common color-vision deficiency
and grayscale printing.
"""

from __future__ import annotations

import os
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap  # noqa: E402

# Palette (Google brand and Material values).
BLUE = "#1A73E8"
BLUE_DARK = "#174EA6"
BLUE_LIGHT = "#D2E3FC"
ORANGE = "#E8710A"
YELLOW = "#F9AB00"
GREEN = "#1E8E3E"
RED = "#D93025"
INK = "#202124"
MUTED = "#5F6368"
HAIRLINE = "#DADCE0"
CANVAS = "#FFFFFF"
SOFT = "#F8F9FA"

# Okabe-Ito (colorblind-safe categorical set).
OI_BLUE = "#0072B2"
OI_ORANGE = "#E69F00"
OI_VERMILLION = "#D55E00"
OI_SKY = "#56B4E9"
OI_GREEN = "#009E73"

# Verbatim attribution required by the dataset terms (catalog page
# GOOGLE_SATELLITE_EMBEDDING_V1_ANNUAL, fetched 2026-12-12).
AE_ATTRIBUTION = ("Data: The AlphaEarth Foundations Satellite Embedding dataset is "
                  "produced by Google and Google DeepMind (CC BY 4.0).")

WIDTH_IN = 6.4
DPI = 250
MIN_PT = 9.5   # 14 px at a 700 px column
H_16_9 = WIDTH_IN * 9 / 16   # 3.6 in
H_3_2 = WIDTH_IN * 2 / 3     # 4.267 in

# Sequential map for similarity scores: near white to Google Blue to navy.
SIMILARITY_CMAP = LinearSegmentedColormap.from_list(
    "similarity", ["#F1F3F4", "#AECBFA", BLUE, BLUE_DARK, "#0B2A5B"])
# Same ramp as a hex list for Earth Engine visualize(palette=...).
SIMILARITY_PALETTE = ["F1F3F4", "AECBFA", "1A73E8", "174EA6", "0B2A5B"]


def _register_roboto() -> str:
    """Registers Roboto from the system font dir and returns the family name."""
    for root in ("/usr/share/fonts/truetype/roboto", "/usr/share/fonts"):
        if not os.path.isdir(root):
            continue
        for dirpath, _, files in os.walk(root):
            for f in files:
                if f.startswith("Roboto") and f.endswith(".ttf"):
                    font_manager.fontManager.addfont(os.path.join(dirpath, f))
        break
    names = {f.name for f in font_manager.fontManager.ttflist}
    return "Roboto" if "Roboto" in names else "DejaVu Sans"


FAMILY = _register_roboto()


def apply() -> None:
    """Applies the house rcParams."""
    plt.rcParams.update({
        "font.family": FAMILY,
        "font.size": 10.5,
        "axes.titlesize": 11,
        "axes.titleweight": "medium",
        "axes.titlelocation": "left",
        "axes.labelsize": 10.5,
        "axes.labelcolor": INK,
        "axes.edgecolor": HAIRLINE,
        "axes.linewidth": 0.8,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "grid.color": "#ECEDEF",
        "grid.linewidth": 0.6,
        "xtick.color": MUTED,
        "ytick.color": MUTED,
        "xtick.labelsize": MIN_PT,
        "ytick.labelsize": MIN_PT,
        "legend.fontsize": MIN_PT,
        "legend.frameon": False,
        "text.color": INK,
        "figure.facecolor": CANVAS,
        "savefig.facecolor": CANVAS,
        "figure.dpi": DPI,
    })


def figure(height_in: float, **kwargs):
    """Returns (fig, axes) at the house width."""
    apply()
    return plt.subplots(figsize=(WIDTH_IN, height_in), **kwargs)


def inch_y(fig, inches: float) -> float:
    """Converts a distance in inches to a figure-fraction height."""
    return inches / fig.get_figheight()


def headline(fig, title: str, subtitle: str | None = None) -> float:
    """Puts a left-aligned title and subtitle at the top.

    Returns the figure-fraction y of the bottom of the header block.
    """
    top = 1 - inch_y(fig, 0.10)
    fig.text(0.025, top, title, ha="left", va="top", fontsize=13.5,
             fontweight="bold", color=INK)
    bottom = top - inch_y(fig, 0.28)
    if subtitle:
        fig.text(0.025, bottom, subtitle, ha="left", va="top",
                 fontsize=10.5, color=MUTED)
        bottom -= inch_y(fig, 0.22)
    return bottom


def source_line(fig, text: str) -> float:
    """Writes the source and attribution lines at the bottom left.

    Returns the figure-fraction y of the top of the footer block.
    """
    import textwrap
    text = "\n".join(textwrap.fill(par, width=int(96 * fig.get_figwidth() / WIDTH_IN))
                     for par in text.split("\n"))
    lines = text.count("\n") + 1
    fig.text(0.025, inch_y(fig, 0.06), text, ha="left", va="bottom",
             fontsize=MIN_PT, color=MUTED, linespacing=1.15)
    return inch_y(fig, 0.06 + lines * 0.18)


def north_arrow(ax, x: float = 0.94, y: float = 0.80, size_in: float = 0.22,
                color: str = INK, halo: str | None = None) -> None:
    """Draws a small north arrow in axes coordinates (fixed physical length)."""
    import matplotlib.patheffects as pe
    fig = ax.get_figure()
    ax_h_in = ax.get_position().height * fig.get_figheight()
    dy = size_in / max(ax_h_in, 0.5)
    eff = [pe.withStroke(linewidth=2.5, foreground=halo)] if halo else None
    ax.annotate("", xy=(x, y + dy), xytext=(x, y),
                xycoords="axes fraction",
                arrowprops=dict(arrowstyle="-|>", color=color, lw=1.6,
                                mutation_scale=11, path_effects=eff),
                zorder=8)
    ax.text(x, y + dy + 0.015, "N", transform=ax.transAxes, ha="center",
            va="bottom", fontsize=MIN_PT, fontweight="bold", color=color,
            path_effects=eff, zorder=8)


def save(fig, path: str | Path) -> Path:
    """Saves at the house width (no tight bbox, so the width stays exact)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=DPI)
    plt.close(fig)
    return path
