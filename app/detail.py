"""Close-up pages for crowded spots (BANA 3.4: when a drawing is too busy to label clearly, show the busy part
again, enlarged, on its own: an overview plus a detail view).

split_crowded(fig, measure) looks at where a figure's labels ended up keyed or crossing other lines when it was
laid out (measure(fig) -> set of label ids that were keyed), and if they bunch in one part of the figure, returns
[overview, detail]: the overview keeps the whole drawing, labels outside the busy part, and a dashed box marked
"Detail A" around it; the detail is that box, clipped out and drawn as its own figure, with the labels inside it.
Otherwise it returns [fig] unchanged."""
import copy
import math

GRAPH_TYPES_KEEP = {"number_line", "coordinate_plane", "bar_chart", "line_graph", "line_plot", "box_plot",
                    "histogram", "pie_chart", "scatter_plot", "table", "geometry", "measuring", "money", "cubes",
                    "squares", "three_d", "chart", "graph"}


def _ellipse_pts(cx, cy, rx, ry, n=48):
    return [(cx + rx * math.cos(2 * math.pi * k / n), cy + ry * math.sin(2 * math.pi * k / n)) for k in range(n)]


def _clip_segment(a, b, r):
    """Liang-Barsky: the part of segment a-b inside rectangle r = (x0, y0, x1, y1), or None."""
    x0, y0, x1, y1 = r
    dx, dy = b[0] - a[0], b[1] - a[1]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):
        if p == 0:
            if q < 0:
                return None
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return None
    return (a[0] + t0 * dx, a[1] + t0 * dy), (a[0] + t1 * dx, a[1] + t1 * dy)


def _clip_polyline(pts, r):
    """Pieces of an open line inside r."""
    runs, cur = [], []
    for a, b in zip(pts, pts[1:]):
        seg = _clip_segment(a, b, r)
        if seg is None:
            if len(cur) > 1:
                runs.append(cur)
            cur = []
            continue
        p, q = seg
        if cur and math.dist(cur[-1], p) < 1e-6:
            cur.append(q)
        else:
            if len(cur) > 1:
                runs.append(cur)
            cur = [p, q]
        if math.dist(q, b) > 1e-6:          # left the box
            runs.append(cur); cur = []
    if len(cur) > 1:
        runs.append(cur)
    return [r_ for r_ in runs if len(r_) > 1]


def _clip_polygon(pts, r):
    """Sutherland-Hodgman: a closed outline cut to r."""
    x0, y0, x1, y1 = r
    edges = (lambda p: p[0] >= x0, lambda p: p[0] <= x1, lambda p: p[1] >= y0, lambda p: p[1] <= y1)

    def cross(a, b, k):
        if k < 2:
            x = x0 if k == 0 else x1
            t = (x - a[0]) / ((b[0] - a[0]) or 1e-9)
            return (x, a[1] + t * (b[1] - a[1]))
        y = y0 if k == 2 else y1
        t = (y - a[1]) / ((b[1] - a[1]) or 1e-9)
        return (a[0] + t * (b[0] - a[0]), y)
    out = list(pts)
    for k, inside in enumerate(edges):
        if not out:
            break
        src, out = out, []
        for i, cur in enumerate(src):
            prev = src[i - 1]
            if inside(cur):
                if not inside(prev):
                    out.append(cross(prev, cur, k))
                out.append(cur)
            elif inside(prev):
                out.append(cross(prev, cur, k))
    return out if len(out) >= 3 else None


def _inside(p, r):
    return r[0] <= p[0] <= r[2] and r[1] <= p[1] <= r[3]


