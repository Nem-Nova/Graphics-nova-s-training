"""Scene (from the AI reading) -> refined geometry -> paginated tactile PDF.

Scene format (coordinates are pixels in the image the AI was shown):
{
  "status": "ok" | "simplified" | "not_workable",  "status_reason": str,
  "title": str, "description": str,
  "items": [
    {"type": "text", "segments": [{"text": ...} | {"mathml": ..., "text": ...}]},
    {"type": "figure", "number": "1)" | null,
     "shapes": [{"kind": "line|polyline|polygon|arrow|ellipse",
                 "points": [[x, y], ...], "center": [x, y], "radius": [rx, ry],
                 "weight": "main|detail", "dashed": bool, "filled": bool}],
     "right_angles": [{"corner": [x, y]}],
     "labels": [{"segments": [...], "anchor": [x, y]}]}
  ]
}
"""
from __future__ import annotations
import copy
import math, re, subprocess, os
import numpy as np, cv2
from reportlab.pdfgen import canvas
from reportlab.lib.units import mm

from engine import textures
from engine.tactile import (wrap_cells, Page, PAGE_W, PAGE_H, MARGIN, LINE_PITCH, CELL_PITCH,
                            ellipse_pts)
from app.braille import rich_cells, translator
from engine.tactile import draw_point, POINT_SIZE, NUM_IND, _key_sort, braille_size, CELL_PITCH, DOT_PITCH, LINE_CELLS

KEY_RESERVE = LINE_PITCH * 3.2
FIG_PAD = 10
# Line strengths, strongest first (BANA 2022 Appendix F; 6.6.4.4, 6.6.4.6): plotted data lines are the strongest,
# then outlines and axes, then details, then grid lines; lead lines are weaker still (engine LEADER_W).
WIDTH = {"bold": 2.1, "main": 1.5, "detail": 1.0, "grid": 0.8}
# Dashes 1/4-3/8 inch with gaps about half as long (BANA 3.4.3.3); dots ~3 mm apart (round caps make dots).
DASH = {"dashed": (7.0, 3.5), "dotted": (0.01, 3.0)}
# Graphs where BANA leaves the numeric indicator off plain numbers (Unit 6 chart; 6.5.1.1, 6.6.2, 6.9.1, 6.10.1).
NO_NUMERIC_INDICATOR = {"number_line", "coordinate_plane", "clock", "ruler", "protractor", "thermometer", "box_plot",
                        "line_plot"}
TN_OPEN, TN_CLOSE = [8, 40, 35], [8, 40, 28]     # UEB transcriber's note indicators
import re as _re
_PURE_NUMBER = _re.compile(r"^\s*[-\u2212+]?\s*\d+([.,]\d+)?\s*°?\s*$")


# Axis values may show every other number when crowded (BANA 6.6.1.3, 6.6.2.3); never bar labels (6.6.1.3).
THIN_AXIS_TYPES = {"coordinate_plane", "line_graph", "scatter_plot", "number_line", "thermometer", "ruler",
                   "box_plot", "line_plot", "histogram"}
_MAP_KEYS = None
CHART_TYPES = {"bar_graph", "histogram", "pictograph", "box_plot", "line_plot"}
SCALE_ROW_TYPES = {"box_plot", "line_plot", "number_line"}   # one long horizontal scale: width matters most


def map_keygen(name, used):
    """BANA Appendix C: standard keys for states, provinces and countries (postal / ISO codes)."""
    global _MAP_KEYS
    if _MAP_KEYS is None:
        import json
        try:
            _MAP_KEYS = json.load(open(os.path.join(os.path.dirname(__file__), "bana_map_keys.json")))
        except OSError:
            _MAP_KEYS = {}
    import unicodedata
    n = unicodedata.normalize("NFKD", (name or "").lower())
    n = " ".join(_re.sub(r"[^a-z ]", " ", "".join(c for c in n if not unicodedata.combining(c))).split())
    code = _MAP_KEYS.get(n)
    if code and code not in used:
        return code
    from engine.tactile import make_key
    return make_key(name, used)


def line_style(sh):
    st = sh.get("style") or ("dashed" if sh.get("dashed") else "solid")
    return st if st in ("solid", "dashed", "dotted") else "solid"


def _answer_choice(fig):
    """Lettered answer choices (A. B. C. D.) may sit side by side to be compared (BANA 5.1.5)."""
    return bool(_re.match(r"^\(?[A-Ha-h][.)]?\)?\s*$", (fig.get("number") or "").strip()))


# ---------------------------------------------------------------- refinement
class Refiner:
    """Snap AI-estimated straight edges onto the real ink in the image."""

    def __init__(self, image_path: str):
        g = cv2.imread(image_path, cv2.IMREAD_GRAYSCALE)
        self.h, self.w = g.shape
        self.ink = cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                         cv2.THRESH_BINARY_INV, 31, 15)
        ys, xs = np.nonzero(self.ink)
        self.P = np.stack([xs, ys], 1).astype(float)
        self.diag = math.hypot(self.w, self.h)

    def fit(self, p, q, band=12, trim=0.18):
        p, q = np.asarray(p, float), np.asarray(q, float)
        d = q - p; L = np.linalg.norm(d)
        if L < 25:
            return None
        u = d / L; n = np.array([-u[1], u[0]])
        R = self.P - p
        t, s = R @ u, R @ n
        pts = self.P[(t > trim*L) & (t < (1-trim)*L) & (np.abs(s) < band)]
        if len(pts) < max(15, 0.25*L*(1-2*trim)):    # not enough ink along it: leave as drawn
            return None
        for b2 in (None, 3.0):
            if b2:
                dist = np.abs((pts - [x0, y0]) @ np.array([-vy, vx]))
                pts = pts[dist < b2]
                if len(pts) < 10:
                    return None
            vx, vy, x0, y0 = cv2.fitLine(pts.astype(np.float32), cv2.DIST_HUBER, 0, .01, .01).ravel()
        dirn = np.array([vx, vy])
        if abs(np.dot(dirn, u)) < math.cos(math.radians(8)):   # fitted something else
            return None
        return np.array([x0, y0]), dirn, pts

    @staticmethod
    def intersect(l1, l2):
        (p1, d1), (p2, d2) = l1, l2
        A = np.array([d1, -d2]).T
        if abs(np.linalg.det(A)) < 0.05:
            return None
        t = np.linalg.solve(A, p2 - p1)
        return p1 + t[0]*d1

    @staticmethod
    def project(p, line):
        p0, d = line
        return p0 + np.dot(np.asarray(p, float) - p0, d) * d

    def refine_shape(self, sh, right_corners):
        pts = [np.asarray(p, float) for p in sh.get("points", [])]
        kind = sh["kind"]
        if kind == "ellipse" or len(pts) < 2:
            return sh, []
        closed = kind == "polygon"
        n = len(pts)
        edges = [(i, (i+1) % n) for i in range(n if closed else n-1)]
        fits = [self.fit(pts[a], pts[b]) for a, b in edges]
        lines = []
        for (a, b), f in zip(edges, fits):
            if not f:
                lines.append(None)
                continue
            d = pts[b] - pts[a]
            ang = math.degrees(math.atan2(d[1], d[0])) % 90
            if min(ang, 90 - ang) < 0.3:
                # The plan drew this edge exactly level or upright: keep it so, and only move it onto the ink.
                # (Fitting its angle let nearby ink - arcs, symbols, text - tip straight lines by a few degrees.)
                axis = np.array([1.0, 0.0]) if abs(d[0]) >= abs(d[1]) else np.array([0.0, 1.0])
                lines.append((f[2].mean(0), axis))
            else:
                lines.append((f[0], f[1]))
        # right-angle marks: square the shorter leg against the longer one
        for c in right_corners:
            if not closed:
                break
            k = int(np.argmin([np.linalg.norm(p - c) for p in pts]))
            if np.linalg.norm(pts[k] - c) > 0.03*self.diag:
                continue
            e_in, e_out = (k-1) % n, k
            if lines[e_in] is None or lines[e_out] is None:
                continue
            length = lambda e: np.linalg.norm(pts[edges[e][1]] - pts[edges[e][0]])
            lo, sh_e = sorted([e_in, e_out], key=length, reverse=True)
            dl = lines[lo][1]
            lines[sh_e] = (fits[sh_e][2].mean(0), np.array([-dl[1], dl[0]]))
        new = [p.copy() for p in pts]
        for i in range(n):
            prev_e = (i-1) % len(edges) if closed else i-1
            next_e = i if (closed or i < n-1) else None
            lp = lines[prev_e] if (prev_e is not None and prev_e >= 0) else None
            ln = lines[next_e] if next_e is not None else None
            cand = None
            if lp is not None and ln is not None:
                cand = self.intersect(lp, ln)
            elif lp is not None:
                cand = self.project(pts[i], lp)
            elif ln is not None:
                cand = self.project(pts[i], ln)
            if cand is not None and np.linalg.norm(cand - pts[i]) < max(6, 0.015*self.diag):
                new[i] = cand
        out = dict(sh); out["points"] = [list(map(float, p)) for p in new]
        dirs = [l[1] for l in lines if l is not None]
        return out, dirs


def rotate_scene(scene, angle_deg, cx, cy):
    a = math.radians(angle_deg); c, s = math.cos(a), math.sin(a)
    rot = lambda p: [cx + (p[0]-cx)*c - (p[1]-cy)*s, cy + (p[0]-cx)*s + (p[1]-cy)*c]
    for it in scene["items"]:
        if it["type"] != "figure":
            continue
        for sh in it["shapes"]:
            if "points" in sh: sh["points"] = [rot(p) for p in sh["points"]]
            if "center" in sh: sh["center"] = rot(sh["center"])
        for r in it.get("right_angles", []): r["corner"] = rot(r["corner"])
        for lb in it.get("labels", []): lb["anchor"] = rot(lb["anchor"])


