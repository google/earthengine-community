#!/usr/bin/env python3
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
"""Generates the blog architecture diagram as a one-page draw.io file.

Usage: python3 gen_architecture.py OUT.drawio

The canvas is 800 x 540 css px (about 3:2) and is rendered at 2x (1600 px wide).
The smallest text is 16 px, so it displays at 14 px in a 700 px blog column. Every x, y, width, and height sits on a
10 px grid. Icons are draw.io Google Cloud stencils (gcp3 multi-color family
for products, gcp2 mono stencils for people and devices).
"""
import html
import sys

OUT = sys.argv[1] if len(sys.argv) > 1 else "architecture.drawio"

# Labels that depend on the method. Keep in sync with method.md.
REF_TITLE = "USGS solar database"
REF_SUB = "USPVDB v4.0, examples + accuracy"

BLUE = "#1A73E8"
BLUE_TINT = "#E8F0FE"
INK = "#202124"
MUTED = "#5F6368"
HAIR = "#DADCE0"
ZONE = "#F8F9FA"
GREEN = "#137333"
GREEN_TINT = "#E6F4EA"
FONT = "fontFamily=Roboto;"

# key -> (style, box w, box h)
ICON = {
    "analyst": ("sketch=0;html=1;aspect=fixed;strokeColor=none;shadow=0;fillColor=#5F6368;"
                "shape=mxgraph.gcp2.users;", 60, 40),
    "laptop": ("sketch=0;html=1;aspect=fixed;strokeColor=none;shadow=0;fillColor=#5F6368;"
               "shape=mxgraph.gcp2.laptop;", 60, 40),
    "geo": ("sketch=0;html=1;aspect=fixed;pointerEvents=1;strokeColor=none;fillColor=#4285F4;"
            "shape=mxgraph.gcp3.mapsgeospatial;", 40, 40),
    "gcs": ("sketch=0;html=1;aspect=fixed;pointerEvents=1;strokeColor=none;fillColor=#4285F4;"
            "shape=mxgraph.gcp3.cloud_storage;", 40, 40),
    "bq": ("sketch=0;html=1;aspect=fixed;pointerEvents=1;strokeColor=none;fillColor=#4285F4;"
           "shape=mxgraph.gcp3.bigquery;", 40, 40),
}

cells = []
_id = [0]
CUR = ["1"]
ABS = {"1": (0, 0)}


def nid(p="c"):
    _id[0] += 1
    return f"{p}{_id[0]}"


def esc(s):
    return html.escape(s, quote=True)


def vertex(x, y, w, h, value, style, parent=None, cid=None):
    """x, y are absolute page coordinates. They are stored relative to the parent."""
    parent = parent or CUR[-1]
    cid = cid or nid()
    ox, oy = ABS[parent]
    ABS[cid] = (x, y)
    cells.append(
        f'<mxCell id="{cid}" value="{esc(value)}" style="{style}" vertex="1" parent="{parent}">'
        f'<mxGeometry x="{x - ox}" y="{y - oy}" width="{w}" height="{h}" as="geometry"/></mxCell>')
    return cid


def edge(src, tgt, style, points=(), parent="1"):
    cid = nid("e")
    pts = ""
    if points:
        pts = "<Array as=\"points\">" + "".join(
            f'<mxPoint x="{x}" y="{y}"/>' for x, y in points) + "</Array>"
    cells.append(
        f'<mxCell id="{cid}" value="" style="{style}" edge="1" parent="{parent}" '
        f'source="{src}" target="{tgt}"><mxGeometry relative="1" as="geometry">{pts}'
        f'</mxGeometry></mxCell>')
    return cid


def text(x, y, w, h, value, size=14, color=INK, bold=False, align="left", valign="middle"):
    st = (f"text;html=1;whiteSpace=wrap;{FONT}fontSize={size};fontColor={color};"
          f"align={align};verticalAlign={valign};strokeColor=none;fillColor=none;spacing=0;"
          f"{'fontStyle=1;' if bold else ''}")
    return vertex(x, y, w, h, value, st)


def zone(x, y, w, h, title, sub="", fill=ZONE, stroke=HAIR, title_color=INK, title_x=None):
    st = (f"rounded=1;arcSize=8;absoluteArcSize=1;html=1;fillColor={fill};strokeColor={stroke};"
          f"strokeWidth={2 if stroke == BLUE else 1};container=1;collapsible=0;")
    zid = vertex(x, y, w, h, "", st)
    CUR.append(zid)
    tx = title_x or (x + 20)
    text(tx, y + 10, x + w - 20 - tx, 30, title, size=18, color=title_color, bold=True)
    if sub:
        text(tx, y + 40, x + w - 20 - tx, 20, sub, size=16, color=MUTED)
    CUR.pop()
    return zid


def icon(key, x, y, label, sub="", lw=140):
    """Icon box top-left at (x, y). Caption is centered below the box."""
    st, w, h = ICON[key]
    iid = vertex(x, y, w, h, "", st)
    lx = x + w // 2 - lw // 2
    text(lx, y + h + 10, lw, 20, label, size=16, bold=True, align="center")
    if sub:
        text(lx, y + h + 30, lw, 20, sub, size=16, color=MUTED, align="center")
    return iid


def chip(x, y, w, h, title, sub, fill=BLUE_TINT):
    st = (f"rounded=1;arcSize=10;absoluteArcSize=1;html=1;whiteSpace=wrap;fillColor={fill};"
          f"strokeColor=none;{FONT}fontSize=16;fontColor={INK};align=center;verticalAlign=middle;"
          "spacing=8;")
    val = (f"<b>{esc(title)}</b><br><font style=\"font-size:16px\" color=\"{MUTED}\">"
           f"{esc(sub)}</font>")
    return vertex(x, y, w, h, val, st)


