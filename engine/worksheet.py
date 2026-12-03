"""Convert a vector worksheet PDF (one page of numbered geometry problems)
into tactile pages: 2 problems per page, exact geometry enlarged, braille labels."""
import sys, math, subprocess, warnings
warnings.filterwarnings("ignore")
import numpy as np, pymupdf
from tactile import Page, MARGIN, PAGE_W, PAGE_H, LINE_PITCH, to_braille, braille_size

src, out = sys.argv[1], sys.argv[2]
pg = pymupdf.open(src)[0]
words = pg.get_text("words")
nums = sorted([w for w in words if w[4].rstrip(")").isdigit() and w[4].endswith(")") and 100 < w[1] < 720],
              key=lambda w: int(w[4][:-1]))
title = "Angles in a Triangle"
instruction = next(" ".join(w[4] for w in words if abs(w[1]-l[1]) < 2) for l in words if l[4] == "Find")

def region(n):   # page area belonging to problem number word n
    col = 0 if n[0] < 300 else 1
    same = sorted([m for m in nums if (m[0] < 300) == (col == 0)], key=lambda m: m[1])
    nxt = [m[1] for m in same if m[1] > n[1]]
    return (n[0]-5, n[1]-2, 300 if col == 0 else 600, (nxt[0] if nxt else 720) - 2)

problems = []
for n in nums:
    x0, y0, x1, y1 = region(n)
    inside = lambda x, y: x0 <= x < x1 and y0 <= y < y1
    segs, heads, labels = [], [], []
    for d in pg.get_drawings():
        pts = [(q.x, q.y) for it in d["items"] for q in it[1:] if hasattr(q, "x")]
        cx, cy = np.mean(pts, axis=0)
        if not inside(cx, cy): continue
        if d["type"] == "f":
            heads.append(pts)
        elif len(d["items"]) == 1:
            segs.append(pts)
    for w in words:
        if inside((w[0]+w[2])/2, (w[1]+w[3])/2) and w is not n:
            labels.append((w[4], (w[0]+w[2])/2, (w[1]+w[3])/2))
    problems.append((n[4], segs, heads, labels))
print("problems found:", [(p[0], len(p[1]), len(p[2]), [l[0] for l in p[3]]) for p in problems])

files = []
for i in range(0, len(problems), 2):
    page = Page(f"{title.lower()}")
    y = page.top
    if i == 0:
        y = page.place_lines(instruction, MARGIN, y - LINE_PITCH*0.6) + 2
    slot_h = (PAGE_H - MARGIN - y - LINE_PITCH*2.2) / 2   # keep 2 lines for a label key
    for k, (num, segs, heads, labels) in enumerate(problems[i:i+2]):
        top = y + k*slot_h
        page.place_text(num, MARGIN, top)
        # fit geometry (with label anchors) into this slot, uniform scale
        allp = np.array([p for s in segs for p in s] + [(l[1], l[2]) for l in labels])
        (mx, my), (Mx, My) = allp.min(0), allp.max(0)
        bx0, by0, bx1, by1 = MARGIN + 32, top + 6, PAGE_W - MARGIN - 6, top + slot_h - 8
        s = min((bx1-bx0)/(Mx-mx), (by1-by0)/(My-my))
        ox = bx0 + ((bx1-bx0) - (Mx-mx)*s)/2; oy = by0 + ((by1-by0) - (My-my)*s)/2
        T = lambda x, y: (ox + (x-mx)*s, oy + (y-my)*s)
        for sg in segs:
            page.add([T(*p) for p in sg], width=1.5)
        for h in heads:   # redraw arrowheads at tactile size (8 mm long, filled)
            h = np.array([T(*p) for p in h]); c = h.mean(0)
            tip = h[np.argmax(((h-c)**2).sum(1))]; d = (tip-c)/np.linalg.norm(tip-c); nrm = np.array([-d[1], d[0]])
            base = tip - d*8
            page.add([tuple(tip), tuple(base+nrm*3.5), tuple(base-nrm*3.5)], width=0.8, closed=True, fill=True)
        page.bounds = (MARGIN, top, PAGE_W - MARGIN, top + slot_h - 2)
        for text, lx, ly in labels:
            page.label(text, *T(lx, ly))
        page.bounds = None
    f = f"/tmp/ws_{i//2+1}.pdf"; page.render(f); files.append(f)
    q = page.qa(); print(f"page {i//2+1}: key {page.key}  QA {q}")
subprocess.run(["pdfunite", *files, out], check=True)
print("wrote", out)