def clip_figure(fig, r):
    """The part of a figure inside r, as a figure of its own (same coordinates; the layout rescales it)."""
    shapes = []
    for sh in fig.get("shapes", []):
        kind = sh.get("kind")
        if kind == "point":
            if _inside(sh.get("center") or (0, 0), r):
                shapes.append(copy.deepcopy(sh))
            continue
        if kind == "ellipse":
            c = sh.get("center") or (0, 0)
            rad = sh.get("radius") or 0
            rx, ry = (rad, rad) if not isinstance(rad, (list, tuple)) else rad
            if all(_inside(p, r) for p in ((c[0] - rx, c[1] - ry), (c[0] + rx, c[1] + ry))):
                shapes.append(copy.deepcopy(sh)); continue
            pts = _ellipse_pts(c[0], c[1], rx, ry)
            sh = {k: v for k, v in sh.items() if k not in ("center", "radius")}
            sh["kind"] = "polygon"; sh["points"] = pts
            kind = "polygon"
        pts = [tuple(p) for p in sh.get("points") or []]
        if len(pts) < 2:
            continue
        base = {k: v for k, v in sh.items() if k not in ("points", "trace", "seed")}
        if kind == "polygon" and (sh.get("filled") or sh.get("texture")):
            cp = _clip_polygon(pts, r)
            if cp:
                shapes.append({**base, "points": [list(p) for p in cp]})
            continue
        closed = kind == "polygon"
        for run in _clip_polyline(pts + ([pts[0]] if closed else []), r):
            s2 = {**base, "kind": "arrow" if kind == "arrow" else "polyline", "points": [list(p) for p in run]}
            if kind == "arrow":
                # keep an arrowhead only where the line really ends inside the box
                ends = sh.get("arrow_ends") or "end"
                keep = []
                if ends in ("start", "both") and math.dist(run[0], pts[0]) < 1e-6:
                    keep.append("start")
                if ends in ("end", "both") and math.dist(run[-1], pts[-1]) < 1e-6:
                    keep.append("end")
                if not keep:
                    s2["kind"] = "polyline"
                else:
                    s2["arrow_ends"] = "both" if len(keep) == 2 else keep[0]
            shapes.append(s2)
    labels = [copy.deepcopy(lb) for lb in fig.get("labels", []) if _inside(lb["anchor"], r)]
    d = {k: copy.deepcopy(v) for k, v in fig.items() if not k.startswith("_") and k not in ("shapes", "labels")}
    d.update(shapes=shapes, labels=labels, right_angles=[])
    return d


def _bbox(pts):
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def busy_box(fig, keyed_ids, lab_id):
    """The rectangle around the bunch of labels that ended up keyed, grown a little, or None when they are
    spread over the whole figure (an enlarged part would then be the whole figure again)."""
    from app.convert import figure_bbox
    (mx, my), (Mx, My) = figure_bbox(fig)
    W, H = max(Mx - mx, 1), max(My - my, 1)
    bad = [lb["anchor"] for lb in fig.get("labels", []) if lab_id(lb) in keyed_ids]
    if len(bad) < 3:
        return None
    # densest group: start from each bad anchor, take the bad anchors within a quarter of the figure
    rad = 0.28 * max(W, H)
    best = max((sorted(bad, key=lambda q: math.dist(p, q))[:len(bad)] for p in bad),
               key=lambda grp: sum(1 for q in grp if math.dist(grp[0], q) <= rad))
    grp = [q for q in best if math.dist(best[0], q) <= rad]
    if len(grp) < 3:
        return None
    x0, y0, x1, y1 = _bbox(grp)
    pad = 0.08 * max(W, H)
    x0, y0, x1, y1 = max(mx, x0 - pad), max(my, y0 - pad), min(Mx, x1 + pad), min(My, y1 + pad)
    if (x1 - x0) * (y1 - y0) > 0.45 * W * H:           # not a part: the whole drawing is busy
        return None
    # a box with a sensible shape (very thin slivers read poorly)
    if (x1 - x0) < 0.3 * (y1 - y0):
        c = (x0 + x1) / 2; x0, x1 = max(mx, c - 0.15 * (y1 - y0)), min(Mx, c + 0.15 * (y1 - y0))
    if (y1 - y0) < 0.3 * (x1 - x0):
        c = (y0 + y1) / 2; y0, y1 = max(my, c - 0.15 * (x1 - x0)), min(My, c + 0.15 * (x1 - x0))
    return x0, y0, x1, y1


def split_crowded(fig, keyed_ids, lab_id, name="A"):
    if fig.get("graph_type") in GRAPH_TYPES_KEEP or fig.get("_detail") or len(fig.get("labels", [])) < 6:
        return [fig]
    r = busy_box(fig, keyed_ids, lab_id)
    if r is None:
        return [fig]
    inside = [lb for lb in fig.get("labels", []) if _inside(lb["anchor"], r)]
    if len(inside) < 3 or len(inside) == len(fig.get("labels", [])):
        return [fig]
    x0, y0, x1, y1 = r
    over = copy.deepcopy(fig)
    over["labels"] = [lb for lb in over.get("labels", []) if not _inside(lb["anchor"], r)]
    over["shapes"] = over.get("shapes", []) + [{"kind": "polygon", "weight": "thin", "style": "dashed",
                                                "filled": False, "meaning": "area shown enlarged in the detail",
                                                "points": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}]
    over["labels"].append({"segments": [{"text": f"detail {name}"}], "anchor": [x1, y0]})
    det = clip_figure(fig, r)
    det["_detail"] = True
    det["_target"] = None
    det["kind"] = fig.get("kind")
    num = str(fig.get("number") or "").strip()
    det["number"] = ""
    det["_caption"] = f"Detail {name}{(' of ' + num) if num else ''}: the dashed box, enlarged."
    over["_detail"] = True                                # never split again
    return [over, det]
