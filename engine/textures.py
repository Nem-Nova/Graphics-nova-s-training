"""Area textures (patterned fills) for tactile graphics.

Follows the BANA Guidelines and Standards for Tactile Graphics:
- no more than five area textures in a graphic (three for young children);
- a blank break between a texture and the lines around it, and at least 3 mm of blank space around any
  label inside a textured area;
- area textures are explained first in the key, with a sample 1 inch wide and 1/2 inch high that exactly
  matches the texture on the graphic;
- textures must not overpower outlines, axes or plotted lines (thin texture lines; lower dots on ViewPlus).

The palette is the cross-media set from Prescher, Bornschein and Weber (2017, "Consistency of a Tactile
Pattern Set"): solid, dots, horizontal lines, vertical lines, close diagonal, wide diagonal, grid.
Spacings are multiples of 1.27 mm so they land on a 20 dpi embosser's dot grid as well as swell paper.
"""
from __future__ import annotations
import math
from shapely.geometry import Polygon, LineString, Point, box
from shapely.ops import unary_union

PALETTE = {
    # name: description for the AI / customers
    "solid": "solid raised fill",
    "dots": "dots",
    "horizontal": "horizontal lines",
    "vertical": "vertical lines",
    "diagonal": "close diagonal lines",
    "diagonal_wide": "wide diagonal lines",
    "grid": "grid of crossing lines",
}
LINE_W = 0.6          # texture line width (mm): clearly thinner than outlines (1.0-1.5 mm)
GAP = 1.6             # blank break between a texture and any other line (mm)
LABEL_SPACE = 4.5     # blank space around braille inside a texture (mm; BANA asks at least 3, readers found 3.2 too tight)
MIN_AREA = 161.0      # smallest area worth texturing (mm^2): BANA 3.4.3.1, 1/4 square inch
SWATCH_W, SWATCH_H = 25.4, 12.7   # key sample: 1 inch by 1/2 inch


def _hatch(region, angle_deg, spacing):
    """Parallel lines across region at angle, spacing mm apart; returns list of 2-point segments."""
    minx, miny, maxx, maxy = region.bounds
    cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
    r = math.hypot(maxx - minx, maxy - miny) / 2 + spacing
    a = math.radians(angle_deg)
    d = (math.cos(a), math.sin(a)); n = (-d[1], d[0])
    out = []
    k = -int(r / spacing) - 1
    while k * spacing <= r:
        ox, oy = cx + n[0] * k * spacing, cy + n[1] * k * spacing
        line = LineString([(ox - d[0] * r, oy - d[1] * r), (ox + d[0] * r, oy + d[1] * r)])
        inter = region.intersection(line)
        for g in getattr(inter, "geoms", [inter]):
            if g.geom_type == "LineString" and g.length >= 2.0:
                out.append(list(g.coords))
        k += 1
    return out


def pattern(region, name):
    """Strokes for a texture inside region: list of (pts, width, closed, fill)."""
    if region.is_empty:
        return []
    if name == "solid":
        return [(seg, 1.0, False, False) for seg in _hatch(region, 0, 0.8)]
    if name == "horizontal":
        return [(s, LINE_W, False, False) for s in _hatch(region, 0, 3.81)]
    if name == "vertical":
        return [(s, LINE_W, False, False) for s in _hatch(region, 90, 3.81)]
    if name == "diagonal":
        return [(s, LINE_W, False, False) for s in _hatch(region, 45, 3.81)]
    if name == "diagonal_wide":
        return [(s, LINE_W, False, False) for s in _hatch(region, -45, 7.62)]
    if name == "grid":
        return [(s, 0.5, False, False) for s in _hatch(region, 0, 5.08) + _hatch(region, 90, 5.08)]
    if name == "dots":
        out = []
        minx, miny, maxx, maxy = region.bounds
        step, r = 3.81, 0.65
        row = 0
        y = miny + step / 2
        while y < maxy:
            x = minx + step / 2 + (step / 2 if row % 2 else 0)
            while x < maxx:
                if region.contains(Point(x, y).buffer(r + 0.2)):
                    out.append(([(x + r * math.cos(t), y + r * math.sin(t))
                                 for t in [i * math.pi / 6 for i in range(12)]], 0.3, True, True))
                x += step
            y += step * 0.866
            row += 1
        return out
    return []


def obstacles(page, skip=()):
    """Blank zone texture must stay out of: every line already drawn (plus a break) and every braille run."""
    from engine.tactile import CELL_PITCH, DOT_PITCH
    geoms = []
    for i, (pts, width, closed, fill, dash) in enumerate(page.strokes):
        if i in skip or i in page.texture_idx or width < 0:
            continue
        if len(pts) >= 2:
            ring = list(pts) + ([pts[0]] if closed else [])
            geoms.append(LineString(ring).buffer(width / 2 + GAP))
    for x, y, cells in page.runs:
        if cells:
            geoms.append(box(x - 1, y - 1, x + (len(cells) - 1) * CELL_PITCH + DOT_PITCH + 1,
                             y + 2 * DOT_PITCH + 1).buffer(LABEL_SPACE))
    return unary_union(geoms) if geoms else None


def fill_area(page, outline_pts, name):
    """Texture the inside of a closed outline on page. Returns True if anything was drawn."""
    if name not in PALETTE or len(outline_pts) < 3:
        return False
    poly = Polygon(outline_pts).buffer(0)
    if poly.is_empty:
        return False
    if poly.area < MIN_AREA:
        if name == "solid" and poly.area < MIN_AREA:
            # A small solid shape is a filled dot or marker (a plotted point), not an area texture.
            page.texture_idx.add(len(page.strokes))
            page.add([tuple(c) for c in poly.exterior.coords[:-1]], 1.0, closed=True, fill=True)
            return True
        return False
    region = poly.buffer(-GAP)
    obs = obstacles(page)
    if obs is not None:
        region = region.difference(obs)
    if region.is_empty or region.area < MIN_AREA * 0.6:
        return False
    added = False
    for pts, width, closed, fill in pattern(region, name):
        page.texture_idx.add(len(page.strokes))
        page.add(pts, width, closed=closed, fill=fill)
        added = True
    return added


def swatch(page, x, y, name):
    """Key sample: 1 inch by 1/2 inch box filled with the texture (top-left at x, y)."""
    pts = [(x, y), (x + SWATCH_W, y), (x + SWATCH_W, y + SWATCH_H), (x, y + SWATCH_H)]
    page.add(pts, 1.0, closed=True)
    region = Polygon(pts).buffer(-GAP)
    for p, width, closed, fill in pattern(region, name):
        page.texture_idx.add(len(page.strokes))
        page.add(p, width, closed=closed, fill=fill)
