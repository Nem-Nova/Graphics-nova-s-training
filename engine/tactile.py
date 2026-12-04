"""Prototype: turn an AI-simplified drawing spec into a tactile-ready PDF.

Output is a US Letter PDF meant for swell (capsule) paper or a ViewPlus-style
graphics embosser: black raised lines + real braille labels drawn to Library of
Congress cell geometry. Labels are auto-placed with clearance from lines; if a
label can't fit, it falls back to a lettered key.
"""
import json, math, sys
import numpy as np, cv2, louis
from reportlab.pdfgen import canvas
from reportlab.lib.units import mm

PAGE_W, PAGE_H = 215.9, 279.4          # US Letter, mm
MARGIN = 12.7
# Library of Congress / BANA braille geometry (mm)
DOT_PITCH = 2.34      # dot-to-dot within a cell
CELL_PITCH = 6.22     # cell-to-cell
LINE_PITCH = 10.16    # line-to-line
DOT_DIAM = 1.45 * 0.80  # reduced 20% because swell paper spreads dots
CLEAR = 3.2           # min clearance between braille and lines (~1/8 in)

BRL_ASCII = " A1B'K2L@CIF/MSP\"E3H9O6R^DJG>NTQ,*5<-U8V.%[$+X!&;:4\\0Z7(_?W]#Y)="

def to_braille(text, table="en-ueb-g2.ctb"):
    asc = louis.translateString([table], text).translate(str.maketrans("`{|}~", "@[\\]^")).upper()
    return [BRL_ASCII.index(c) for c in asc]

def cell_dots(mask, x, y):
    """Dot centres for one cell whose top-left dot centre is (x,y) (y grows down)."""
    out = []
    for bit, (col, row) in enumerate([(0,0),(0,1),(0,2),(1,0),(1,1),(1,2)]):
        if mask & (1 << bit):
            out.append((x + col*DOT_PITCH, y + row*DOT_PITCH))
    return out

def braille_size(cells):
    return (len(cells)-1)*CELL_PITCH + DOT_PITCH, 2*DOT_PITCH


