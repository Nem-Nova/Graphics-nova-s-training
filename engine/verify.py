"""Independent check: rasterise the finished PDF, find the braille dots in the
image, snap them to cells and back-translate with liblouis."""
import subprocess, sys, numpy as np, cv2, louis
from tactile import DOT_PITCH, CELL_PITCH, BRL_ASCII, DOT_DIAM
DPI = 300; PX = DPI/25.4
import os, tempfile
_tmp = tempfile.mkdtemp(prefix="verify-")            # private folder, never a shared fixed name in /tmp
subprocess.run(["pdftoppm", "-r", str(DPI), "-gray", "-png", "-singlefile", sys.argv[1], os.path.join(_tmp, "v")],
               check=True)
g = cv2.imread(os.path.join(_tmp, "v.png"), 0); b = (g < 128).astype(np.uint8)
n, lab, st, cen = cv2.connectedComponentsWithStats(b)
want = np.pi*(DOT_DIAM/2*PX)**2
dots = [tuple(cen[i]/PX) for i in range(1, n) if 0.6*want < st[i, 4] < 1.5*want
        and max(st[i, 2], st[i, 3]) < DOT_DIAM*PX*1.4
        and 0.8 < st[i, 2]/st[i, 3] < 1.25]          # round blobs only, not dash ends
# group dots into words (anything closer than one empty cell)
parent = list(range(len(dots)))
def find(i):
    while parent[i] != i: parent[i] = parent[parent[i]]; i = parent[i]
    return i
for i, a in enumerate(dots):
    for j in range(i):
        bb = dots[j]
        if abs(a[0]-bb[0]) < CELL_PITCH+DOT_PITCH+0.8 and abs(a[1]-bb[1]) < 2*DOT_PITCH+0.5:
            parent[find(i)] = find(j)
groups = {}
for i, d in enumerate(dots): groups.setdefault(find(i), []).append(d)
groups = list(groups.values())
words = []
for gp in groups:
    xs, ys = [d[0] for d in gp], [d[1] for d in gp]
    best = None
    for ox in (min(xs), min(xs)-DOT_PITCH):
        for oy in (min(ys), min(ys)-DOT_PITCH, min(ys)-2*DOT_PITCH):
            if max(ys)-oy > 2*DOT_PITCH+0.3: continue
            cells, err = {}, 0
            for x, y in gp:
                k = round((x-ox)/CELL_PITCH); col = round((x-ox-k*CELL_PITCH)/DOT_PITCH); row = round((y-oy)/DOT_PITCH)
                if col not in (0, 1) or row not in (0, 1, 2): err += 1; continue
                cells[k] = cells.get(k, 0) | (1 << (col*3+row))
            asc = "".join(BRL_ASCII[cells.get(k, 0)] for k in range(max(cells)+1)).translate(str.maketrans("@[\\]^", "`{|}~")).lower()
            txt = louis.backTranslateString(["en-ueb-g2.ctb"], asc)
            # cells with no top-row dots are ambiguous by position alone: prefer a reading that is valid braille
            score = (err, "\\" in txt)
            if best is None or score < best[0]: best = (score, ox, oy, txt)
    (err, _), ox, oy, txt = best
    words.append((round(oy), round(ox), txt, err))
for oy, ox, w, err in sorted(words):
    print(f"  at {ox:>3}mm,{oy:>3}mm  reads: {w!r}" + (f"  ({err} stray dots)" if err else ""))
