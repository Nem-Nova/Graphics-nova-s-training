"""Trace outlines from the picture's own ink.

The AI says roughly where an outline runs (a coastline, a body, an organ, a petal). These functions find the real
edge in the picture and follow it, so the tactile outline has the printed shape rather than the AI's sketch of it.

Three ways, tried in order for a closed outline:
  1. colour region - the area inside the AI's outline is one colour (land on a map, a shaded organ): grow that
     colour from inside, bridging thin printed lines, and take the region's outer edge.
  2. line-art region - the outline is a printed line around white space: take the enclosed white areas that lie
     mostly inside the AI's outline, together with their border lines.
  3. edge snapping - for open lines (rivers, borders, a stem) and anything the first two can't explain: move each
     point of the AI's line sideways onto the nearest printed edge, keeping the line continuous.
Every result is checked against the AI's outline (overlap, size); if it disagrees, the AI's outline is kept.
"""
import math
import cv2
import numpy as np


class Tracer:
    def __init__(self, image_path: str):
        self.path = image_path
        bgr = cv2.imread(image_path, cv2.IMREAD_COLOR)
        self.h, self.w = bgr.shape[:2]
        self.diag = math.hypot(self.w, self.h)
        g = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        self.lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
        self.ink = cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 15)
        # colour edges (a coast between cream land and blue sea has no black line)
        blur = cv2.GaussianBlur(self.lab, (0, 0), 1.2)
        gx = np.zeros(g.shape, np.float32)
        for c in range(3):
            dx = cv2.Sobel(blur[:, :, c], cv2.CV_32F, 1, 0)
            dy = cv2.Sobel(blur[:, :, c], cv2.CV_32F, 0, 1)
            gx = np.maximum(gx, np.hypot(dx, dy))
        thr = max(40.0, float(np.percentile(gx, 92)))
        cedge = (gx > thr).astype(np.uint8) * 255
        self.edges = cv2.bitwise_or(self.ink, cedge)
        # how close each pixel is to an edge, for snapping
        dist = cv2.distanceTransform(255 - self.edges, cv2.DIST_L2, 3)
        self.attract = np.exp(-(dist ** 2) / (2 * 1.5 ** 2)).astype(np.float32)

    # ------------------------------------------------------------------ helpers
    def _mask(self, pts):
        m = np.zeros((self.h, self.w), np.uint8)
        cv2.fillPoly(m, [np.round(pts).astype(np.int32)], 255)
        return m

    @staticmethod
    def _iou(a, b):
        i = np.count_nonzero(a & b)
        u = np.count_nonzero(a | b)
        return i / u if u else 0.0

    def _outer(self, mask):
        cs, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if not cs:
            return None
        c = max(cs, key=cv2.contourArea)
        return c.reshape(-1, 2).astype(float)

    def _accept(self, region, ai_mask):
        a, b = np.count_nonzero(region), np.count_nonzero(ai_mask)
        if not a or not b:
            return False
        return 0.7 <= a / b <= 1.6 and self._iou(region > 0, ai_mask > 0) >= 0.6

    @staticmethod
    def _fill_holes(m):
        cs, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        out = np.zeros_like(m)
        cv2.drawContours(out, cs, -1, 255, -1)
        return out

    # ------------------------------------------------------------------ closed outlines
    def colour_region(self, pts, ai_mask):
        inner = cv2.erode(ai_mask, np.ones((5, 5), np.uint8), iterations=2)
        sel = (inner > 0) & (self.ink == 0)
        if np.count_nonzero(sel) < 200:
            return None
        ref = np.median(self.lab[sel], axis=0)
        d = np.linalg.norm(self.lab - ref, axis=2)
        inside_d = d[sel]
        if np.percentile(inside_d, 70) > 14:      # the inside is not one colour
            return None
        similar = (d < 16).astype(np.uint8) * 255
        # bridge thin printed lines (state borders, rivers, labels) inside the colour
        similar = cv2.morphologyEx(similar, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8), iterations=1)
        n, lab, stats, _ = cv2.connectedComponentsWithStats(similar, 4)
        best, best_ov = 0, 0
        for k in range(1, n):
            ov = np.count_nonzero((lab == k) & (inner > 0))
            if ov > best_ov:
                best, best_ov = k, ov
        if not best:
            return None
        region = self._fill_holes(((lab == best) * 255).astype(np.uint8))
        return region if self._accept(region, ai_mask) else None

    def outside_region(self, pts, ai_mask):
        """A shape on a plain background (land on a sea, an organ on white paper): grow the background colour
        found just outside the AI's outline, and take what it doesn't reach."""
        k = max(5, int(0.012 * self.diag))
        ring = cv2.dilate(ai_mask, np.ones((k, k), np.uint8), iterations=2) & ~cv2.dilate(ai_mask, np.ones((k, k), np.uint8))
        sel = (ring > 0) & (self.ink == 0)
        if np.count_nonzero(sel) < 200:
            return None
        ref = np.median(self.lab[sel], axis=0)
        d = np.linalg.norm(self.lab - ref, axis=2)
        if np.percentile(d[sel], 75) > 10:          # the surroundings are not one plain colour
            return None
        bg = ((d < 12) & (self.ink == 0)).astype(np.uint8) * 255
        n, lab, stats, _ = cv2.connectedComponentsWithStats(bg, 4)
        ids = np.unique(lab[sel & (bg > 0)])
        sea = np.isin(lab, ids[ids > 0])
        fg = (~sea).astype(np.uint8) * 255
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        n, lab, stats, _ = cv2.connectedComponentsWithStats(fg, 8)
        best, best_ov = 0, 0
        for c in range(1, n):
            ov = np.count_nonzero((lab == c) & (ai_mask > 0))
            if ov > best_ov:
                best, best_ov = c, ov
        if not best:
            return None
        region = self._fill_holes(((lab == best) * 255).astype(np.uint8))
        return region if self._accept(region, ai_mask) else None

    def lineart_region(self, pts, ai_mask):
        wall = cv2.morphologyEx(self.edges, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=2)
        free = (wall == 0).astype(np.uint8) * 255
        n, lab, stats, _ = cv2.connectedComponentsWithStats(free, 4)
        keep = np.zeros((self.h, self.w), np.uint8)
        for k in range(1, n):
            area = stats[k, cv2.CC_STAT_AREA]
            if area < 20:
                continue
            x, y, w, h = stats[k, :4]
            comp = lab[y:y+h, x:x+w] == k
            inside = np.count_nonzero(comp & (ai_mask[y:y+h, x:x+w] > 0)) / area
            if inside >= 0.6:
                keep[y:y+h, x:x+w][comp] = 255
        if not keep.any():
            return None
        # take the printed border lines with the enclosed areas, so the outline runs along the ink
        grown = cv2.dilate(keep, np.ones((5, 5), np.uint8), iterations=1)
        region = cv2.morphologyEx(grown, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8), iterations=2)
        region = self._fill_holes(region)
        return region if self._accept(region, ai_mask) and self._iou(region > 0, ai_mask > 0) >= 0.75 else None

    # ------------------------------------------------------------------ snapping (open or closed)
    def snap(self, pts, closed, band=None, step=3.0):
        """Move the AI's line sideways onto the printed edges (dynamic programming along the line)."""
        pts = np.asarray(pts, float)
        band = int(band or max(8, 0.025 * self.diag))
        if closed:
            pts = np.vstack([pts, pts[:1]])
        seg = np.diff(pts, axis=0)
        L = np.hypot(seg[:, 0], seg[:, 1])
        total = L.sum()
        if total < 20:
            return None
        n = min(max(int(total / step), 4), 2500)   # cap: memory grows with samples x band; very long lines are coarser
        s = np.linspace(0, total, n)
        cum = np.concatenate([[0], np.cumsum(L)])
        idx = np.clip(np.searchsorted(cum, s, side="right") - 1, 0, len(L) - 1)
        t = (s - cum[idx]) / np.maximum(L[idx], 1e-9)
        P = pts[idx] + seg[idx] * t[:, None]
        # normals, smoothed so they don't flip at sharp AI corners
        tang = np.gradient(P, axis=0)
        k = np.ones(9) / 9
        tang = np.stack([np.convolve(tang[:, 0], k, "same"), np.convolve(tang[:, 1], k, "same")], 1)
        tang /= np.maximum(np.linalg.norm(tang, axis=1, keepdims=True), 1e-9)
        nrm = np.stack([-tang[:, 1], tang[:, 0]], 1)
        offs = np.arange(-band, band + 1)
        X = P[:, None, 0] + nrm[:, None, 0] * offs[None]
        Y = P[:, None, 1] + nrm[:, None, 1] * offs[None]
        xi = np.clip(np.round(X).astype(int), 0, self.w - 1)
        yi = np.clip(np.round(Y).astype(int), 0, self.h - 1)
        unary = -self.attract[yi, xi] + 0.15 * np.abs(offs)[None] / band
        K = len(offs)
        cost = unary[0].copy()
        back = np.zeros((n, K), np.int32)
        maxj = 2                                     # sideways move per step (keeps the line continuous)
        for i in range(1, n):
            best = np.full(K, np.inf)
            arg = np.zeros(K, np.int32)
            for dj in range(-maxj, maxj + 1):
                shifted = np.full(K, np.inf)
                if dj >= 0:
                    shifted[dj:] = cost[:K - dj] + 0.05 * abs(dj)
                else:
                    shifted[:dj] = cost[-dj:] + 0.05 * abs(dj)
                better = shifted < best
                best[better] = shifted[better]
                arg[better] = (np.arange(K) - dj)[better]
            cost = best + unary[i]
            back[i] = arg
        j = int(np.argmin(cost))
        path = np.zeros(n, np.int32)
        for i in range(n - 1, -1, -1):
            path[i] = j
            j = back[i, j]
        on_edge = self.attract[yi[np.arange(n), path], xi[np.arange(n), path]] > 0.5
        if on_edge.mean() < 0.8:                     # no clear printed edge along most of it: keep the AI's line
            return None
        out = P + nrm * offs[path][:, None]
        # a line that zigzags between nearby edges (a busy painting, merged map bands) is not a traced outline
        ai_len = np.hypot(*np.diff(P, axis=0).T).sum()
        new_len = np.hypot(*np.diff(out, axis=0).T).sum()
        if new_len > 1.35 * ai_len:
            return None
        if np.abs(np.diff(offs[path])).mean() > 0.6:
            return None
        if np.percentile(np.abs(offs[path]), 95) > 0.015 * self.diag:
            return None                                  # pulled far off the AI's line: caught on something else
        if closed:
            out = out[:-1]
        return out

    # ------------------------------------------------------------------ public
    # ------------------------------------------------------------------ best printed region for a rough outline
    def _variants(self):
        """The picture prepared a few ways: as printed, softened, and with thin lines and lettering painted out."""
        if not hasattr(self, "_vars"):
            bgr = cv2.imread(self.path, cv2.IMREAD_COLOR)
            thick = cv2.morphologyEx(self.ink, cv2.MORPH_OPEN, np.ones((4, 4), np.uint8))
            thin = cv2.dilate(cv2.subtract(self.ink, thick), np.ones((3, 3), np.uint8))
            painted = cv2.inpaint(bgr, thin, 3, cv2.INPAINT_TELEA)
            # long straight thin lines (lead lines to labels, grid lines, frames) painted out, curves kept
            straight = np.zeros_like(self.ink)
            segs = cv2.HoughLinesP(cv2.subtract(self.ink, thick), 1, np.pi / 360, 40,
                                   minLineLength=int(0.04 * self.diag), maxLineGap=3)
            for seg in (segs.reshape(-1, 4) if segs is not None else []):
                x1, y1, x2, y2 = (int(v) for v in seg)
                cv2.line(straight, (x1, y1), (x2, y2), 255, 3)
            unlined = cv2.inpaint(bgr, straight, 3, cv2.INPAINT_TELEA)
            self._vars = [("raw", cv2.GaussianBlur(bgr, (3, 3), 0)), ("unlined", cv2.GaussianBlur(unlined, (3, 3), 0)),
                          ("painted", painted), ("median", cv2.medianBlur(painted, 5))]
        return self._vars

    def _inside_point(self, mask):
        d = cv2.distanceTransform(((mask > 0) & (self.ink == 0)).astype(np.uint8), cv2.DIST_L2, 3)
        y, x = np.unravel_index(np.argmax(d), d.shape)
        return (x, y) if d[y, x] >= 2 else None

    def best_region(self, rough, seed=None, frame=None):
        """The printed region that best matches the AI's rough outline: floods from inside (one colour area),
        the background flooded from outside (a shape on a sea or plain paper), and enclosed line-art areas, each
        tried a few ways. The winner must agree with the rough outline; otherwise None."""
        ai = self._mask(np.asarray(rough, float))
        n_ai = np.count_nonzero(ai)
        if n_ai < 300:
            return None, 0.0
        cands = []
        seeds = [tuple(map(int, seed))] if seed is not None and ai[int(seed[1]) % self.h, int(seed[0]) % self.w] else []
        ip = self._inside_point(ai)
        if ip:
            seeds.append(ip)
        for name, img in self._variants():
            for sd in seeds[:2]:
                for diff, drift in ((2, 18), (3, 28), (5, 40)):
                    m = self._flood(sd, img, diff, drift)
                    if m is not None:
                        cands.append(self._fill_holes(cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))))
        # background from outside: points on a ring just outside the rough outline
        k = max(5, int(0.015 * self.diag))
        ring = cv2.dilate(ai, np.ones((k, k), np.uint8), iterations=2) & ~cv2.dilate(ai, np.ones((k, k), np.uint8))
        ys, xs = np.nonzero(ring & (self.ink == 0))
        if len(xs):
            pick = np.linspace(0, len(xs) - 1, 6).astype(int)
            for name, img in self._variants():
                for diff, drift in ((2, 18), (3, 30)):
                    bg = np.zeros_like(ai)
                    for i in pick:
                        if bg[ys[i], xs[i]]:
                            continue
                        m = self._flood((xs[i], ys[i]), img, diff, drift)
                        if m is not None and np.count_nonzero(m) < 0.9 * m.size:
                            bg |= m
                    fg = cv2.bitwise_and(255 - bg, cv2.dilate(ai, np.ones((k, k), np.uint8), iterations=3))
                    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
                    n, lab = cv2.connectedComponents(fg, connectivity=8)
                    if n > 1:
                        ov = [np.count_nonzero((lab == c) & (ai > 0)) for c in range(1, n)]
                        cands.append(self._fill_holes(((lab == 1 + int(np.argmax(ov))) * 255).astype(np.uint8)))
        la = self.lineart_region(rough, ai)
        if la is not None:
            cands.append(la)
        ai_boxy = self._boxy(np.asarray(rough, float))
        line = np.full((self.h, self.w), 255, np.uint8)
        cv2.polylines(line, [np.round(np.asarray(rough, float)).astype(np.int32)], True, 0, 1)
        ai_dist = cv2.distanceTransform(line, cv2.DIST_L2, 3)
        far = 0.03 * self.diag
        best, best_s = None, 0.0
        for c in cands:
            a = np.count_nonzero(c)
            if not a or not (0.6 <= a / n_ai <= 1.6):
                continue
            o = self._outer(c)
            if o is None or (self._boxy(o) > ai_boxy + 0.12):
                continue                       # leaked along a printed frame or panel edge
            if np.percentile(ai_dist[o[:, 1].astype(int).clip(0, self.h - 1), o[:, 0].astype(int).clip(0, self.w - 1)],
                             98) > far:
                continue                       # wanders far from where the AI says the outline runs
            iou = self._iou(c > 0, ai > 0)
            score = iou - max(0.0, self._boxy(o) - ai_boxy)      # straight runs the AI didn't draw count against
            if score > best_s:
                best, best_s = c, score
        if best is None or best_s < 0.6:
            return None, best_s
        return best, best_s

    @staticmethod
    def _boxy(pts):
        """Share of an outline's length on long straight upright or level runs (a frame, a panel, a box)."""
        a = cv2.approxPolyDP(np.asarray(pts, np.float32).reshape(-1, 1, 2), 2.0, True).reshape(-1, 2)
        if len(a) < 3:
            return 1.0
        e = np.roll(a, -1, 0) - a
        L = np.hypot(e[:, 0], e[:, 1])
        span = max(np.ptp(a[:, 0]), np.ptp(a[:, 1]), 1)
        ang = np.degrees(np.arctan2(e[:, 1], e[:, 0])) % 90
        runs = (L > 0.1 * span) & (np.minimum(ang, 90 - ang) < 2)
        return float(L[runs].sum() / max(L.sum(), 1))

    @staticmethod
    def freeform(pts):
        """Is this an outline of a real thing (many vertices, not a box or ruled figure)? Only those are traced;
        boxes, grids, arrows and geometry keep their exact shapes."""
        pts = np.asarray(pts, float)
        if len(pts) < 10:
            return False
        d = np.diff(pts, axis=0)
        ang = np.degrees(np.arctan2(d[:, 1], d[:, 0])) % 90
        straight = np.minimum(ang, 90 - ang) < 3
        return straight.mean() < 0.6

    def trace(self, pts, closed, smooth_px):
        """The printed outline for an AI outline, or None to keep the AI's. smooth_px: detail smaller than this
        is smoothed away (what a fingertip can't feel at the final size)."""
        pts = np.asarray(pts, float)
        how = None
        if closed and len(pts) >= 3:
            region, score = self.best_region(pts)
            if region is not None:
                c = self._outer(region)
                if c is not None and len(c) >= 8:
                    out, how = c, "region"
        if how is None:
            out = self.snap(pts, closed)
            if out is None or self._boxy(out) > self._boxy(pts) + 0.05:   # caught on lead lines or a frame
                return None, None
            how = "snap"
        eps = max(1.0, smooth_px)
        c = cv2.approxPolyDP(out.astype(np.float32).reshape(-1, 1, 2), eps, closed).reshape(-1, 2)
        if len(c) < (3 if closed else 2):
            return None, None
        return c.astype(float).tolist(), how


    # ------------------------------------------------------------------ outlines from a point inside
    def _flood(self, seed, img, diff, drift=30):
        """Flood from the seed, following gradual shading but stopping at printed lines and colour edges."""
        x, y = int(round(seed[0])), int(round(seed[1]))
        if not (0 <= x < self.w and 0 <= y < self.h):
            return None
        # start from a nearby pixel that isn't ink
        if self.ink[y, x]:
            ys, xs = np.nonzero(self.ink[max(0, y-6):y+7, max(0, x-6):x+7] == 0)
            if not len(xs):
                return None
            k = np.argmin((xs - min(x, 6))**2 + (ys - min(y, 6))**2)
            x, y = max(0, x-6) + int(xs[k]), max(0, y-6) + int(ys[k])
        mask = np.zeros((self.h + 2, self.w + 2), np.uint8)
        cv2.floodFill(img.copy(), mask, (x, y), 0, (diff,) * 3, (diff,) * 3,
                      4 | cv2.FLOODFILL_MASK_ONLY | (255 << 8))
        m = mask[1:-1, 1:-1]
        # never drift far from the seed's own colour (a gradual fade must not lead the fill into another area)
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
        near = (np.linalg.norm(lab - lab[y, x], axis=2) < drift).astype(np.uint8) * 255
        m = cv2.bitwise_and(m, near)
        n, comp = cv2.connectedComponents(m, connectivity=4)
        if comp[y, x] == 0:
            return None
        return (comp == comp[y, x]).astype(np.uint8) * 255

    def _polys(self, mask, smooth_px, min_frac=0.002, drop_boxes=False):
        cs, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        out = []
        for c in cs:
            area = cv2.contourArea(c)
            if area < min_frac * self.w * self.h:
                continue
            if drop_boxes:
                x, y, w, h = cv2.boundingRect(c)
                comp = np.zeros((h, w), np.uint8)
                cv2.drawContours(comp, [c - [x, y]], -1, 255, -1)
                ink = np.count_nonzero(self.ink[y:y+h, x:x+w] & comp) / max(np.count_nonzero(comp), 1)
                if ink > 0.3:                       # lettering in the sea, not land
                    continue
                if area > 0.9 * w * h:              # a printed box (scale, legend, inset frame), not land
                    continue
            a = cv2.approxPolyDP(c.astype(np.float32), max(1.0, smooth_px), True).reshape(-1, 2)
            if len(a) >= 3:
                out.append(a.astype(float).tolist())
        return out

    def area_from_seed(self, seed, smooth_px, rough=None):
        """The printed area of one colour that contains the seed (a region on a colour map, a painted organ). Thin
        printed lines and lettering inside it are bridged. One outline, or None."""
        if not hasattr(self, "_clean"):
            self._clean = cv2.medianBlur(cv2.imread(self.path, cv2.IMREAD_COLOR), 5)   # thin lines and text gone
        comp = self._flood(seed, self._clean, 3, drift=22)
        if comp is None:
            return None
        comp = self._fill_holes(cv2.morphologyEx(comp, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8)))
        frac = np.count_nonzero(comp) / (self.w * self.h)
        if frac > 0.6 or frac < 0.001:
            return None
        if rough is not None and len(rough) >= 3:
            ai = self._mask(np.asarray(rough, float))
            a, b = np.count_nonzero(comp), np.count_nonzero(ai)
            if b and not (0.3 <= a / b <= 3.0 and np.count_nonzero((comp > 0) & (ai > 0)) >= 0.3 * min(a, b)):
                return None
        polys = self._polys(comp, smooth_px, min_frac=0.0005)
        return max(polys, key=lambda p: cv2.contourArea(np.asarray(p, np.float32))) if polys else None

    def land_from_sea(self, seed, smooth_px, frame=None):
        """Everything the background around the seed (a sea, the paper) does not reach inside the frame: the
        coastlines of a map with its islands, the outline of a drawing on plain paper. A list of outlines."""
        if not hasattr(self, "_raw"):
            self._raw = cv2.GaussianBlur(cv2.imread(self.path, cv2.IMREAD_COLOR), (3, 3), 0)
            self._clean = cv2.medianBlur(cv2.imread(self.path, cv2.IMREAD_COLOR), 5)
        x, y = int(round(seed[0])), int(round(seed[1]))
        if not (0 <= x < self.w and 0 <= y < self.h):
            return None
        L, A, B = self.lab[y, x]
        coloured = math.hypot(A - 128, B - 128) > 8 or L < 200
        # A coloured sea is crossed by thin grid lines and lettering: look past them. Plain paper is not, and
        # there the thin printed outline is the edge itself.
        sea = self._flood(seed, self._clean if coloured else self._raw, 3, drift=45 if coloured else 25)
        if sea is None:
            return None
        frame_mask = np.zeros_like(sea)
        if frame:
            (x0, y0), (x1, y1) = frame
            cv2.rectangle(frame_mask, (int(x0), int(y0)), (int(x1), int(y1)), 255, -1)
        else:
            frame_mask[:] = 255
        land = cv2.bitwise_and(255 - sea, frame_mask)
        k = max(3, int(0.006 * self.diag)) | 1
        land = cv2.morphologyEx(land, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))   # lead lines, lettering out
        fr = np.count_nonzero(land) / max(np.count_nonzero(frame_mask), 1)
        if fr < 0.03 or fr > 0.9:
            return None
        return self._polys(self._fill_holes(land), smooth_px, min_frac=0.0015, drop_boxes=True) or None