E_PRIMARY = (f"edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;strokeColor={INK};strokeWidth=2;"
             "endArrow=block;endFill=1;endSize=7;")
E_OPTIONAL = (f"edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;strokeColor={MUTED};strokeWidth=2;"
              "endArrow=block;endFill=1;endSize=7;dashed=1;dashPattern=6 4;")


def ports(ex, ey, nx, ny):
    return (f"exitX={ex};exitY={ey};exitDx=0;exitDy=0;"
            f"entryX={nx};entryY={ny};entryDx=0;entryDy=0;")


# ------------------------------------------------------------------ title
text(20, 20, 760, 30, "From 20 examples to a statewide map", size=22, bold=True)
text(20, 50, 760, 20, "Earth Engine does the heavy work. Only results land in your project.",
     size=16, color=MUTED)

TOP, BOTTOM = 90, 440
ROW1, ROW2 = 160, 310          # chip tops
CH_W, CH_H = 150, 100
ROW1_MID, ROW2_MID = ROW1 + CH_H // 2, ROW2 + CH_H // 2   # 210, 360

# ------------------------------------------------------------------ column A: analyst
A_X, A_W = 20, 150
zone(A_X, TOP, A_W, BOTTOM - TOP, "Analyst")
an = icon("analyst", A_X + 50, ROW1_MID - 20, "GIS analyst", "20 examples")
lp = icon("laptop", A_X + 50, ROW2_MID - 20, "Colab or CLI", "Python")

# ------------------------------------------------------------------ column B: Earth Engine
B_X, B_W = 210, 380
ee = zone(B_X, TOP, B_W, BOTTOM - TOP, "Google Earth Engine", "server-side compute",
          fill="#FFFFFF", stroke=BLUE, title_color=BLUE, title_x=B_X + 70)
CUR.append(ee)
vertex(B_X + 20, TOP + 10, 40, 40, "", ICON["geo"][0])
C1, C2 = B_X + 20, B_X + B_W - 20 - CH_W
emb = chip(C1, ROW1, CH_W, CH_H, "AlphaEarth embeddings", "64 bands, 10 m, 2017 to 2024")
ref = chip(C2, ROW1, CH_W, CH_H, REF_TITLE, REF_SUB)
score = chip(C1, ROW2, CH_W, CH_H, "Score every pixel", "linear model on 64 bands")
val = chip(C2, ROW2, CH_W, CH_H, "Check accuracy", "sum area by county")
edge(emb, score, E_PRIMARY + ports(0.5, 1, 0.5, 0))
edge(ref, val, E_PRIMARY + ports(0.5, 1, 0.5, 0))
edge(score, val, E_PRIMARY + ports(1, 0.5, 0, 0.5))
CUR.pop()

# ------------------------------------------------------------------ column C: your project
C_X, C_W = 630, 150
zone(C_X, TOP, C_W, BOTTOM - TOP, "Your project", fill=GREEN_TINT, stroke=HAIR,
     title_color=GREEN)
gcs = icon("gcs", C_X + 50, ROW1_MID - 20, "Map layers", "Cloud Storage")
bq = icon("bq", C_X + 50, ROW2_MID - 20, "County totals", "in BigQuery")

# ------------------------------------------------------------------ cross-column edges
edge(lp, score, E_PRIMARY + ports(1, 0.5, 0, 0.5))
gx = B_X + B_W + 20      # middle of the right gutter
edge(val, gcs, E_PRIMARY + ports(1, round(20 / CH_H, 5), 0, 0.5),
     points=[(gx, ROW2 + 20), (gx, ROW1_MID)])
edge(val, bq, E_OPTIONAL + ports(1, 0.5, 0, 0.5))

# ------------------------------------------------------------------ legend
LG_Y, LG_H = 460, 60
lg = vertex(20, LG_Y, 760, LG_H, "",
            f"rounded=1;arcSize=8;absoluteArcSize=1;html=1;fillColor=#FFFFFF;strokeColor={HAIR};"
            "container=1;collapsible=0;")
CUR.append(lg)
text(40, LG_Y + 10, 720, 40,
     "Solid: data flow. Dashed: optional county roll-up with BigQuery ST_REGIONSTATS. "
     "Earth Engine exports 10 m GeoTIFFs to Cloud Storage. Metrics return as CSV and JSON.",
     size=16, color=MUTED)
CUR.pop()

# Invisible page-corner anchors so the renderer keeps a symmetric 20 px margin.
for ax_, ay_ in ((0, 0), (790, 530)):
    vertex(ax_, ay_, 10, 10, "", "fillColor=none;strokeColor=none;html=1;layoutIgnore=1;")

def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    out = args[0] if args else OUT
    xml = (
        '<mxfile host="drawio" type="device"><diagram id="architecture" name="Architecture">'
        '<mxGraphModel dx="800" dy="540" grid="1" gridSize="10" guides="1" tooltips="1" connect="1" '
        'arrows="1" fold="1" page="1" pageScale="1" pageWidth="800" pageHeight="540" math="0" '
        'shadow="0" background="#FFFFFF">'
        '<root><mxCell id="0"/><mxCell id="1" parent="0"/>' + "".join(cells) +
        "</root></mxGraphModel></diagram></mxfile>")
    with open(out, "w", encoding="utf-8") as f:
        f.write(xml)
    print("wrote", out, len(cells), "cells")


if __name__ == "__main__":
    main()