def refine_scene(scene, image_path):
    """Refine straight edges and straighten page tilt. Returns (scene, report)."""
    R = Refiner(image_path)
    from engine.trace import Tracer
    Tr = Tracer(image_path)
    tilts, moved = [], 0
    traced = {"seed": 0, "outline": 0}
    for it in scene["items"]:
        if it["type"] != "figure":
            continue
        corners = [np.asarray(r["corner"], float) for r in it.get("right_angles", [])]
        # detail a fingertip can't feel at the drawing's final size (about 0.6 mm) is smoothed away
        (mx, my), (Mx, My) = figure_bbox(it)
        smooth = 0.6 * max(Mx - mx, My - my, 1) / 186.0
        frame = ((mx, my), (Mx, My))
        expanded = []
        for sh in it["shapes"]:
            if sh.get("trace") in ("area", "land") and sh.get("seed"):
                if sh["trace"] == "area":
                    poly = Tr.area_from_seed(sh["seed"], smooth, rough=sh.get("points") if len(sh.get("points", [])) > 3 else None)
                    polys = [poly] if poly else None
                else:
                    polys = Tr.land_from_sea(sh["seed"], smooth, frame)
                rough = sh.get("points") or []
                if polys and len(rough) >= 8:
                    # the traced area must agree with where the AI says it is (a failed sea fill turns the whole
                    # map frame into "land")
                    got = np.zeros((R.h, R.w), np.uint8)
                    for poly in polys:
                        cv2.fillPoly(got, [np.round(np.asarray(poly)).astype(np.int32)], 255)
                    if Tr._iou(got > 0, Tr._mask(np.asarray(rough, float)) > 0) < 0.55 or Tr._boxy(
                            Tr._outer(got)) > Tr._boxy(np.asarray(rough, float)) + 0.12:
                        polys = None
                elif polys and sh["trace"] == "land":
                    polys = None                       # nothing to check a whole-map trace against
                if polys:
                    traced["seed"] += 1
                    for k, poly in enumerate(polys):
                        n = {**sh, "points": poly, "_traced": True}
                        if k:                              # one key entry and one label per traced shape
                            n.pop("meaning", None)
                        expanded.append(n)
                    continue
            if sh["kind"] in ("polygon", "polyline") and Tr.freeform(sh.get("points", [])):
                out, how = Tr.trace(sh["points"], sh["kind"] == "polygon", smooth)
                if out:
                    traced["outline"] += 1
                    expanded.append({**sh, "points": out, "_traced": True})
                    continue
            expanded.append(sh)
        it["shapes"] = expanded
        new_shapes = []
        for sh in it["shapes"]:
            if sh.pop("_traced", False):
                new_shapes.append(sh)
                continue
            if sh["kind"] in ("line", "polyline", "polygon", "arrow"):
                ref, dirs = R.refine_shape(sh, corners)
                moved += sum(1 for a, b in zip(ref["points"], sh["points"]) if a != list(map(float, b)))
                P = sh["points"]
                long_edge = max((math.dist(a, b) for a, b in zip(P[:-1], P[1:])), default=0) >= 0.15 * max(R.w, R.h)
                for d in (dirs if long_edge else []):    # only long edges say anything about page tilt
                    ang = math.degrees(math.atan2(d[1], d[0])) % 180
                    for target in (0, 90, 180):
                        if abs(ang - target) < 6:
                            tilts.append(ang - target)
                new_shapes.append(ref)
            else:
                new_shapes.append(sh)
        it["shapes"] = new_shapes
        # move right-angle corners onto the refined vertex
        for r in it.get("right_angles", []):
            verts = [p for sh in new_shapes for p in sh.get("points", [])]
            if verts:
                c = np.asarray(r["corner"], float)
                r["corner"] = min(verts, key=lambda p: np.linalg.norm(np.asarray(p) - c))
    tilt = 0.0
    if len(tilts) >= 3:
        t = np.asarray(tilts)
        med = float(np.median(t))
        # A tilted scan or photo tilts every long edge the same way; a few edges caught on other ink don't agree.
        if np.median(np.abs(t - med)) <= 0.4 and np.mean(np.abs(t - med) <= 0.8) >= 0.7:
            tilt = med
    if abs(tilt) > 0.3:
        rotate_scene(scene, -tilt, R.w/2, R.h/2)
    return scene, {"tilt_corrected_deg": round(-tilt, 2), "vertices_snapped": moved, "edges_measured": len(tilts),
                   "outlines_traced": traced["outline"], "areas_traced": traced["seed"]}


# ---------------------------------------------------------------- layout
def _lab_id(lb):
    """A label's identity within its figure (its spot and words), for placing hard labels first."""
    return (tuple(round(float(v), 1) for v in lb["anchor"]), plain_text(lb["segments"]))


def edge_scale_numbers(fig):
    """Coordinate grids: move the scale numbers from along the axes (inside the grid, where a braille number is
    wider than a grid square and ends up as a letter key on a lead line) to just outside the grid: x values
    under the bottom edge below their grid line, y values left of the left edge beside theirs. Returns True
    when it moved them. The reader is told where they are."""
    if fig.get("graph_type") != "coordinate_plane" or fig.get("_edge_numbers") is not None:
        return bool(fig.get("_edge_numbers"))
    fig["_edge_numbers"] = False
    grid = [sh for sh in fig["shapes"] if sh.get("weight") == "grid" and len(sh.get("points") or []) >= 2]
    if len(grid) < 4:
        return False
    G = np.array([q for sh in grid for q in sh["points"]], float)
    gx0, gy0 = G.min(0); gx1, gy1 = G.max(0)
    W, H = gx1 - gx0, gy1 - gy0
    if W <= 0 or H <= 0:
        return False
    # The axes, found from the numbers themselves: x values share one height, y values share one position across.
    nums = [(lb, lb["anchor"][0], lb["anchor"][1], plain_text(lb["segments"])) for lb in fig.get("labels", [])
            if _PURE_NUMBER.match(plain_text(lb["segments"]))]
    if len(nums) < 4:
        return False
    def group(coord, spread, tol):
        best = []
        for _, x, y, _ in nums:
            v = (y, x)[coord]
            g = [n for n in nums if abs((n[2], n[1])[coord] - v) < tol]
            if len(g) > len(best) and np.ptp([(n[1], n[2])[coord] for n in g]) > spread:
                best = g
        return best
    xs = group(0, 0.3 * W, 0.04 * H)          # same height, spread across: the x axis numbers
    ys = group(1, 0.3 * H, 0.04 * W)          # same position across, spread up and down: the y axis numbers
    hz = float(np.median([n[2] for n in xs])) if len(xs) >= 3 else None
    vt = float(np.median([n[1] for n in ys])) if len(ys) >= 3 else None
    if hz is None and vt is None:
        return False
    # only worth it when that axis runs through the inside of the grid
    if hz is not None and not (gy0 + 0.1 * H < hz < gy1 - 0.1 * H):
        xs = []
    if vt is not None and not (gx0 + 0.1 * W < vt < gx1 - 0.1 * W):
        ys = []
    moved = 0
    xid = {id(n[0]) for n in xs}
    for lb, ax, ay, plain in xs:
        lb["anchor"] = [ax, gy1]; lb["_side"] = 90; moved += 1
    for lb, ax, ay, plain in ys:
        if id(lb) in xid:
            continue                             # the origin's 0 stays with the x numbers
        lb["anchor"] = [gx0, ay]; lb["_side"] = 180; moved += 1
    fig["_edge_numbers"] = moved >= 3
    return fig["_edge_numbers"]


def figure_bbox(fig):
    pts = []
    for sh in fig["shapes"]:
        pts += sh.get("points", [])
        if sh["kind"] == "point" and sh.get("center"):
            pts.append(sh["center"])
        if sh["kind"] == "ellipse":
            (cx, cy), (rx, ry) = sh["center"], sh["radius"]
            pts += [[cx-rx, cy-ry], [cx+rx, cy+ry]]
    pts += [lb["anchor"] for lb in fig.get("labels", [])]
    a = np.array(pts, float)
    return a.min(0), a.max(0)


MIN_SEGMENT = {"chemistry": 14.0, "circuit": 16.0}   # mm: typical bond / wire length at least this
MIN_DETAIL_GAP = 4.0     # mm between separate lines, so they read as separate (BANA 2.11: at least 1/8 inch)


def _detail_gap(fig):
    """Smallest typical gap (image px) between two separate shapes that don't touch: the 10th percentile of
    the closest distance between each pair, ignoring pairs that touch or cross."""
    if "_gap" in fig:
        return fig["_gap"]
    samples = []
    (mx, my), (Mx, My) = figure_bbox(fig)
    step = max(Mx - mx, My - my, 1) / 60
    for sh in fig["shapes"][:80]:
        if sh["kind"] == "ellipse":
            (cx, cy), (rx, ry) = sh["center"], sh["radius"]
            pts = np.array(ellipse_pts(cx, cy, rx, ry, 40))
        elif sh["kind"] == "point":
            pts = np.array([sh["center"]], float)
        else:
            P = np.array(sh.get("points") or [], float)
            if len(P) < 2:
                continue
            seq = list(P) + ([P[0]] if sh["kind"] == "polygon" else [])
            pts = []
            for a, b in zip(seq[:-1], seq[1:]):
                n = max(1, int(np.linalg.norm(b - a) / step))
                pts += [a + (b - a) * t for t in np.linspace(0, 1, n + 1)]
            pts = np.array(pts)
        samples.append(pts[:200])
    near = []
    # Lines within a few pixels of each other are the same printed line drawn twice (a shaded square's edge on
    # a grid line, after snapping both to the ink), not two lines that must be told apart.
    touch = max(0.004 * max(Mx - mx, My - my, 1), 3.5)
    for i in range(len(samples)):
        for j in range(i):
            d = np.sqrt(((samples[i][:, None, :] - samples[j][None, :, :]) ** 2).sum(-1)).min()
            if d > touch:
                near.append(d)
    fig["_gap"] = float(np.percentile(near, 10)) if len(near) >= 3 else None
    return fig["_gap"]


# the longest a figure may be: the width between the margins less a little (186 mm on letter paper)
FULL = PAGE_W - 2 * MARGIN - 4.5


def target_long_side(fig):
    """Long side (mm). A page's only figure, or a drawing, fills the page; others get room for their labels,
    and any figure grows until its close-together lines sit at least MIN_DETAIL_GAP apart."""
    if fig.get("_same_size"):
        return fig["_same_size"]
    if fig.get("_detail_view"):
        return 160.0                     # a close-up of a busy spot, large but with room for its caption and key
    if fig.get("_solo") or fig.get("kind") == "artwork" or fig.get("graph_type") == "map":
        return FULL                      # maps fill the page: outlines and borders need the size
    labels = len(fig.get("labels", []))
    # grid lines and tick marks say little about how big a figure must be; outlines and parts do
    shapes = sum(0.25 if sh.get("weight") in ("grid", "detail") else 1 for sh in fig["shapes"])
    if labels <= 4 and shapes <= 10:
        base = float(np.clip(45 + 6*labels + 2*shapes, 65, 90))   # simple figure: clock, fraction circle, grid
    else:
        base = float(np.clip(60 + 8*labels + 3*shapes, 90, FULL))
    if fig.get("graph_type") in MIN_SEGMENT:
        # Chemistry bonds and circuit wires must be long enough to fit a braille symbol or label beside each
        # end (element symbols at atoms, component names along wires).
        segs = [np.linalg.norm(np.subtract(b, a)) for sh in fig["shapes"] if sh["kind"] in ("line", "polyline", "arrow")
                for a, b in zip(sh.get("points", [])[:-1], sh.get("points", [])[1:])]
        segs = [x for x in segs if x > 0]
        if segs:
            (mx, my), (Mx, My) = figure_bbox(fig)
            med = float(np.median(segs))
            base = max(base, min(MIN_SEGMENT[fig["graph_type"]] / med * max(Mx - mx, My - my, 1), FULL))
    gap = _detail_gap(fig)
    if gap:
        (mx, my), (Mx, My) = figure_bbox(fig)
        need = MIN_DETAIL_GAP / gap * max(Mx - mx, My - my, 1)
        base = max(base, min(need, FULL))
    return base