class Page:
    RES = 4  # obstacle raster: px per mm

    def __init__(self, title, tr=None):
        self.tr = tr or to_braille   # text -> list of 6-dot cell masks (braille code chosen by the customer)
        self.strokes = []   # (pts_mm, width_mm, closed, fill, dash)
        self.dots = []      # braille dot centres (mm, y down)
        self.runs = []      # (x, y, cells): every braille run placed, for embosser formats and BRF
        self.texture_idx = set()   # indexes of strokes that belong to area textures
        self.tkey = []      # area textures to explain in the key: (texture name, braille cells)
        self.key_at_top = False
        self.key = []
        self.leaders = set()
        self.grid = np.zeros((int(PAGE_H*self.RES), int(PAGE_W*self.RES)), np.uint8)
        self.title = title
        self.top = MARGIN + LINE_PITCH * 1.6   # leave title line
        if title:
            self.place_text(title, MARGIN, MARGIN, register=True)
        else:
            self.top = MARGIN

    # ---------- geometry ----------
    def _px(self, pts):
        return (np.array(pts) * self.RES).astype(np.int32)

    def add(self, pts, width=1.5, closed=False, fill=False, dash=None):
        self.strokes.append((pts, width, closed, fill, dash))
        p = self._px(pts)
        if fill:
            cv2.fillPoly(self.grid, [p], 255)
        cv2.polylines(self.grid, [p], closed, 255, max(1, int(width*self.RES)))

    def place_lines(self, text, x, y, max_cells=30):
        """Word-wrapped braille paragraph; returns the y below it."""
        cells = self._cells(text); line = []; words = []; cur = []
        for m in cells + [0]:
            if m == 0:
                if cur: words.append(cur); cur = []
            else: cur.append(m)
        for w in words:
            if line and len(line) + 1 + len(w) > max_cells:
                self.place_cells(line, x, y); y += LINE_PITCH; line = []
            line = line + [0] + w if line else list(w)
        if line: self.place_cells(line, x, y); y += LINE_PITCH
        return y

    def place_cells(self, cells, x, y, register=True):
        self.runs.append((x, y, list(cells)))
        for i, m in enumerate(cells):
            self.dots += cell_dots(m, x + i*CELL_PITCH, y)
        w, h = braille_size(cells)
        if register:
            cv2.rectangle(self.grid, (int((x-1)*self.RES), int((y-1)*self.RES)),
                          (int((x+w+1)*self.RES), int((y+h+1)*self.RES)), 255, -1)
        return w, h

    def _cells(self, text):
        return list(text) if isinstance(text, (list, tuple)) else self.tr(text)

    def place_text(self, text, x, y, register=True):
        cells = self._cells(text)
        self.runs.append((x, y, list(cells)))
        for i, m in enumerate(cells):
            self.dots += cell_dots(m, x + i*CELL_PITCH, y)
        w, h = braille_size(cells)
        if register:
            x0, y0 = int((x-1)*self.RES), int((y-1)*self.RES)
            cv2.rectangle(self.grid, (x0, y0), (int((x+w+1)*self.RES), int((y+h+1)*self.RES)), 255, -1)
        return w, h

    bounds = None   # optional (x0, y0, x1, y1) area labels must stay inside

    def box_clear(self, x, y, w, h):
        x0, y0, x1, y1 = self.bounds or (MARGIN, self.top, PAGE_W-MARGIN, PAGE_H-MARGIN)
        if x < x0 or y < y0 or x+w > x1 or y+h > y1:
            return False
        c = (CLEAR + DOT_DIAM/2)*self.RES   # measured from dot edge, not centre
        x0, y0 = int(x*self.RES-c), int(y*self.RES-c)
        x1, y1 = int((x+w)*self.RES+c), int((y+h)*self.RES+c)
        return not self.grid[max(y0,0):y1, max(x0,0):x1].any()

    def label(self, text, ax, ay, leader=True):
        """Place a braille label near anchor (ax,ay); leader line to anchor.
        text may be a string or a ready list of braille cells."""
        cells = self._cells(text)
        w, h = braille_size(cells)
        for dist in (8, 12, 16, 22, 30, 40, 55, 70):
            for ang in range(0, 360, 20):
                cx = ax + dist*math.cos(math.radians(ang))
                cy = ay + dist*math.sin(math.radians(ang))
                x, y = cx - w/2, cy - h/2
                if not self.box_clear(x, y, w, h):
                    continue
                # leader from box edge toward anchor must not cross other lines
                ex, ey = min(max(ax, x), x+w), min(max(ay, y), y+h)
                vx, vy = ax-ex, ay-ey
                L = math.hypot(vx, vy)
                if leader and L > CLEAR+1:
                    sx, sy = ex + vx/L*CLEAR*1.0, ey + vy/L*CLEAR*1.0
                    tx, ty = ax - vx/L*1.5, ay - vy/L*1.5
                    if self._segment_hits((sx, sy), (tx, ty), ignore=(ax, ay)):
                        continue
                    self.place_text(cells, x, y)
                    self.add([(sx, sy), (tx, ty)], width=0.8)
                    self.leaders.add(len(self.strokes)-1)
                else:
                    self.place_text(cells, x, y)
                return True
        # fallback: key letter near the anchor, full text listed in the key
        k = len(self.key)
        abc = "abcdefghijklmnopqrstuvwxyz"
        letter = abc[k] if k < 26 else abc[k // 26 - 1] + abc[k % 26]     # a..z, then aa, ab, ...
        kcells = self.tr(letter)                 # a lone letter gets a grade 1 indicator
        kw, kh = braille_size(kcells)
        for dist in (5, 7, 9, 12, 15, 19):       # right next to the anchor, no leader needed
            for ang in range(0, 360, 15):
                x = ax + dist*math.cos(math.radians(ang)) - kw/2
                y = ay + dist*math.sin(math.radians(ang)) - kh/2
                if self.box_clear(x, y, kw, kh):
                    self.key.append((letter, cells))
                    self.place_text(letter, x, y); return False
        # further out on a leader line; last resort, a leader that crosses other lines (better than
        # dropping the label: a missing label is missing information)
        for allow_cross in (False, True):
            for dist in (24, 30, 38, 48, 60, 75, 90):
                for ang in range(0, 360, 10):
                    x = ax + dist*math.cos(math.radians(ang)) - kw/2
                    y = ay + dist*math.sin(math.radians(ang)) - kh/2
                    if not self.box_clear(x, y, kw, kh):
                        continue
                    ex, ey = min(max(ax, x), x+kw), min(max(ay, y), y+kh)
                    vx, vy = ax-ex, ay-ey
                    L = math.hypot(vx, vy)
                    sx, sy = ex + vx/L*CLEAR, ey + vy/L*CLEAR
                    tx, ty = ax - vx/L*1.5, ay - vy/L*1.5
                    if not allow_cross and self._segment_hits((sx, sy), (tx, ty), ignore=(ax, ay)):
                        continue
                    self.key.append((letter, cells))
                    self.place_text(letter, x, y)
                    self.add([(sx, sy), (tx, ty)], width=0.8)
                    self.leaders.add(len(self.strokes)-1)
                    return False
        raise RuntimeError("no room for a label - needs human review")

    def _segment_hits(self, a, b, ignore=None):
        tmp = np.zeros_like(self.grid)
        cv2.line(tmp, tuple(self._px([a])[0]), tuple(self._px([b])[0]), 255, int(2*2.6*self.RES))
        if ignore is not None:   # the leader is allowed to arrive at its own target
            cv2.circle(tmp, tuple(self._px([ignore])[0]), int(3.5*self.RES), 0, -1)
        return bool((tmp & self.grid).any())

    def qa(self):
        """Distance (mm) from every braille dot edge to the nearest drawn line edge."""
        R = 10
        g = np.zeros((int(PAGE_H*R), int(PAGE_W*R)), np.uint8)
        for i, (pts, width, closed, fill, dash) in enumerate(self.strokes):
            if i in self.leaders: continue   # a label's own leader is meant to sit close
            p = (np.array(pts)*R).astype(np.int32)
            if fill: cv2.fillPoly(g, [p], 255)
            cv2.polylines(g, [p], closed, 255, max(1, int(width*R)))
        dist = cv2.distanceTransform(255-g, cv2.DIST_L2, 5) / R
        d = [dist[int(y*R), int(x*R)] - DOT_DIAM/2 for x, y in self.dots
             if 0 <= int(y*R) < g.shape[0] and 0 <= int(x*R) < g.shape[1]]
        inside = all(MARGIN-1 <= x <= PAGE_W-MARGIN+1 and MARGIN-1 <= y <= PAGE_H-MARGIN+1 for x, y in self.dots)
        return {"min_clearance_mm": round(float(min(d)), 2) if d and self.strokes else None,
                "dots_within_margins": inside,
                "min_line_width_mm": min((w for _, w, *_ in self.strokes), default=None)}

    # ---------- output ----------
    def key_lines_needed(self):
        return len(self.key)

    def key_height(self):
        return 2 * LINE_PITCH * len(self.tkey) + LINE_PITCH * len(self.key)

    def finish_key(self):
        """Write the key (once): area textures first, each with a 1 x 1/2 inch sample and its meaning
        starting in cell 6 (BANA 5.8.4, 5.9.1), then the letter key for labels."""
        if (self.key or self.tkey) and not getattr(self, "_key_done", False):
            from engine import textures
            y = self.top if self.key_at_top else PAGE_H - MARGIN - self.key_height()
            for name, cells in self.tkey:
                textures.swatch(self, MARGIN, y, name)
                self.place_cells(list(cells), MARGIN + 5 * CELL_PITCH, y + 1.5, register=False)
                y += 2 * LINE_PITCH
            for letter, cells in self.key:
                self.place_cells(self.tr(letter) + [0] + list(cells), MARGIN, y, register=False)
                y += LINE_PITCH
            self._key_done = True

    def render(self, path):
        c = canvas.Canvas(path, pagesize=(PAGE_W*mm, PAGE_H*mm))
        self.draw(c)
        c.save()

    def draw(self, c, mode="swell"):
        """Draw this page onto a reportlab canvas and end the page.

        mode "swell": braille as round dots (swell paper, PIAF).
        mode "viewplus": braille as characters in a ViewPlus braille font (see app/formats.py),
                         so ViewPlus/APH software embosses real braille cells.
        mode "lines": graphics only, no braille (for importing into embosser graphics software).
        """
        self.finish_key()
        c.setFillGray(0); c.setStrokeGray(0)
        c.setLineCap(1); c.setLineJoin(1)
        tex_gray = float(__import__("os").environ.get("VP_TEXTURE_GRAY", "0.45"))
        for i, (pts, width, closed, fill, dash) in enumerate(self.strokes):
            # On ViewPlus, lighter means lower dots: keep textures below outlines (BANA: never overpower).
            g = tex_gray if (mode == "viewplus" and i in self.texture_idx) else 0
            c.setStrokeGray(g); c.setFillGray(g)
            c.setLineWidth(width*mm)
            c.setDash([d*mm for d in dash]) if dash else c.setDash([])
            p = c.beginPath()
            p.moveTo(pts[0][0]*mm, (PAGE_H-pts[0][1])*mm)
            for x, y in pts[1:]:
                p.lineTo(x*mm, (PAGE_H-y)*mm)
            if closed: p.close()
            c.drawPath(p, stroke=1, fill=1 if fill else 0)
        c.setDash([])
        c.setFillGray(0); c.setStrokeGray(0)
        if mode == "swell":
            for x, y in self.dots:
                c.circle(x*mm, (PAGE_H-y)*mm, DOT_DIAM/2*mm, stroke=0, fill=1)
        elif mode == "viewplus":
            from app import formats
            formats.draw_braille_font(c, self.runs)
        c.showPage()


def fit_transform(src_w, src_h, page, pad=6):
    """Map source-image coords into the drawing area, preserving aspect ratio."""
    aw = PAGE_W - 2*MARGIN - 2*pad
    ah = PAGE_H - page.top - MARGIN - 2*pad - LINE_PITCH*2   # room for a key
    s = min(aw/src_w, ah/src_h)
    ox = MARGIN + pad + (aw - src_w*s)/2
    oy = page.top + pad
    return lambda x, y: (ox + x*s, oy + y*s), s


def ellipse_pts(cx, cy, rx, ry, n=48):
    return [(cx + rx*math.cos(t), cy + ry*math.sin(t)) for t in np.linspace(0, 2*math.pi, n, endpoint=False)]


def trace_silhouette(img_path, min_frac=0.02, eps_frac=0.0012):
    """Automatic outline for line art / silhouettes: largest shapes -> smooth polygons."""
    g = cv2.imread(img_path, cv2.IMREAD_GRAYSCALE)
    _, b = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if b[0, 0] == 255 and b[-1, -1] == 255:   # background is light: invert
        b = 255 - b
    b = cv2.morphologyEx(b, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    b = cv2.GaussianBlur(b, (0, 0), 2.5); _, b = cv2.threshold(b, 127, 255, cv2.THRESH_BINARY)
    cs, _ = cv2.findContours(b, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    area = g.shape[0]*g.shape[1]
    out = []
    for c in cs:
        if cv2.contourArea(c) < min_frac*area: continue
        peri = cv2.arcLength(c, True)
        a = cv2.approxPolyDP(c, eps_frac*peri, True)[:, 0, :]
        out.append([tuple(map(float, p)) for p in a])
    return out, g.shape[1], g.shape[0]


def build(spec_path, out_path):
    spec = json.load(open(spec_path))
    page = Page(spec["title"])
    shapes = list(spec.get("shapes", []))
    if "trace" in spec:
        polys, W, H = trace_silhouette(spec["trace"])
        shapes = [{"type": "polygon", "pts": p, "width": 1.6} for p in polys] + shapes
    else:
        W, H = spec["source_size"]
    T, s = fit_transform(W, H, page)
    for sh in shapes:
        w = sh.get("width", 1.4)
        if sh["type"] == "ellipse":
            cx, cy = T(*sh["c"]); pts = ellipse_pts(cx, cy, sh["r"][0]*s, sh["r"][1]*s)
            page.add(pts, w, closed=True, fill=sh.get("fill", False))
        else:
            pts = [T(x, y) for x, y in sh["pts"]]
            page.add(pts, w, closed=sh["type"] == "polygon", fill=sh.get("fill", False), dash=sh.get("dash"))
    for lb in spec.get("fixed", []):        # tick marks, axis text: exact spots
        x, y = T(*lb["at"])
        cells = to_braille(lb["text"]); w, h = braille_size(cells)
        if lb.get("align") == "right": x -= w
        if lb.get("align") == "center": x -= w/2
        page.place_text(lb["text"], x, y - h/2)
    for lb in spec.get("labels", []):
        page.label(lb["text"], *T(*lb["at"]))
    page.render(out_path)
    return page


if __name__ == "__main__":
    p = build(sys.argv[1], sys.argv[2])
    print(f"{sys.argv[2]}: {len(p.strokes)} strokes, {len(p.dots)} braille dots, key: {p.key}, QA: {p.qa()}")
