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

# Page size in mm: US Letter unless TACTILE_PAGE_MM says otherwise. An order on other paper (11.5 x 11 braille
# paper, A4) is laid out in a separate process with TACTILE_PAGE_MM set (app/convert.py _build_on_paper).
PAGE_W, PAGE_H = (float(v) for v in __import__("os").environ.get("TACTILE_PAGE_MM", "215.9x279.4").split("x"))
MARGIN_FOR_CELLS = 12.7
# braille cells on one line between the margins: 30 on letter paper, 40 on 11-inch-wide braille paper
LINE_CELLS = int((PAGE_W - 2 * MARGIN_FOR_CELLS) // 6.2)
MARGIN = 12.7
# Library of Congress / BANA braille geometry (mm)
DOT_PITCH = 2.34      # dot-to-dot within a cell
CELL_PITCH = 6.22     # cell-to-cell
LINE_PITCH = 10.16    # line-to-line
DOT_DIAM = 1.45 * 0.80  # reduced 20% because swell paper spreads dots
CLEAR = 3.2           # min clearance between braille and lines (~1/8 in)
ORIENT_INSET = 6.5    # orientation triangle: corner this far from the paper edges (inside printer margins)
ORIENT_LEG = 9.0      # and legs this long
# BANA Guidelines and Standards for Tactile Graphics, 2022
NEAR_GAPS = (4.6, 5.3, 6.0, 7.0)       # label beside its component: 3-6 mm (3.4.3.12); 4.6 is the closest
                                       # our 3.2 mm braille-to-ink clearance allows next to a 1.5 mm line
LEAD_PREFERRED = (20, 24, 28, 33, 37)  # lead lines 3/4 to 1 1/2 inch (3.4.3.5)
LEAD_OTHER = (14, 17, 44, 52, 60)      # shorter or longer only when the preferred lengths don't fit
LEAD_FAR = (70, 80)                    # long lead lines: still better than a letter key for a whole word
LEADER_W = 0.7                         # lead lines are the least significant lines (3.4.3.5)
LETTER_DOTS = {c: m for c, m in zip("abcdefghijklmnopqrstuvwxyz",
                                    [1, 3, 9, 25, 17, 11, 27, 19, 10, 26, 5, 7, 13, 29, 21, 15, 31, 23, 14, 30,
                                     37, 39, 58, 45, 61, 53])}
NUM_IND = 60          # dots 3456


def key_cells(sym):
    """Cells for a key symbol: plain letters (no grade 1 indicator, BANA 5.8.1.3) or # + digits."""
    if sym.startswith("#"):
        return [NUM_IND] + [LETTER_DOTS["jabcdefghi"[int(d)]] for d in sym[1:]]
    return [LETTER_DOTS[c] for c in sym]


def _key_ok(sym, used):
    """BANA 5.8.1.2: one letter must use dot 3 or 6; avoid aa, ac, cc, ca (top-row only)."""
    return (len(sym) == 2 and sym not in used and sym not in ("aa", "ac", "cc", "ca")
            and any(LETTER_DOTS[c] & 0b100100 for c in sym))


def make_key(name, used):
    """A 2-letter key that starts with the item's first letter (BANA 5.8.1.1, 7.3.9); a numeric key if
    the item has no English letters."""
    import re, unicodedata
    plain = unicodedata.normalize("NFKD", name.lower())
    words = re.findall(r"[a-z]+", "".join(ch for ch in plain if not unicodedata.combining(ch)))
    if words:
        first, rest = words[0][0], "".join(words)[1:]
        if len(words) == 1 and len(words[0]) == 2 and words[0] not in used and words[0] not in ("aa", "ac", "cc", "ca"):
            return words[0]                    # a two-letter name keys as itself (e.g. "ny")
        cands = []
        if len(words) > 1:
            cands.append(first + words[1][0])
        cands += [first + c for c in rest]
        cands += [first + c for c in "lmnoprstuvwxyzkq"]
        cands += [a + b for a in "".join(words) for b in "lmnoprstuvwxyz"]
        for c in cands:
            if _key_ok(c, used):
                return c
    # No letters (a number, a symbol): a letter key, never a number standing in for another number
    for c in (a + b for a in "abcdefghijklmnopqrstuvwxyz" for b in "abcdefghijklmnopqrstuvwxyz"):
        if c not in used and _key_ok(c, used):
            return c
    n = 1
    while f"#{n}" in used:
        n += 1
    return f"#{n}"


def _key_sort(sym):
    return (1, int(sym[1:])) if sym.startswith("#") else (0, sym)


POINT_SIZE = {"small": 4.0, "large": 6.0}   # BANA 3.4.3.11: 1/4 inch when several symbols must be told apart


def draw_point(page, cx, cy, symbol, size, halo=True):
    """A point symbol (BANA 3.1.3) centred on (cx, cy): filled_circle, open_circle, square, triangle.
    halo: blank 3 mm around it, cutting any line it sits on (BANA 6.6.2.2, 6.11.1.4)."""
    r = size / 2
    if halo:
        page.add(ellipse_pts(cx, cy, r + 3.0, r + 3.0, 32), -1.0, closed=True, fill=True)
    if symbol == "open_circle":
        page.add(ellipse_pts(cx, cy, r - 0.5, r - 0.5, 32), 1.0, closed=True)
    elif symbol == "square":
        page.add([(cx-r*0.9, cy-r*0.9), (cx+r*0.9, cy-r*0.9), (cx+r*0.9, cy+r*0.9), (cx-r*0.9, cy+r*0.9)],
                 0.6, closed=True, fill=True)
    elif symbol == "triangle":
        page.add([(cx, cy-r*1.05), (cx+r*1.05, cy+r*0.75), (cx-r*1.05, cy+r*0.75)], 0.6, closed=True, fill=True)
    else:
        page.add(ellipse_pts(cx, cy, r, r, 32), 0.6, closed=True, fill=True)
    # keep labels and lines 3 mm away (the registered outline already carries the braille clearance)
    cv2.circle(page.grid, (int(cx*page.RES), int(cy*page.RES)), int(r*page.RES), 255, -1)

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

def wrap_cells(cells, max_cells=None):
    """Braille cells word-wrapped into lines of at most max_cells (default: a full line on this paper). A word longer than a whole line (a web
    address, a long formula) is divided across lines, so nothing runs past the margin."""
    max_cells = max_cells or LINE_CELLS
    words, cur = [], []
    for m in list(cells) + [0]:
        if m == 0:
            if cur:
                words.append(cur); cur = []
        else:
            cur.append(m)
    lines, line = [], []
    for w in words:
        while len(w) > max_cells:                    # too long for any line: fill this one and carry on
            room = max_cells - (len(line) + 1 if line else 0)
            if room < 4:
                lines.append(line); line = []
                room = max_cells
            line = (line + [0] if line else []) + w[:room]
            w = w[room:]
            lines.append(line); line = []
        if not w:
            continue
        if line and len(line) + 1 + len(w) > max_cells:
            lines.append(line); line = []
        line = line + [0] + w if line else list(w)
    if line:
        lines.append(line)
    return lines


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
        self.key = []        # (key symbol, explanation cells): alphabetic/numeric key
        self.lkey = []       # (width, dash, explanation cells): line styles
        self.pkey = []       # (symbol, size, explanation cells): point symbols
        self.key_title = None  # cells for "Key:" (with transcriber's note indicators where the code has them)
        self.key_close = None  # closing transcriber's note indicator, after the last key entry
        self.key_y = None      # where the key goes when placed before the graphic
        self.keygen = None     # name -> key symbol (set by the layout; BANA 5.8 two-letter keys)
        self.leaders = set()
        self.grid = np.zeros((int(PAGE_H*self.RES), int(PAGE_W*self.RES)), np.uint8)
        self.bgrid = np.zeros_like(self.grid)     # braille only (for the last-resort placement over lines)
        self.lgrid = np.zeros_like(self.grid)     # lead lines only: two lead lines never cross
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
        if width < 0:                      # an eraser: white fill, not ink
            return
        p = self._px(pts)
        if fill:
            cv2.fillPoly(self.grid, [p], 255)
        cv2.polylines(self.grid, [p], closed, 255, max(1, int(width*self.RES)))

    def place_lines(self, text, x, y, max_cells=None):
        """Word-wrapped braille paragraph; returns the y below it."""
        for line in wrap_cells(self._cells(text), max_cells):
            self.place_cells(line, x, y); y += LINE_PITCH
        return y

    def place_cells(self, cells, x, y, register=True):
        self.runs.append((x, y, list(cells)))
        for i, m in enumerate(cells):
            self.dots += cell_dots(m, x + i*CELL_PITCH, y)
        w, h = braille_size(cells)
        if register:
            cv2.rectangle(self.grid, (int((x-1)*self.RES), int((y-1)*self.RES)),
                          (int((x+w+1)*self.RES), int((y+h+1)*self.RES)), 255, -1)
            cv2.rectangle(self.bgrid, (int((x-1)*self.RES), int((y-1)*self.RES)),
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
            cv2.rectangle(self.bgrid, (x0, y0), (int((x+w+1)*self.RES), int((y+h+1)*self.RES)), 255, -1)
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

    @staticmethod
    def _extent(w, h, dx, dy):
        """Half-size of a w x h box along direction (dx, dy)."""
        return abs(dx) * w / 2 + abs(dy) * h / 2

    prefer = None      # angle (degrees, y down: 90 = below) to try first for the next label
    cross_ok = True    # whole-word lead lines may cross drawn lines (pictures, maps), not geometry or graphs

    def _angles(self, step):
        a = list(range(0, 360, step))
        if self.prefer is None:
            return a
        return sorted(a, key=lambda x: min(abs(x - self.prefer), 360 - abs(x - self.prefer)))

    @staticmethod
    def _is_block(cells):
        return bool(cells) and isinstance(cells[0], (list, tuple))

    def _dims(self, cells):
        """Size of one braille line, or of a block of lines (a label wrapped onto two lines)."""
        if self._is_block(cells):
            return max(braille_size(l)[0] for l in cells), (len(cells) - 1) * LINE_PITCH + 2 * DOT_PITCH
        return braille_size(cells)

    def _put(self, cells, x, y):
        if not self._is_block(cells):
            return self.place_text(cells, x, y)
        for i, l in enumerate(cells):
            self.place_text(l, x, y + i * LINE_PITCH)
        w, h = self._dims(cells)
        r = (int((x-1)*self.RES), int((y-1)*self.RES)), (int((x+w+1)*self.RES), int((y+h+1)*self.RES))
        cv2.rectangle(self.grid, *r, 255, -1); cv2.rectangle(self.bgrid, *r, 255, -1)   # no line between the rows
        return w, h

    @staticmethod
    def _two_lines(cells):
        """A label of two or more words broken onto two balanced lines, or None for a single word."""
        if 0 not in cells:
            return None
        best = None
        for i, m in enumerate(cells):
            if m == 0:
                a, b = list(cells[:i]), list(cells[i+1:])
                if a and b and (best is None or max(len(a), len(b)) < max(len(best[0]), len(best[1]))):
                    best = (a, b)
        return best

    def _try_near(self, cells, ax, ay, gaps):
        """Label right beside its component, no lead line (BANA 3.4.3.12: 3 to 6 mm away)."""
        w, h = self._dims(cells)
        for gap in gaps:
            for ang in self._angles(15):
                dx, dy = math.cos(math.radians(ang)), math.sin(math.radians(ang))
                e = self._extent(w, h, dx, dy) + gap
                x, y = ax + dx*e - w/2, ay + dy*e - h/2
                if self.box_clear(x, y, w, h):
                    self._put(cells, x, y)
                    return True
        return False

    def _try_leader(self, cells, ax, ay, lengths, allow_cross=False, cross_leaders=False):
        """Label further out, joined by a straight lead line that touches the component and stops
        3 mm short of the braille (BANA 3.4.3.5, 3.4.3.6)."""
        w, h = self._dims(cells)
        for L in lengths:
            for ang in self._angles(10):
                dx, dy = math.cos(math.radians(ang)), math.sin(math.radians(ang))
                e = self._extent(w, h, dx, dy)
                cx, cy = ax + dx*(L + 3 + e), ay + dy*(L + 3 + e)
                x, y = cx - w/2, cy - h/2
                if not self.box_clear(x, y, w, h):
                    continue
                ex, ey = min(max(ax, x), x+w), min(max(ay, y), y+h)       # box edge nearest the anchor
                vx, vy = ax-ex, ay-ey
                D = math.hypot(vx, vy)
                if D < CLEAR + 4:
                    continue
                sx, sy = ex + vx/D*CLEAR, ey + vy/D*CLEAR
                if not allow_cross and self._segment_hits((sx, sy), (ax, ay), ignore=(ax, ay)):
                    continue
                if not cross_leaders and self._segment_hits((sx, sy), (ax, ay), ignore=(ax, ay), grid=self.lgrid):
                    continue                     # crossing another lead line is never readable
                self._put(cells, x, y)
                self.add([(sx, sy), (ax, ay)], width=LEADER_W)
                cv2.line(self.lgrid, tuple(self._px([(sx, sy)])[0]), tuple(self._px([(ax, ay)])[0]), 255,
                         max(1, int(1.0*self.RES)))
                self.leaders.add(len(self.strokes)-1)
                return True
        return False

    def label(self, text, ax, ay, leader=True, name=None):
        """Place a braille label for the component at (ax, ay). Order of preference (BANA 5.10.2, 2.17):
        the full label beside it; the full label on a lead line; a 2-letter key beside it; a key on a lead
        line. Returns True when the full label was placed, False when it was keyed."""
        cells = self._cells(text)
        w, h = braille_size(cells)
        if self.box_clear(ax - w/2, ay - h/2, w, h):
            # anchored in open space (a sign between two diagrams, a name inside a region): right on its spot
            self.place_text(cells, ax - w/2, ay - h/2)
            return True
        if self._try_near(cells, ax, ay, NEAR_GAPS):
            return True
        if leader and (self._try_leader(cells, ax, ay, LEAD_PREFERRED) or
                       self._try_leader(cells, ax, ay, LEAD_OTHER)):
            return True
        # Before a letter key, try harder to keep the words (graders mark keys down when words would fit):
        # a label of several words on two short lines, then longer lead lines.
        two = self._two_lines(cells)
        if two and (self._try_near(two, ax, ay, NEAR_GAPS) or
                    (leader and self._try_leader(two, ax, ay, LEAD_PREFERRED + LEAD_OTHER))):
            self.wrapped = getattr(self, "wrapped", 0) + 1
            return True
        if leader and self.cross_ok and self._try_leader(cells, ax, ay, LEAD_PREFERRED + LEAD_OTHER, allow_cross=True):
            # BANA's own examples run lead lines across petals and textures to keep a whole-word label
            # (Example 3-1); that is better than a 2-letter key. Lead lines still never cross each other.
            self.crossed = getattr(self, "crossed", 0) + 1
            return True
        if two and leader and self.cross_ok and self._try_leader(two, ax, ay, LEAD_PREFERRED + LEAD_OTHER, allow_cross=True):
            self.crossed = getattr(self, "crossed", 0) + 1
            self.wrapped = getattr(self, "wrapped", 0) + 1
            return True
        if not self._is_block(cells) and len(cells) <= 3:
            # A label as short as a key symbol ("G", "x", "12"): keying it gains nothing and costs a trip to
            # the key, so it goes wherever a key symbol would go, written as itself.
            # Only clean spots: a short label on a lead line across other lines reads as one more line.
            if (self._try_near(cells, ax, ay, NEAR_GAPS + (8.0, 10.0)) or
                    self._try_leader(cells, ax, ay, LEAD_PREFERRED + LEAD_OTHER)):
                return True
        sym, kcells = self.key_symbol(name, cells)
        entry = (sym, cells)
        placed = self._try_near(kcells, ax, ay, NEAR_GAPS + (8.0, 10.0)) or \
            self._try_leader(kcells, ax, ay, LEAD_PREFERRED + LEAD_OTHER)
        if not placed and self._try_leader(kcells, ax, ay, LEAD_PREFERRED + LEAD_OTHER + (75, 90), allow_cross=True):
            placed = True
            self.crossed = getattr(self, "crossed", 0) + 1
        if placed:
            if entry not in self.key:
                self.key.append(entry)
            return False
        if self._try_over_lines(kcells, ax, ay):
            if entry not in self.key:
                self.key.append(entry)
            self.over_lines = getattr(self, "over_lines", 0) + 1
            return False
        if self._try_leader(kcells, ax, ay, LEAD_PREFERRED + LEAD_OTHER + (75, 90), allow_cross=True,
                            cross_leaders=True):          # very crowded: better a crossing than a lost label
            if entry not in self.key:
                self.key.append(entry)
            self.over_lines = getattr(self, "over_lines", 0) + 1
            return False
        raise RuntimeError("no room for a label - needs human review")

    def _try_over_lines(self, cells, ax, ay):
        """Last resort, so nothing is lost: put the key right on its spot even over lines (BANA 8.5.10 lets a
        label cross a line when necessary), cutting a blank break under it (2.11)."""
        w, h = braille_size(cells)
        x0, y0, x1, y1 = self.bounds or (MARGIN, self.top, PAGE_W-MARGIN, PAGE_H-MARGIN)
        m = 2.0
        for dist in (0, 3, 6, 9, 12, 16, 20):
            for ang in range(0, 360, 30 if dist else 360):
                x = ax + dist*math.cos(math.radians(ang)) - w/2
                y = ay + dist*math.sin(math.radians(ang)) - h/2
                if x < x0 or y < y0 or x+w > x1 or y+h > y1:
                    continue
                c = int((m + 1.5)*self.RES)
                if self.bgrid[max(int(y*self.RES)-c, 0):int((y+h)*self.RES)+c,
                              max(int(x*self.RES)-c, 0):int((x+w)*self.RES)+c].any():
                    continue
                b = CLEAR + DOT_DIAM/2 + 0.3        # the break keeps the full 1/8 inch clearance
                self.add([(x-b, y-b), (x+w+b, y-b), (x+w+b, y+h+b), (x-b, y+h+b)], -1.0, closed=True, fill=True)
                self.place_text(cells, x, y)
                return True
        return False

    def key_symbol(self, name, cells):
        """BANA 5.8: a 2-letter key (same item, same key), or a numeric key for text with no letters."""
        for sym, expl in self.key:
            if expl == cells:
                return sym, key_cells(sym)
        used = {sym for sym, _ in self.key}
        sym = (self.keygen or make_key)(name or "", used)
        return sym, key_cells(sym)

    def _segment_hits(self, a, b, ignore=None, grid=None):
        grid = self.grid if grid is None else grid
        tmp = np.zeros_like(self.grid)
        cv2.line(tmp, tuple(self._px([a])[0]), tuple(self._px([b])[0]), 255, int(2*2.6*self.RES))
        if ignore is not None:   # the leader is allowed to arrive at its own target
            cv2.circle(tmp, tuple(self._px([ignore])[0]), int(3.5*self.RES), 0, -1)
        return bool((tmp & grid).any())

    def qa(self):
        """Distance (mm) from every braille dot edge to the nearest drawn line edge."""
        R = 10
        g = np.zeros((int(PAGE_H*R), int(PAGE_W*R)), np.uint8)
        for i, (pts, width, closed, fill, dash) in enumerate(self.strokes):
            if i in self.leaders: continue   # a label's own leader is meant to sit close
            p = (np.array(pts)*R).astype(np.int32)
            if width < 0:                    # a blank break cut into the lines drawn before it
                cv2.fillPoly(g, [p], 0); continue
            if fill: cv2.fillPoly(g, [p], 255)
            cv2.polylines(g, [p], closed, 255, max(1, int(width*R)))
        dist = cv2.distanceTransform(255-g, cv2.DIST_L2, 5) / R
        d = [dist[int(y*R), int(x*R)] - DOT_DIAM/2 for x, y in self.dots
             if 0 <= int(y*R) < g.shape[0] and 0 <= int(x*R) < g.shape[1]]
        inside = all(MARGIN-1 <= x <= PAGE_W-MARGIN+1 and MARGIN-1 <= y <= PAGE_H-MARGIN+1 for x, y in self.dots)
        return {"min_clearance_mm": round(float(min(d)), 2) if d and self.strokes else None,
                "dots_within_margins": inside,
                "min_line_width_mm": min((w for _, w, *_ in self.strokes if w > 0), default=None)}

    # ---------- output ----------
    def key_lines_needed(self):
        return len(self.key)

    def key_height(self):
        if not (self.key or self.tkey or self.lkey or self.pkey):
            return 0
        return (LINE_PITCH * (1 if self.key_title else 0) + 2 * LINE_PITCH * len(self.tkey)
                + LINE_PITCH * (len(self.lkey) + len(self.pkey) + len(self.key)))

    def finish_key(self):
        """Write the key once, in BANA order (5.7.1, 5.8.4): "Key:", area textures (1 x 1/2 inch sample),
        line styles (1 inch sample), point symbols, then the letter key in alphabetical order. Samples
        start in cell 1 and explanations in cell 6 (5.9, 5.14.6); key symbols are followed by one blank
        cell (5.8.4.5)."""
        if (self.key or self.tkey or self.lkey or self.pkey) and not getattr(self, "_key_done", False):
            from engine import textures
            y = self.key_y if self.key_y is not None else (
                self.top if self.key_at_top else PAGE_H - MARGIN - self.key_height())
            if self.key_title:
                self.place_cells(list(self.key_title), MARGIN, y, register=False)
                y += LINE_PITCH
            last = None
            for name, cells in self.tkey:
                textures.swatch(self, MARGIN, y, name)
                self.place_cells(list(cells), MARGIN + 5 * CELL_PITCH, y + 1.5, register=False)
                last = (MARGIN + 5 * CELL_PITCH, y + 1.5, cells)
                y += 2 * LINE_PITCH
            for width, dash, cells in self.lkey:
                ly = y + DOT_PITCH
                self.add([(MARGIN, ly), (MARGIN + 25.4, ly)], width, dash=dash)
                self.place_cells(list(cells), MARGIN + 5 * CELL_PITCH, y, register=False)
                last = (MARGIN + 5 * CELL_PITCH, y, cells)
                y += LINE_PITCH
            for symbol, size, cells in self.pkey:
                draw_point(self, MARGIN + 1.5 * CELL_PITCH + DOT_PITCH / 2, y + DOT_PITCH, symbol, size,
                           halo=False)
                self.place_cells(list(cells), MARGIN + 5 * CELL_PITCH, y, register=False)
                last = (MARGIN + 5 * CELL_PITCH, y, cells)
                y += LINE_PITCH
            for sym, cells in sorted(self.key, key=lambda e: _key_sort(e[0])):
                kc = key_cells(sym)
                self.place_cells(kc + [0] + list(cells), MARGIN, y, register=False)
                last = (MARGIN, y, kc + [0] + list(cells))
                y += LINE_PITCH
            if self.key_close and last:
                x, ly, cells = last
                self.place_cells(list(self.key_close), x + (len(cells) + 0) * CELL_PITCH, ly, register=False)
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
        # Orientation cue on every page (BANA 2.23): a raised right triangle filling the top right corner, so
        # the reader feels which way is up, as with a cut-off corner, with nothing to cut. It sits in the
        # margin, at least 5 mm from any braille or drawing.
        x1, y0, leg = PAGE_W - ORIENT_INSET, ORIENT_INSET, ORIENT_LEG
        tri = c.beginPath()
        tri.moveTo(x1*mm, (PAGE_H-y0)*mm); tri.lineTo((x1-leg)*mm, (PAGE_H-y0)*mm)
        tri.lineTo(x1*mm, (PAGE_H-y0-leg)*mm); tri.close()
        c.setLineWidth(0.8*mm); c.setDash([])
        c.drawPath(tri, stroke=1, fill=1)
        tex_gray = float(__import__("os").environ.get("VP_TEXTURE_GRAY", "0.45"))
        for i, (pts, width, closed, fill, dash) in enumerate(self.strokes):
            # On ViewPlus, lighter means lower dots: keep textures below outlines (BANA: never overpower).
            g = tex_gray if (mode == "viewplus" and i in self.texture_idx) else 0
            if width < 0:                         # eraser: blank space around a point symbol
                c.setFillGray(1); c.setDash([])
                p = c.beginPath()
                p.moveTo(pts[0][0]*mm, (PAGE_H-pts[0][1])*mm)
                for x, y in pts[1:]:
                    p.lineTo(x*mm, (PAGE_H-y)*mm)
                p.close()
                c.drawPath(p, stroke=0, fill=1)
                continue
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