def plain_text(segments):
    """A label's words, taking math segments as their plain characters (most axis numbers come as MathML)."""
    out = []
    for sg in segments:
        t = (sg.get("text") or "").strip()
        if not t and sg.get("mathml"):
            t = _re.sub(r"<[^>]+>", "", sg["mathml"]).strip()
        out.append(t)
    return " ".join(x for x in out if x).strip()


def key_reserve(fig):
    """Height (mm) to keep for the figure's key, so key and graphic share a page (BANA 5.8.3): textures
    take two lines each, line styles and point symbols one, plus "Key:" and its closing note."""
    tex = {sh.get("texture") for sh in fig["shapes"] if sh.get("texture") not in (None, "", "none")
           and (sh.get("texture_meaning") or "").strip()}
    lines = {(sh.get("weight"), sh.get("style")) for sh in fig["shapes"] if (sh.get("meaning") or "").strip()
             and sh["kind"] != "point"}
    pts = {sh.get("symbol") for sh in fig["shapes"] if sh["kind"] == "point" and (sh.get("meaning") or "").strip()}
    n = 2 * len(tex) + len(lines) + len(pts)
    need = LINE_PITCH * (n + 2.5)
    # A long key goes on its own page before the graphic (BANA 5.8.3.2, a facing page) rather than shrink it.
    return max(KEY_RESERVE, need) if n and need <= 0.22 * PAGE_H else KEY_RESERVE


def _script(ch):
    """Writing system of a letter: None for Latin/Greek (which UEB covers) and anything not a letter."""
    import unicodedata
    if not unicodedata.category(ch).startswith("L"):
        return None
    name = unicodedata.name(ch, "")
    if name.startswith(("LATIN", "GREEK")) or not name:
        return None
    first = name.split()[0]
    if ch in "\u067e\u0686\u0698\u06af\u06cc\u06a9":
        return "Persian"                  # letters Persian (Farsi) adds to the Arabic script
    return {"CJK": "Chinese characters", "HIRAGANA": "Japanese", "KATAKANA": "Japanese",
            "HANGUL": "Korean"}.get(first, first.title())


def unsupported_names(text, code="ueb2"):
    """What the chosen braille code can't write in text: writing systems by name, or 'some symbols'."""
    from app.braille import unsupported_chars
    names = {(_script(ch) or "some symbols") for ch in unsupported_chars(text, code)}
    return names - {"Arabic"} if "Persian" in names else names


def foreign_text_share(scene, code="ueb2"):
    """(share of the page's letters the chosen braille code can't write, names of those writing systems)."""
    from app.braille import char_ok
    texts = [sg.get("text") or "" for it in scene.get("items", []) for sg in it.get("segments") or []]
    texts += [sg.get("text") or "" for it in scene.get("items", []) for lb in it.get("labels") or []
              for sg in lb.get("segments") or []]
    letters = [ch for t in texts for ch in t if ch.isalpha()]
    bad = [ch for ch in letters if not char_ok(ch, code)]
    names = {_script(ch) or "other letters" for ch in bad}
    if "Persian" in names:
        names.discard("Arabic")           # Persian text is written in Arabic letters plus four of its own
    return (len(bad) / len(letters) if letters else 0.0), sorted(names)


class Layout:
    def __init__(self, title, code, math_code):
        self.code, self.math = code, math_code
        self.tr = translator(code, math_code)
        self.title = title
        self.pages: list[Page] = []
        self.notes: list[str] = []
        self.new_page()

    def cells(self, segments):
        from app.braille import TEXT_NAMES
        for sg in segments:
            for name in sorted(unsupported_names(sg.get("text") or "", self.code)):
                what = "some symbols" if name == "some symbols" else f"some text in {name}"
                msg = (f"The braille code chosen ({TEXT_NAMES.get(self.code, self.code)}) can't write {what}, so it "
                       "was left out. Choose that language's braille code when ordering, or email "
                       "info@novastraining.com.")
                if msg not in self.notes:
                    self.notes.append(msg)
        return rich_cells(segments, self.code, self.math)   # text_cells leaves those characters out

    @property
    def english(self):
        from app.braille import ENGLISH_CODES
        return self.code in ENGLISH_CODES

    def _setup_page(self, p):
        if self.english:      # BANA 5.8.4.1: the key starts with "Key:" inside transcriber's note indicators
            p.key_title = TN_OPEN + self.cells([{"text": "Key:"}])
            p.key_close = TN_CLOSE
        return p

    def new_page(self):
        p = self._setup_page(Page(None, tr=self.tr))
        y = MARGIN
        if self.title:        # BANA 5.3.1: the title is a centred heading
            tcells = self.cells([{"text": self.title}])
            if len(tcells) <= LINE_CELLS:         # a centred title must fit between the margins
                p.place_cells(tcells, (PAGE_W - braille_size(tcells)[0]) / 2, MARGIN)
                y = MARGIN + LINE_PITCH
            else:
                y = p.place_lines(tcells, MARGIN, MARGIN)
        p.top = y + LINE_PITCH * 0.4
        self.y = p.top
        self.pages.append(p)
        self.page = p
        self._row = None

    def room(self):
        """Height left on this page above the space kept for its key: the usual reserve, or the key's real
        height once a figure on the page has one (texture, line and symbol keys included)."""
        p = self.page
        need = max(KEY_RESERVE, p.key_height() + LINE_PITCH * 0.5 + 3) if self._has_key(p) else KEY_RESERVE
        return PAGE_H - MARGIN - need - self.y

    def keep_with_figure(self, segments, fig):
        """A short heading right before a figure starts a new page with it, rather than being left
        alone at the bottom of a page while its figure goes to the next one."""
        lines = math.ceil(len(self.cells(segments)) / LINE_CELLS)
        if 0 < lines <= 3:
            fig["_after_heading"] = True
        if lines == 0 or lines > 3 or getattr(self.page, "closed", False) or self.y <= self.page.top + 1:
            return
        s_full, bh = self._scale(fig, MARGIN + self._num_w(fig), PAGE_W - MARGIN)
        fig_h = bh * s_full * (0.7 if len(fig.get("labels", [])) <= 12 else 1) + self._pad2(fig)
        text_h = lines * LINE_PITCH
        full = PAGE_H - MARGIN - KEY_RESERVE - self.page.top
        if text_h + fig_h > self.room() + (0 if self._has_key(self.page) else KEY_RESERVE) and text_h + fig_h <= full:
            self.new_page()

    def add_text(self, segments):
        cells = self.cells(segments)
        if not cells:
            return
        lines = wrap_cells(cells, LINE_CELLS)
        if getattr(self.page, "closed", False):
            self.new_page()
        self._row = None
        i = 0
        while i < len(lines):
            rest = len(lines) - i
            fit = int((self.room() + 0.01) // LINE_PITCH)
            if rest > fit and not self._has_key(self.page) and rest * LINE_PITCH <= self.room() + KEY_RESERVE:
                self.page.closed = True    # uses the key space, so nothing else goes on this page
                fit = rest
            if rest > fit:
                # Doesn't fit: fill this page (never leaving a single line alone at either end) and carry on.
                take = fit - 1 if rest - fit == 1 else fit
                if take < 2 and self.y > self.page.top + 1:
                    self.new_page()                    # too little room here: start the text on a fresh page
                    continue
                take = max(1, take)
                for line in lines[i:i + take]:
                    self.page.place_cells(line, MARGIN, self.y); self.y += LINE_PITCH
                i += take
                self.new_page()
                continue
            for line in lines[i:]:
                self.page.place_cells(line, MARGIN, self.y); self.y += LINE_PITCH
            i = len(lines)
        self.y += LINE_PITCH * 0.3

    def _tn_cells(self, fig):
        t = fig.get("_tn")
        return (TN_OPEN + self.cells([{"text": t}]) + TN_CLOSE) if t else []

    def _pad2(self, fig):
        """Space a figure needs above and below its drawing: padding, plus its own note's lines when it has one
        (a note that belongs to the figure is drawn with it, so it can't be left behind on another page)."""
        n = len(wrap_cells(self._tn_cells(fig), LINE_CELLS))
        below = LINE_PITCH if fig.get("_edge_numbers") else 0.0       # the grid's x numbers under its bottom edge
        return 2*FIG_PAD + below + (n * LINE_PITCH + LINE_PITCH * 0.3 if n else 0.0)

    def add_tn(self, text):
        """A short transcriber's note line (UEB indicators) before a graphic (BANA 5.6.4, 3.5.2)."""
        cells = TN_OPEN + self.cells([{"text": text}]) + TN_CLOSE
        if getattr(self.page, "closed", False) or LINE_PITCH * 2 > self.room():
            self.new_page()
        self._row = None
        self.y = self.page.place_lines(cells, MARGIN, self.y) + LINE_PITCH * 0.3

    def _scale(self, fig, x_left, x_right):
        """Scale for a figure drawn between x_left and x_right. Size targets never depend on the column."""
        (mx, my), (Mx, My) = figure_bbox(fig)
        bw, bh = max(Mx - mx, 1), max(My - my, 1)
        avail_w = x_right - 6 - x_left - sum(self._edge_rooms(fig))
        s = min(avail_w / bw, target_long_side(fig) / max(bw, bh))
        full_h = PAGE_H - MARGIN - key_reserve(fig) - self.pages[-1].top - self._pad2(fig)
        return min(s, full_h / bh), bh

    def _num_w(self, fig):
        """Width kept left of a figure for its problem number: just the number's braille plus a gap."""
        if not fig.get("number") or self._long_num(fig):
            return 6                     # a long caption goes on its own line above the figure
        return len(self.cells([{"text": fig["number"]}])) * CELL_PITCH + 6

    def _long_num(self, fig):
        return bool(fig.get("number")) and len(self.cells([{"text": fig["number"]}])) > 6

    def _edge_rooms(self, fig):
        """Width kept left and right of a figure for labels that sit on that edge (axis numbers, names beside a
        map), so they can go next to their spot instead of into the key. Each side gets only what its own
        labels need: a grid's numbers on the left don't take width from the right as well."""
        (mx, _), (Mx, _) = figure_bbox(fig)
        bw = max(Mx - mx, 1)
        left = right = 0.0
        for lb in fig.get("labels", []):
            x = lb["anchor"][0]
            # the label, its 3 mm gap and the point or line end it labels (measured: +3 left "24" beside a
            # number line's end dot no room and sent it to the key)
            w = len(self.cells(lb["segments"])) * CELL_PITCH + 8
            if lb.get("_side") == 180 or (lb.get("_side") is None and x - mx < 0.04 * bw):
                left = max(left, w)
            elif lb.get("_side") is None and Mx - x < 0.04 * bw:
                right = max(right, w)
        return min(left, 24.0), min(right, 24.0)   # measured: larger caps push more labels into keys

    @staticmethod
    def _key_count(p):
        return len(p.key) + len(p.tkey) + len(p.lkey) + len(p.pkey)

    def _edge_room(self, fig):
        return max(self._edge_rooms(fig))

    def _label_room(self, fig):
        w = 0.0
        for lb in fig.get("labels", []):
            w = max(w, len(self.cells(lb["segments"])) * CELL_PITCH)
        return w

    def add_figure(self, fig):
        """Place a figure full width, or beside the previous figure when it fits there at the
        same size it would have full width (figures are never shrunk to share a row)."""
        num_w = self._num_w(fig)
        s_full, bh = self._scale(fig, MARGIN + num_w, PAGE_W - MARGIN)
        if target_long_side(fig) >= 150 and self.y > self.page.top + 1 and not getattr(self.page, "closed", False):
            # A big drawing (a map, a body, a large diagram) squeezed under text: start it on a fresh page when
            # that makes it at least a third bigger; the text stays before it.
            (mx, my), (Mx, My) = figure_bbox(fig)
            bw = max(Mx - mx, 1)
            fresh_h = PAGE_H - MARGIN - key_reserve(fig) - (MARGIN + LINE_PITCH * 1.6) - self._pad2(fig)
            s_fresh = min((PAGE_W - MARGIN - 6 - MARGIN - num_w - sum(self._edge_rooms(fig))) / bw,
                          target_long_side(fig) / max(bw, bh), fresh_h / bh)
            if s_fresh > 1.33 * s_full:
                self.new_page()
                s_full, bh = self._scale(fig, MARGIN + num_w, PAGE_W - MARGIN)
        if ((fig.get("_solo") or fig.get("_after_heading"))
                and len(fig.get("labels", [])) <= 12                # crowded figures keep their room
                and not getattr(self.page, "closed", False) and self.y > self.page.top + 1):
            # A page's only figure may shrink a little (never below 70%) to sit under its instructions
            # instead of leaving them alone on a page.
            room = self.room() - self._pad2(fig)
            if bh * s_full > room and room >= 0.7 * bh * s_full:
                s_full = room / bh
        prev = getattr(self, "_row", None)
        if prev and prev["page"] is self.page and self._side_ok(fig):
            col_l = PAGE_W / 2 + 2
            (mx, _), (Mx, _) = figure_bbox(fig)
            fits_w = ((Mx - mx) * s_full + 6 + 6 <= PAGE_W - MARGIN - col_l   # number goes above
                      and not self._long_num(fig))
            fits_h = bh * s_full + self._pad2(fig) + LINE_PITCH <= PAGE_H - MARGIN - KEY_RESERVE - prev["top"]
            if fits_w and fits_h:
                trial = copy.deepcopy(self.page)
                n_notes = len(self.notes)
                h = self._draw(trial, fig, col_l, PAGE_W - MARGIN, prev["top"], s_full, num_above=True)
                if h is not None and len(self.notes) == n_notes and self._clear(trial):
                    self.pages[-1] = self.page = trial
                    self.y = max(self.y, prev["top"] + h)
                    self._row = None
                    return
                del self.notes[n_notes:]
        fig_h = bh * s_full
        if getattr(self.page, "closed", False):
            self.new_page()
        elif fig_h + self._pad2(fig) > self.room():
            # Try the space kept for a key: fine if this figure needs no key and the page checks clean.
            if self.y > self.page.top + 1 and fig_h + self._pad2(fig) <= self.room() + KEY_RESERVE:
                trial = copy.deepcopy(self.page)
                n_notes = len(self.notes)
                h = self._draw(trial, fig, MARGIN, PAGE_W - MARGIN, self.y, s_full)
                if not self._has_key(trial) and len(self.notes) == n_notes and self._clear(trial):
                    trial.closed = True
                    self.pages[-1] = self.page = trial
                    self.y += h
                    self._row = None
                    return
                del self.notes[n_notes:]
            if self.y > self.page.top + 1 or self._has_key(self.page):
                self.new_page()
        top = self.y
        # Draw in the left half when narrow enough, so the next figure can sit beside it.
        (mx, _), (Mx, _) = figure_bbox(fig)
        half_r = PAGE_W / 2 - 2
        narrow = ((Mx - mx) * s_full + 6 + 6 <= half_r - MARGIN               # number goes above
                  and not self._long_num(fig) and self._side_ok(fig))
        if narrow and bh * s_full + self._pad2(fig) + LINE_PITCH <= self.room() + (0 if self.page.key else 0):
            trial = copy.deepcopy(self.page)
            n_notes = len(self.notes)
            nk = self._key_count(self.page)
            h = self._draw(trial, fig, MARGIN, half_r, top, s_full, num_above=True)
            # a half-width column only when every label fits beside its spot: squeezing a figure into half
            # the page to leave room for another is not worth a label sent to the key
            if h is not None and len(self.notes) == n_notes and self._clear(trial) and self._key_count(trial) == nk:
                self.pages[-1] = self.page = trial
                self.y = top + h
                self._row = {"page": self.page, "top": top}
                return
            del self.notes[n_notes:]
        before = copy.deepcopy(self.page) if top > self.page.top + 1 else None
        n_notes = len(self.notes)
        s_best = self._best_scale(fig, top, s_full)
        self.y = top + self._draw(self.page, fig, MARGIN, PAGE_W - MARGIN, top, s_best)
        self._row = None
        if before is not None and self._key_off_page(self.page):
            # The text above leaves no room for this figure's key, which would go on a page of its own, away
            # from the drawing. Start the figure on a fresh page instead, if the key then fits with it.
            kept = (self.page, self.y, list(self.notes))
            self.pages[-1] = self.page = before
            del self.notes[n_notes:]
            self.new_page()
            top = self.y
            s_new = self._best_scale(fig, top, self._scale(fig, MARGIN + num_w, PAGE_W - MARGIN)[0])
            self.y = top + self._draw(self.page, fig, MARGIN, PAGE_W - MARGIN, top, s_new)
            if self._key_off_page(self.page):
                self.pages.pop()                        # no better: put it back as it was
                self.pages[-1], self.y, self.notes[:] = kept[0], kept[1], kept[2]
                self.page = kept[0]
            self._row = None

    def _best_scale(self, fig, top, s_default):
        """Try the figure at a few sizes, up to the full page width, and keep the one that writes the most
        labels out in full (fewest 2-letter keys), then the larger one (BANA 2.17, 5.10.2: words before keys;
        a bigger drawing reads better). The default leaves room at both sides for edge labels, which often
        isn't needed and costs a quarter of the page width."""
        (mx, my), (Mx, My) = figure_bbox(fig)
        bw, bh = max(Mx - mx, 1), max(My - my, 1)
        x_left = MARGIN + self._num_w(fig)
        room_h = PAGE_H - MARGIN - key_reserve(fig) - top - self._pad2(fig)
        s_wide = min((PAGE_W - MARGIN - 6 - x_left) / bw, target_long_side(fig) / max(bw, bh), room_h / bh)
        if fig.get("_same_size") and fig["_same_size"] < 150:
            return s_default                 # figures compared side by side keep one size
        # Also try the drawing taller, into the space kept for a key: kept only if no key turns out to be needed
        # (the trial's cost counts a key pushed off the page).
        room_t = PAGE_H - MARGIN - top - self._pad2(fig)
        s_tall = min((PAGE_W - MARGIN - 6 - x_left - sum(self._edge_rooms(fig))) / bw,
                     target_long_side(fig) / max(bw, bh), room_t / bh)
        cands = {(round(c, 5), 0.0) for c in (s_default, s_wide, (s_default + s_wide) / 2, s_tall)}
        left = [lb for lb in fig.get("labels", []) if abs(lb["anchor"][0] - mx) < 0.06 * bw]
        if fig.get("graph_type") in SCALE_ROW_TYPES:
            left = []          # plot names go above their plot, so the scale keeps the whole width
        if left:
            # Names at the left edge (bar names, row names) need room beside the drawing: keep a column for
            # the longest one, so they can be written in full instead of keyed (BANA Example 6-12).
            need = min(max(len(self.cells(lb["segments"])) for lb in left) * CELL_PITCH + 5, 0.55 * (PAGE_W - 2*MARGIN))
            s_l = min((PAGE_W - MARGIN - 6 - x_left - need) / bw, s_wide)
            cands |= {(round(s_l, 5), need), (round(s_default * 0.8, 5), 0.0)}
            if fig.get("graph_type") in CHART_TYPES:
                # A chart may be narrowed without shrinking its height, so each row keeps a full braille line
                # beside it and the names still fit at the left (BANA bar graphs: one bar per braille line).
                s_v = min(room_h / bh, FULL / bh, max(s_default, s_wide))
                xr = (PAGE_W - MARGIN - 6 - x_left - need) / (bw * s_v)
                if 0.35 <= xr < 1:
                    cands.add((round(s_v, 5), need, round(xr, 4)))
        min_s = 90.0 / max(bw, bh)                       # never below 9 cm on the long side
        cands = [cd + (1.0,) if len(cd) == 2 else cd for cd in cands]
        cands = sorted(((c, r, xr) for c, r, xr in cands if c > 0 and c >= min(min_s * (0.6 if r else 1.0), s_default)
                        and bh * c + self._pad2(fig) <= self.room() + KEY_RESERVE + 0.5), reverse=True)
        fig.pop("_left_room", None); fig.pop("_xr", None)
        if not cands:
            return s_default
        best = None
        c_max = max(c for c, _, _ in cands)
        for c, r, xr in cands:
            fig["_left_room"], fig["_xr"] = r, xr
            first = set()
            for attempt in range(3):
                # Labels are placed one by one, so an early label can take the only spot a later one had.
                # Try again with the labels that ended up keyed placed first, and keep the better result.
                fig["_lab_first"] = first
                cost = self._trial_cost(fig, top, c)
                if cost is None:
                    break
                # Bigger reads better, and graders mark small drawings down: a smaller size must earn its place
                # (a third smaller costs about one extra key).
                cost += 3.0 * (1 - c / c_max)
                if best is None or cost < best[0]:
                    best = (cost, c, r, xr, set(first))
                keyed = set(fig.get("_lab_keyed") or ())
                if not keyed or keyed <= first:
                    break
                first = first | keyed
        if not best:
            fig.pop("_left_room", None); fig.pop("_xr", None); fig.pop("_lab_first", None)
            return s_default
        fig["_left_room"], fig["_xr"], fig["_lab_first"] = best[2], best[3], best[4]
        return best[1]

    def _trial_cost(self, fig, top, c):
        """How bad the figure comes out at scale c, drawn on a copy of the page; None if it can't be drawn.
        Each letter key, each lead line forced across the drawing and a key pushed off the drawing's page
        count against it (the faults blind graders marked down most)."""
        trial = copy.deepcopy(self.page)
        n_notes, n_key, n_lead = len(self.notes), len(trial.key), len(trial.leaders)
        n_cross = getattr(trial, "crossed", 0)
        try:
            self._draw(trial, fig, MARGIN, PAGE_W - MARGIN, top, c)
        except Exception:
            del self.notes[n_notes:]
            return None
        bad = [n for n in self.notes[n_notes:] if "could not" in n or "on top of lines" in n]
        cost = (len(trial.key) - n_key) + 3 * len(bad) + 2 * getattr(trial, "over_lines", 0)
        cost += 0.25 * (len(trial.leaders) - n_lead)       # a label on its spot beats one on a lead line
        cost += 1.0 * (getattr(trial, "crossed", 0) - n_cross)
        cost += 0 if self._clear(trial) else 3
        if self._has_key(trial) and self._content_bottom(trial) + 3 + trial.key_height() + LINE_PITCH * 0.5 > PAGE_H - MARGIN:
            cost += 4                                       # its key would have to go on a page of its own
        del self.notes[n_notes:]
        return cost

    @staticmethod
    def _clear(page):
        try:
            q = page.qa()
        except Exception:
            return False
        c = q["min_clearance_mm"]
        return q["dots_within_margins"] and (c is None or c >= 3.0)

    def _draw(self, p, fig, x0, x1, top, s, num_above=False):
        """Draw fig on p from top; returns the height used, including any label that sits low."""
        n_dots = len(p.dots)
        h = self._draw_inner(p, fig, x0, x1, top, s, num_above)
        low = max((y for _, y in p.dots[n_dots:]), default=top)
        return max(h, low - top + 4)

    def _draw_inner(self, p, fig, x0, x1, top, s, num_above=False):
        (mx, my), (Mx, My) = figure_bbox(fig)
        bw, bh = max(Mx - mx, 1), max(My - my, 1)
        has_num = bool(fig.get("number"))
        pad = FIG_PAD
        num_above = num_above or self._long_num(fig)
        x_left = x0 + (6 if num_above else self._num_w(fig))
        avail_w = x1 - 6 - x_left
        fig_h = bh * s
        tn = self._tn_cells(fig)
        tn_h = 0.0
        if tn:
            new_top = p.place_lines(tn, x0, top, max_cells=min(LINE_CELLS, int((x1 - x0) // CELL_PITCH))) + LINE_PITCH * 0.3
            tn_h, top = new_top - top, new_top
        if has_num:
            p.place_text(self.cells([{"text": fig["number"]}]), x0, top)
        if num_above and has_num:
            top += LINE_PITCH                    # number on its own line, figure below it
            fig_h += LINE_PITCH
        # BANA 2.7: at the left margin, not centred (a little room is kept for labels on the left edge)
        sx = s * (fig.get("_xr") or 1.0)          # charts may be narrowed without changing their height
        slack = max(avail_w - bw*sx, 0.0)
        # the left edge room was taken out of the width the figure was sized to, so it is always there to use
        ox = x_left + max(min(slack / 2, 18.0), fig.get("_left_room") or 0.0,
                          min(self._edge_rooms(fig)[0], max(slack, x1 - x_left - bw*sx - 6)))
        oy = top + pad
        T = lambda pt: (ox + (pt[0]-mx)*sx, oy + (pt[1]-my)*s)
        textured = []          # (outline in mm, texture, meaning): filled after labels are placed
        points = []            # point symbols: drawn after lines so their blank space can cut them
        kinds = {sh.get("symbol") or "filled_circle" for sh in fig["shapes"] if sh["kind"] == "point"}
        psize = POINT_SIZE["large"] if len(kinds) > 1 else 4.5
        for sh in fig["shapes"]:
            w = WIDTH.get(sh.get("weight", "main"), 1.5)
            st = line_style(sh)
            if st == "dotted":
                w = max(w, 1.3)                  # dots need body to rise on swell paper
            dash = DASH.get(st)
            tex = sh.get("texture") if sh.get("texture") in textures.PALETTE else None
            meaning = (sh.get("meaning") or "").strip()
            if sh["kind"] == "point":
                c = sh.get("center") or (sh.get("points") or [None])[0]
                if c:
                    points.append((T(c), sh.get("symbol") or "filled_circle", meaning))
                continue
            if sh["kind"] == "ellipse":
                (cx, cy) = T(sh["center"]); rx, ry = sh["radius"][0]*sx, sh["radius"][1]*s
                fill = sh.get("filled", False) and math.pi*rx*ry < 150 and not tex
                outline = ellipse_pts(cx, cy, rx, ry)
                p.add(outline, w, closed=True, fill=fill, dash=dash)
                if tex:
                    textured.append((outline, tex, sh.get("texture_meaning", "")))
                self._line_key(p, w, dash, meaning)
                continue
            pts = [T(q) for q in sh["points"]]
            if len(pts) < 2:
                continue
            closed = sh["kind"] == "polygon"
            fill = False
            if tex == "solid" and closed and fig.get("graph_type") in ("bar_graph", "histogram"):
                # a solid bar is simply filled edge to edge, whatever its size (a texture inset from the
                # outline breaks a thin bar into dashes)
                fill, tex = True, None
            if sh.get("filled") and closed and not tex:
                area = abs(cv2.contourArea(np.array(pts, np.float32)))
                fill = area < 150
            heads = []
            if sh["kind"] == "arrow":
                ends = sh.get("arrow_ends") or "end"
                open_head = sh.get("arrowhead") == "open"
                heads.append((pts[-1], pts[-2]))
                if ends == "both":
                    heads.append((pts[0], pts[1]))
                if open_head:                    # BANA 3.4.3.7: shaft stops 1/8 inch short of an open head
                    pts = list(pts)
                    pts[-1] = _toward(pts[-1], pts[-2], 3.0)
                    if ends == "both":
                        pts[0] = _toward(pts[0], pts[1], 3.0)
            p.add(pts, w, closed=closed, fill=fill, dash=dash)
            if tex and closed:
                textured.append((pts, tex, sh.get("texture_meaning", "")))
            for tip, prev in heads:
                arrowhead(p, tip, prev, w, sh.get("arrowhead") == "open")
            self._line_key(p, w, dash, meaning)
        for r in fig.get("right_angles", []):
            c = np.array(T(r["corner"]))
            legs = []
            for sh in fig["shapes"]:
                P = [np.array(T(q)) for q in sh.get("points", [])]
                for i, q in enumerate(P):
                    if np.linalg.norm(q - c) < 1.0:
                        nb = [P[(i-1) % len(P)], P[(i+1) % len(P)]] if sh["kind"] == "polygon" else \
                             [P[j] for j in (i-1, i+1) if 0 <= j < len(P)]
                        legs += [(b - c) / max(np.linalg.norm(b - c), 1e-6) for b in nb]
            if len(legs) >= 2:
                a, b = legs[0]*5, legs[1]*5
                p.add([tuple(c+a), tuple(c+a+b), tuple(c+b)], 1.0)
        if points:
            # Blank space all round each point, unless points are clustered (scatter plots, BANA 6.6.5.7)
            xy = np.array([q for q, _, _ in points])
            gaps = [np.linalg.norm(xy[i] - xy[j]) for i in range(len(xy)) for j in range(i)]
            if gaps and min(gaps) < psize + 1.5:
                # Points packed close (a dot in each shaded square, stacked line-plot dots): shrink them so
                # each stays a separate bump, never below 3 mm.
                psize = max(3.0, min(psize, min(gaps) - 1.5))
            halo = not gaps or min(gaps) >= psize + 6
            if halo:
                for (cx, cy), _, _ in points:
                    p.add(ellipse_pts(cx, cy, psize/2 + 3, psize/2 + 3, 32), -1.0, closed=True, fill=True)
            for (cx, cy), sym, meaning in points:
                draw_point(p, cx, cy, sym, psize, halo=False)
                if meaning:
                    entry = (sym, psize, self.cells([{"text": meaning}]))
                    if entry not in p.pkey:
                        p.pkey.append(entry)
        extra = 16.0 if fig.get("graph_type") in ("number_line", "box_plot", "line_plot") else 0.0   # numbers below
        if fig.get("_edge_numbers"):
            extra = max(extra, LINE_PITCH + 2.0)                       # a grid's x numbers under its bottom edge
        # Labels may use the band kept for a key at the page foot: the size search counts a key pushed off the page.
        p.bounds = (x0, top, x1, min(top + fig_h + 2*pad + extra, PAGE_H - MARGIN))
        no_num = fig.get("graph_type") in NO_NUMERIC_INDICATOR
        p.keygen = map_keygen if fig.get("graph_type") == "map" else None
        gt = fig.get("graph_type")
        ticks = []                     # short upright lines in mm: (x, top, bottom)
        for sh in fig["shapes"]:
            P = sh.get("points") or []
            if sh["kind"] == "line" and len(P) == 2:
                (x1, y1), (x2, y2) = T(P[0]), T(P[1])
                if abs(x1 - x2) < 1.0 and abs(y1 - y2) < 20:
                    ticks.append(((x1 + x2) / 2, min(y1, y2), max(y1, y2)))
        p.cross_ok = gt in ("biology", "map", "physics", "other", "none", None) or fig.get("kind") == "artwork"
        first = fig.get("_lab_first") or set()
        todo = self._thin_axis_numbers(fig, T)
        todo = [lb for lb in todo if _lab_id(lb) in first] + [lb for lb in todo if _lab_id(lb) not in first]
        fig["_lab_keyed"] = set()
        fig["_lab_strained"] = set()
        for lb in todo:
            try:
                cells = self.cells(lb["segments"])
                plain = plain_text(lb["segments"])
                # BANA 6.5.1.8 / 6.5.1.13: on number lines and plots numbers go below, letters above
                p.prefer = None
                (bx0, _), (bx1, _) = figure_bbox(fig)
                if lb["anchor"][0] - bx0 < 0.04 * max(bx1 - bx0, 1):
                    p.prefer = 180          # names at the left edge (bar names, row names) go to the left
                elif bx1 - lb["anchor"][0] < 0.04 * max(bx1 - bx0, 1):
                    p.prefer = 0
                if gt in ("number_line", "box_plot", "line_plot"):
                    above = bool(_re.match(r"^\(?[A-Za-z]\)?$|^[\[\]()]$|^\+", plain))   # point letters, brackets, jumps
                    # a plot's name ("Class A") at its left end goes above it: numbers go below, and a column of
                    # names beside the plots would cost the scale a third of the width
                    if lb["anchor"][0] - bx0 < 0.06 * max(bx1 - bx0, 1) and not _PURE_NUMBER.match(plain):
                        above = True
                    p.prefer = 270 if above else 90
                if lb.get("_side") is not None:
                    p.prefer = lb["_side"]          # a grid's scale number moved outside the grid
                if no_num and _PURE_NUMBER.match(plain):
                    cells = [m for m in cells if m != NUM_IND]    # BANA: no numeric indicator on these graphs
                if cells:
                    ax, ay = T(lb["anchor"])
                    if p.prefer is not None and ticks:
                        # a scale number sits under (a letter over) the end of its tick mark, not on the line
                        near = [t for t in ticks if abs(t[0] - ax) < 2.5 and t[1] - 1 <= ay <= t[2] + 1]
                        if near:
                            ay = max(t[2] for t in near) if p.prefer == 90 else min(t[1] for t in near)
                    c0 = getattr(p, "over_lines", 0)
                    if not p.label(cells, ax, ay, name=plain):
                        fig["_lab_keyed"].add(_lab_id(lb))
                    if getattr(p, "over_lines", 0) > c0:
                        fig["_lab_strained"].add(_lab_id(lb))     # placed only on top of lines, as a last resort
            except RuntimeError:
                fig["_lab_keyed"].add(_lab_id(lb))
                self.notes.append("A label could not be placed clearly and needs review.")
        p.prefer, p.cross_ok = None, True
        if getattr(p, "over_lines", 0):
            self.notes.append("A few keyed labels had to sit on top of lines in a crowded spot, with a small gap "
                              "cut in the lines under them. Check them on the proof.")
            p.over_lines = 0
        p.bounds = None
        # Area textures last, so they keep their distance from every line and label (BANA 2.11, 3.4.3.13).
        # Smaller areas first, so a big background texture never covers a small one inside it.
        textured.sort(key=lambda t: abs(cv2.contourArea(np.array(t[0], np.float32))))
        for outline, tex, meaning in textured:
            meaning_orig = (meaning or "").strip()
            if textures.fill_area(p, outline, tex):
                meaning = (meaning or "").strip()
                if meaning and tex not in [t for t, _ in p.tkey]:
                    p.tkey.append((tex, self.cells([{"text": meaning}])))
            elif self._mark_small_area(p, outline):
                # BANA 6.8.3.2: a small shaded square or cell gets one large dot in its centre instead
                if meaning_orig and not any(e[0] == "filled_circle" for e in p.pkey):
                    p.pkey.append(("filled_circle", 4.0, self.cells([{"text": meaning_orig}])))
            else:
                self.notes.append("An area was too small for a texture, so it is shown as an outline.")
        return fig_h + 2*pad + tn_h

    @staticmethod
    def _mark_small_area(p, outline):
        """One 4 mm dot in the middle of a small closed area (at least 5 mm across) that can't hold a texture."""
        a = np.array(outline, float)
        w, h = a[:, 0].max() - a[:, 0].min(), a[:, 1].max() - a[:, 1].min()
        if min(w, h) < 5.0:
            return False
        cx, cy = a.mean(0)
        if not cv2.pointPolygonTest(a.astype(np.float32), (float(cx), float(cy)), False) > 0:
            return False
        draw_point(p, cx, cy, "filled_circle", 4.0, halo=False)
        return True

    def _thin_axis_numbers(self, fig, T):
        """Labels to place. On crowded graph axes, keep every 2nd (or 3rd...) number, keeping 0 where it is
        shown, so the values can sit beside their ticks instead of going into a key (BANA 6.6.1.3)."""
        labels = list(fig.get("labels", []))
        gt = fig.get("graph_type")
        if gt not in THIN_AXIS_TYPES and gt not in ("bar_graph", "pictograph"):
            return labels
        value_axis_only = gt not in THIN_AXIS_TYPES     # bar graphs: only a value scale starting at 0, never bar names
        nums = []
        for i, lb in enumerate(labels):
            plain = plain_text(lb["segments"])
            if _PURE_NUMBER.match(plain) and not plain.startswith("+"):     # "+10" jump labels are not scale values
                x, y = T(lb["anchor"])
                cl = self.cells(lb["segments"])
                if gt in NO_NUMERIC_INDICATOR:
                    cl = [m for m in cl if m != NUM_IND]      # dropped when drawn on these graphs
                nums.append((i, x, y, len(cl), plain))
        drop = set()
        for axis in (0, 1):                 # 0: a row of values along a horizontal axis; 1: a column along a vertical one
            groups = []
            for n in sorted(nums, key=lambda t: t[2 - axis]):
                for g in groups:
                    if abs(g[0][2 - axis] - n[2 - axis]) < 3.0:
                        g.append(n); break
                else:
                    groups.append([n])
            for g in groups:
                if len(g) < 4:
                    continue
                g.sort(key=lambda t: t[1 + axis])
                gaps = [g[k+1][1 + axis] - g[k][1 + axis] for k in range(len(g) - 1)]
                spacing = sorted(gaps)[len(gaps) // 2]
                if spacing <= 0:
                    continue
                need = (max(t[3] for t in g) * CELL_PITCH + 4.8) if axis == 0 else LINE_PITCH + 0.6   # one braille line each
                if spacing >= need:
                    continue
                if value_axis_only and not any(t[4].strip("° ") in ("0", "0.0") for t in g):
                    continue
                kept = self._nice_values(g, spacing, need)
                if kept is None:
                    step = 1
                    while spacing * step < need and step < 5:
                        step += 1
                    zero = next((k for k, t in enumerate(g) if t[4].strip("° ") in ("0", "0.0")), 0)
                    kept = {t[0] for k, t in enumerate(g) if (k - zero) % step == 0}
                drop |= {t[0] for t in g if t[0] not in kept}
        if drop:
            self.notes.append("Some numbers on a crowded graph axis are left out (the scale shows round numbers "
                              "at even steps), as the braille standards allow, so the rest can sit right beside "
                              "their marks.")
        return [lb for i, lb in enumerate(labels) if i not in drop]

    @staticmethod
    def _nice_values(g, spacing, need):
        """For evenly spaced numbers, keep round values at a round step (every 2, 5, 10, 20, 25, 50 ... units),
        the way BANA labels a crowded scale (Example 6-26 labels every 5). None if the numbers aren't a plain
        even scale."""
        try:
            vals = [float(t[4].replace("\u2212", "-").replace("°", "").replace(",", ".").replace(" ", "")) for t in g]
        except ValueError:
            return None
        d = [b - a for a, b in zip(vals[:-1], vals[1:])]
        if not d or min(d) <= 0:
            return None
        unit = sorted(d)[len(d) // 2]
        if any(abs(x - unit) > 1e-6 * max(1, abs(unit)) and abs(x / unit - round(x / unit)) > 1e-6 for x in d):
            return None
        for mult in (1, 2, 2.5, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000):
            step = unit * mult
            if spacing * mult < need:
                continue
            kept = {t[0] for t, v in zip(g, vals) if abs(v / step - round(v / step)) < 1e-6}
            if float(mult).is_integer() and mult > 1:
                # Every mult-th number from the first one, when that keeps both ends of the scale and the
                # round-number choice doesn't (70, 90 ... 150 rather than 80, 100 ... 140).
                m = int(mult)
                ends = {t[0] for k, t in enumerate(g) if k % m == 0}
                if (len(g) - 1) % m == 0 and not ({g[0][0], g[-1][0]} <= kept) and \
                        not any(abs(v) < 1e-9 for v in vals):
                    kept = ends
            if len(kept) >= 2:
                return kept
        return None

    @staticmethod
    def _side_ok(fig):
        """BANA 5.1.4: numbered diagrams go one below the other. Lettered answer choices (5.1.5), clocks to
        compare (6.1.1.2) and unnumbered figures may sit side by side."""
        return not fig.get("number") or _answer_choice(fig) or fig.get("graph_type") == "clock"

    def _line_key(self, p, w, dash, meaning):
        """A line style that means something goes in the key with a 1-inch sample (BANA 5.9.2)."""
        if meaning:
            entry = (w, dash, self.cells([{"text": meaning}]))
            if entry not in p.lkey and not any(e[0] == w and e[1] == dash for e in p.lkey):
                p.lkey.append(entry)

    def _content_bottom(self, p):
        ys = [y for pts, *_ in p.strokes for _, y in pts] + [y for _, y in p.dots]
        return max(ys) if ys else p.top

    def _key_off_page(self, p):
        """Whether p's key can't go at the top of its page with the drawing (so it would get a page of its own)."""
        return self._has_key(p) and self._content_bottom(p) + 3 + p.key_height() + LINE_PITCH * 0.5 > PAGE_H - MARGIN

    @staticmethod
    def _has_key(p):
        return bool(p.key or p.tkey or p.lkey or p.pkey)

    def _move_long_keys(self):
        """BANA 5.8.3: the key comes before the graphic. When it fits, it goes at the top of the page under
        the title and everything else moves down; when it doesn't, it goes on its own page(s) just before
        the graphic's page (5.8.3.2)."""
        out = []
        for p in self.pages:
            if not self._has_key(p) or getattr(p, "is_key_page", False):
                out.append(p)
                continue
            kh = p.key_height() + LINE_PITCH * 0.5          # blank line between key and graphic
            if self._content_bottom(p) + 3 + kh <= PAGE_H - MARGIN:
                self._shift_down(p, p.top - 1.0, kh)
                p.key_y = p.top
                self._last_key = ({(k_, repr(e)) for k_, L in (("t", p.tkey), ("l", p.lkey), ("p", p.pkey), ("k", p.key))
                                   for e in L}, len(out))
                out.append(p)
                continue
            parts = [("t", e) for e in p.tkey] + [("l", e) for e in p.lkey] + \
                    [("p", e) for e in p.pkey] + [("k", e) for e in sorted(p.key, key=lambda e: _key_sort(e[0]))]
            sig = {(kind, repr(e)) for kind, e in parts}
            prev_key = getattr(self, "_last_key", None)
            if prev_key and sig <= prev_key[0] and len(out) - prev_key[1] <= 4 and \
                    self._content_bottom(p) + 3 + LINE_PITCH * 1.5 <= PAGE_H - MARGIN:
                # The same symbols as the key a page or two back (four cross-sections of a tooth): say so in
                # one line instead of repeating the whole key on a page of its own.
                p.tkey, p.lkey, p.pkey, p.key = [], [], [], []
                self._shift_down(p, p.top - 1.0, LINE_PITCH * 1.5)
                p.place_lines(self.cells([{"text": f"Key: same as on page {prev_key[1] + 1}."}]), MARGIN, p.top)
                out.append(p)
                continue
            p.tkey, p.lkey, p.pkey, p.key = [], [], [], []
            prev = out[-1] if out else None
            if prev is not None and not self._has_key(prev) and not getattr(prev, "is_key_page", False):
                # Room at the bottom of the page before (text that ends half way down)? The key goes there,
                # still right before its graphic, instead of on a page of its own.
                head = self.cells([{"text": "Key for the next page:"}])
                y0 = self._content_bottom(prev) + LINE_PITCH * 0.8
                trial = self._setup_page(Page(None, tr=self.tr))
                for kind, e in parts:
                    {"t": trial.tkey, "l": trial.lkey, "p": trial.pkey, "k": trial.key}[kind].append(e)
                if y0 + LINE_PITCH + trial.key_height() <= PAGE_H - MARGIN:
                    prev.place_cells(head, MARGIN, y0)
                    prev.tkey, prev.lkey, prev.pkey, prev.key = trial.tkey, trial.lkey, trial.pkey, trial.key
                    prev.key_y = y0 + LINE_PITCH
                    prev.key_title = trial.key_title
                    prev.is_key_page = True
                    self._last_key = (sig, len(out) - 1)
                    out.append(p)
                    continue
            kpages, k = [], None
            for kind, e in parts:
                need = 2 * LINE_PITCH if kind == "t" else LINE_PITCH
                if k is None or k.top + k.key_height() + need > PAGE_H - MARGIN:
                    k = self._setup_page(Page(None, tr=self.tr))
                    head = f"Key for the next page: {self.title}" if self.title else "Key for the next page"
                    k.top = k.place_lines(self.cells([{"text": head}]), MARGIN, MARGIN) + LINE_PITCH * 0.4
                    k.key_at_top = True
                    k.is_key_page = True
                    if kpages:
                        k.key_title = None
                    kpages.append(k)
                {"t": k.tkey, "l": k.lkey, "p": k.pkey, "k": k.key}[kind].append(e)
            for k2 in kpages[:-1]:
                k2.key_close = None                         # the note closes after the last entry
            self._last_key = (sig, len(out))
            out += kpages + [p]
        self.pages = out

    @staticmethod
    def _shift_down(p, y0, dy):
        """Move everything on the page below y0 down by dy (to make room for the key above it)."""
        mv = lambda pts: [(x, y + dy if y >= y0 else y) for x, y in pts]
        p.strokes = [(mv(pts), *rest) for pts, *rest in p.strokes]
        p.dots = [(x, y + dy) if y >= y0 else (x, y) for x, y in p.dots]
        p.runs = [(x, y + dy if y >= y0 else y, c) for x, y, c in p.runs]

    def render(self, pdf_path, extra=True):
        """Swell-paper PDF at pdf_path; with extra, also <name>-viewplus.pdf and <name>-lines.pdf."""
        self._move_long_keys()
        modes = [("swell", pdf_path)]
        if extra:
            base = pdf_path[:-4]
            modes += [("viewplus", base + "-viewplus.pdf"), ("lines", base + "-lines.pdf")]
        for mode, path in modes:
            c = canvas.Canvas(path, pagesize=(PAGE_W*mm, PAGE_H*mm))
            for p in self.pages:
                p.draw(c, mode)
            c.save()
        if extra:
            from app import formats
            formats.fix_viewplus_pdf(base + "-viewplus.pdf")


def _boxes_fit_braille(fig, lay):
    """A figure that is only boxes with one label in each (tags, cards, answer boxes) is redrawn with every box
    wide enough for its braille, in the same rows and columns, so the words sit inside their boxes instead of
    out on lead lines. Print boxes are sized for print letters, which are far smaller than braille."""
    shapes, labels = fig.get("shapes") or [], fig.get("labels") or []
    boxes = [sh for sh in shapes if sh.get("kind") == "polygon" and len(sh.get("points") or []) in (4, 5)
             and not sh.get("texture")]
    if len(boxes) < 2 or len(boxes) != len(shapes) or len(labels) != len(boxes):
        return fig

    def inside(pt, sh):
        xs, ys = [q[0] for q in sh["points"]], [q[1] for q in sh["points"]]
        return min(xs) <= pt[0] <= max(xs) and min(ys) <= pt[1] <= max(ys)
    pairs = []
    for sh in boxes:
        mine = [lb for lb in labels if inside(lb["anchor"], sh)]
        if len(mine) != 1:
            return fig
        xs, ys = [q[0] for q in sh["points"]], [q[1] for q in sh["points"]]
        pairs.append(((sum(xs) / len(xs), sum(ys) / len(ys)), max(xs) - min(xs), mine[0]))
    # roomy boxes: about 7 mm of blank space around the braille, so the box edge isn't mistaken for a dot
    width = max(len(lay.cells(lb["segments"])) for _, _, lb in pairs) * CELL_PITCH + 14
    height = 2 * DOT_PITCH + 20          # about a 1 inch tall box, like the print tags (readers found 18 mm cramped)

    def groups(vals, tol):
        out = []
        for v in sorted(vals):
            if not out or v - out[-1][-1] > tol:
                out.append([v])
            else:
                out[-1].append(v)
        return [sum(g) / len(g) for g in out]
    tol = 0.5 * min(w for _, w, _ in pairs)
    cols = groups([c[0] for c, _, _ in pairs], tol)
    rows = groups([c[1] for c, _, _ in pairs], tol)
    pitch_x, pitch_y = width + 14, height + 8
    if len(cols) * pitch_x > PAGE_W - 2 * MARGIN - 10:
        return fig                                   # too wide: leave it to the usual layout
    new_shapes, new_labels = [], []
    for (cx, cy), _, lb in pairs:
        i = min(range(len(cols)), key=lambda k: abs(cols[k] - cx))
        j = min(range(len(rows)), key=lambda k: abs(rows[k] - cy))
        x0, y0 = i * pitch_x, j * pitch_y
        new_shapes.append({"kind": "polygon", "weight": "main", "style": "solid", "filled": False,
                           "points": [[x0, y0], [x0 + width, y0], [x0 + width, y0 + height], [x0, y0 + height]]})
        new_labels.append({**lb, "anchor": [x0 + width / 2, y0 + height / 2]})
    out = {**fig, "shapes": new_shapes, "labels": new_labels}
    out["_same_size"] = max(len(cols) * pitch_x, len(rows) * pitch_y)      # drawn at braille size, not scaled
    return out


DETAIL_VIEWS = False   # close-up views: graded worse in the Dec 7 blind test; off until reworked


def _scene_json(scene):
    import json as _json
    return _json.dumps(scene, default=lambda o: o.tolist() if hasattr(o, "tolist") else
                       sorted(o, key=str) if isinstance(o, (set, frozenset)) else float(o))


def build_pdf(scene, pdf_path, code="ueb2", math_code="ueb", paper="letter"):
    from app import config as _cfg
    want = _cfg.PAPERS.get(paper, _cfg.PAPERS["letter"])[1]
    if not os.environ.get("TACTILE_PAGE_MM") and (abs(want[0] - PAGE_W) > 0.5 or abs(want[1] - PAGE_H) > 0.5):
        # Every download is laid out on the customer's paper. The page size is fixed when the drawing engine
        # loads, so another size is laid out in a second process.
        return _build_on_paper(scene, pdf_path, code, math_code, want)
    scene_in = None if os.environ.get("TACTILE_PAGE_MM") or not EMBOSSER_PAGE_MM else _scene_json(scene)
    lay = Layout(scene.get("title", ""), code, math_code)
    norm = lambda s: " ".join(str(s).lower().split()).strip(" .:")
    title = norm(scene.get("title", ""))
    items = list(scene["items"])
    if items and items[0]["type"] == "text" and title and \
            norm("".join(x.get("text", "") for x in items[0]["segments"])) == title:
        items = items[1:]                        # the title already heads every page
    # A figure's "number" is one short line beside or above it ("Figure 3.11"). When the plan puts a whole
    # caption there ("Figure 3.11 - Part 1: Total and 18-34"), the rest becomes a heading before the figure,
    # so it wraps like any text instead of running past the right margin.
    out = []
    for it in items:
        num = str(it.get("number") or "") if it["type"] == "figure" else ""
        if len(num) > 18:
            m = _re.match(r"^\s*((?:Figure|Fig\.|Table|Graph|Chart|Map|Diagram)\s*[\w.\-]{1,8})\s*[-\u2014\u2013:,.]*\s*(.+)$", num, _re.I)
            head, rest = (m.group(1), m.group(2)) if m else ("", num)
            out.append({"type": "text", "segments": [{"text": (head + ": " if head else "") + rest}]})
            it = {**it, "number": ""}
        out.append(it)
    items = out
    # A caption printed under its figure ("FIGURE 5.26 The principle of proximity suggests...") is read before
    # the figure instead: a reader then knows what to look for, and the caption can't be left on the next page
    # (a reader met two groups of dots with the explanation a page later). BANA allows captions before graphics.
    k = 0
    while k + 1 < len(items):
        fig_it, cap = items[k], items[k + 1]
        if fig_it["type"] == "figure" and fig_it.get("shapes") and cap["type"] == "text":
            t = "".join(sg.get("text", "") for sg in cap["segments"]).strip()
            num = str(fig_it.get("number") or "").strip()
            if (num and t.lower().startswith(num.lower())) or \
                    _re.match(r"^(figure|fig\.|table|graph|map|diagram|chart)\s*[\w.\-]{1,8}\b", t, _re.I):
                items[k], items[k + 1] = cap, fig_it
                k += 1
        k += 1
    figs = [it for it in items if it["type"] == "figure" and it.get("shapes")]
    if len(figs) == 1 or scene.get("_personal"):
        # one figure, or a personal picture (a photo to enjoy): the drawing fills the page, so arms, hands and
        # paws can be felt and not just heads
        for f in figs if scene.get("_personal") else figs[:1]:
            f["_solo"] = True
    # Figures that are the same size in print (two hundred blocks to compare, the layers of a cube structure,
    # answer-choice diagrams) are drawn at the same size, the larger of their sizes.
    sizes = []
    for f in figs:
        edge_scale_numbers(f)
        (mx, my), (Mx, My) = figure_bbox(f)
        sizes.append((max(Mx - mx, 1), max(My - my, 1)))
    for i, f in enumerate(figs):
        group = [j for j, (w, h) in enumerate(sizes)
                 if abs(w - sizes[i][0]) <= 0.12 * max(w, sizes[i][0]) and abs(h - sizes[i][1]) <= 0.12 * max(h, sizes[i][1])]
        if len(group) > 1:
            size = max(target_long_side({**figs[j], "_target": None}) for j in group)
            if all(Layout._side_ok(figs[j]) and len(figs[j].get("labels", [])) <= 6
                   and figs[j].get("graph_type") != "map" for j in group) and sizes[i][0] / sizes[i][1] < 2.5:
                # (long thin figures such as number lines go one to a row anyway, at full width)
                size = min(size, 86.0)           # two to a row, so they can be compared side by side (BANA 5.1.5)
            f["_same_size"] = size
    for k, it in enumerate(items):
        if it["type"] == "text":
            nxt = items[k + 1] if k + 1 < len(items) else None
            if nxt and nxt["type"] == "figure" and nxt.get("shapes"):
                lay.keep_with_figure(it["segments"], nxt)
            lay.add_text(it["segments"])
        elif it["type"] == "figure" and it.get("shapes"):
            if it.get("_edge_numbers") and lay.english:
                it["_tn"] = "Scale numbers are below and left of the grid."
            if it.get("measure"):
                lay.notes.append("A drawing that is meant to be measured is not at its print size, so a ruler "
                                 "or protractor reading will differ from print. Use the lengths and angles "
                                 "given in the problem.")
                if lay.english:
                    lay.add_tn("The drawing below is not at print size.")
            it = _boxes_fit_braille(it, lay)
            parts = [it]
            if DETAIL_VIEWS and not it.get("_detail"):
                # Lay the figure out once on its own; if its keyed labels bunch in one part, draw an overview
                # with that part boxed, then the part enlarged on its own (BANA: detail views for busy spots).
                trial = Layout(scene.get("title", ""), code, math_code)
                probe = copy.deepcopy(it)
                try:
                    trial.add_figure(probe)
                    from app.detail import split_crowded
                    parts = split_crowded(it, (probe.get("_lab_keyed") or set()) | (probe.get("_lab_strained") or set()), _lab_id)
                except Exception:
                    parts = [it]
            for part in parts:
                if part.get("_caption"):
                    part["_detail_view"] = True
                    lay.new_page() if lay.y > lay.page.top + 1 else None
                    lay.add_text([{"text": part["_caption"]}])
                lay.add_figure(part)
    lay.render(pdf_path)
    if scene_in:
        _embosser_layout(scene_in, pdf_path, code, math_code)
    qa = [p.qa() for p in lay.pages]
    from app import formats
    return {"pages": len(lay.pages), "qa": qa, "notes": list(dict.fromkeys(lay.notes)),   # each note once
            "brf": [formats.brf_page(p.runs) for p in lay.pages],
            "min_clearance_mm": min([q["min_clearance_mm"] for q in qa if q["min_clearance_mm"] is not None], default=None)}


# Off by default: on a PixBlaster printing from Edge, an 11 x 11 page came out shrunk to about three quarters
# size (3-4 inches spare on the right, 2 at the bottom), while letter pages print at full size. Set
# EMBOSSER_PAGE_MM (e.g. "279.4x279.4") to lay the embosser version out on another page size.
EMBOSSER_PAGE_MM = os.environ.get("EMBOSSER_PAGE_MM", "")


def _build_on_paper(scene, pdf_path, code, math_code, page_mm):
    import json as _json, tempfile, sys
    with tempfile.TemporaryDirectory() as t:
        sp, rp = os.path.join(t, "scene.json"), os.path.join(t, "result.json")
        with open(sp, "w") as f:
            f.write(_scene_json(scene))
        prog = ("import json, sys; from app.convert import build_pdf; "
                "r = build_pdf(json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3], sys.argv[4]); "
                "json.dump(r, open(sys.argv[5], 'w'))")
        env = dict(os.environ, TACTILE_PAGE_MM=f"{page_mm[0]}x{page_mm[1]}", EMBOSSER_PAGE_MM="")
        r = subprocess.run([sys.executable, "-c", prog, sp, pdf_path, code, math_code, rp], env=env,
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           capture_output=True, text=True, timeout=900)
        if r.returncode != 0:
            raise RuntimeError("layout on the chosen paper failed:\n" + r.stderr[-3000:])
        return _json.load(open(rp))


def _embosser_layout(scene_json, pdf_path, code, math_code):
    """Lay the page out again on 11 x 11 inch pages for ViewPlus and APH embossers, and use that as the
    -viewplus.pdf. Braille paper is 11.5 x 11; a page wider than it is tall gets turned sideways by browsers
    and Word (ViewPlus FAQ 57), while an 11 x 11 page prints upright at full size (PixBlaster test, Dec 2026).
    Done in a second process because the page size is fixed when the drawing engine loads."""
    import tempfile, shutil, sys
    base = pdf_path[:-4]
    with tempfile.TemporaryDirectory() as t:
        sp = os.path.join(t, "scene.json")
        with open(sp, "w") as f:
            f.write(scene_json)
        env = dict(os.environ, TACTILE_PAGE_MM=EMBOSSER_PAGE_MM)
        out = os.path.join(t, "e.pdf")
        prog = ("import json, sys; from app.convert import build_pdf; "
                "build_pdf(json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3], sys.argv[4])")
        r = subprocess.run([sys.executable, "-c", prog, sp, out, code, math_code], env=env,
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           capture_output=True, text=True, timeout=600)
        if r.returncode == 0 and os.path.exists(out[:-4] + "-viewplus.pdf"):
            shutil.copy(out[:-4] + "-viewplus.pdf", base + "-viewplus.pdf")
        else:                                        # keep the letter-size embosser file rather than none
            import logging
            logging.getLogger(__name__).warning("11x11 embosser layout failed: %s", r.stderr[-2000:])


def previews(pdf_path, out_dir, dpi=100):
    os.makedirs(out_dir, exist_ok=True)
    subprocess.run(["pdftoppm", "-r", str(dpi), "-png", pdf_path, os.path.join(out_dir, "page")], check=True)
    names = sorted(f for f in os.listdir(out_dir) if f.startswith("page") and f.endswith(".png"))
    for n in names:
        try:
            watermark(os.path.join(out_dir, n))
        except Exception:
            pass                                  # a preview without a watermark is better than no preview
    return names


LOGO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "logo.png")


def watermark(png_path, opacity=0.16):
    """Proof previews only: the Nova's Training logo and PROOF tiled diagonally across the page, faint enough
    to check the layout through, so a preview can't stand in for the paid file. Downloads stay clean."""
    from PIL import Image, ImageDraw, ImageFont
    page = Image.open(png_path).convert("RGBA")
    W, H = page.size
    logo = Image.open(LOGO).convert("RGBA")
    lw = int(W * 0.42)
    logo = logo.resize((lw, max(1, int(logo.height * lw / logo.width))), Image.LANCZOS)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", max(10, int(W * 0.06)))
    except OSError:
        font = ImageFont.load_default()
    tw = int(draw_w := ImageDraw.Draw(page).textlength("PROOF", font=font))
    tile = Image.new("RGBA", (max(lw, tw) + 20, logo.height + int(W * 0.08) + 10), (0, 0, 0, 0))
    tile.alpha_composite(logo, ((tile.width - lw) // 2, 0))
    ImageDraw.Draw(tile).text(((tile.width - tw) // 2, logo.height + 4), "PROOF", font=font, fill=(20, 30, 110, 255))
    tile = tile.rotate(30, expand=True, resample=Image.BICUBIC)
    a = tile.getchannel("A").point(lambda v: int(v * opacity))
    tile.putalpha(a)
    layer = Image.new("RGBA", page.size, (0, 0, 0, 0))
    sx, sy = int(tile.width * 0.95), int(tile.height * 0.85)
    for row, y in enumerate(range(-tile.height // 2, H, sy)):
        for x in range(-tile.width // 2 + (sx // 2 if row % 2 else 0), W, sx):
            layer.alpha_composite(tile, (max(x, 0), max(y, 0)), (max(-x, 0), max(-y, 0)))
    page.alpha_composite(layer)
    page.convert("RGB").save(png_path, optimize=True)


def _toward(a, b, d):
    """Point d mm from a toward b."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    v = b - a; L = max(np.linalg.norm(v), 1e-6)
    return tuple(a + v / L * min(d, L * 0.4))


def arrowhead(p, tip, prev, w, open_head=False):
    """BANA 3.4.3.7: a solid isosceles head with 30-45 degrees between its long sides (here 41), or an open
    head whose two barbs form two sides of an equilateral triangle (used for chemical arrows)."""
    tip, prev = np.asarray(tip, float), np.asarray(prev, float)
    d = (tip - prev) / max(np.linalg.norm(tip - prev), 1e-6); nrm = np.array([-d[1], d[0]])
    if open_head:
        L = 7.0
        b1 = tip - d*L*math.cos(math.radians(30)) + nrm*L*math.sin(math.radians(30))
        b2 = tip - d*L*math.cos(math.radians(30)) - nrm*L*math.sin(math.radians(30))
        p.add([tuple(b1), tuple(tip), tuple(b2)], max(w, 1.0))
    else:
        base = tip - d*8
        p.add([tuple(tip), tuple(base + nrm*3.0), tuple(base - nrm*3.0)], 0.8, closed=True, fill=True)
