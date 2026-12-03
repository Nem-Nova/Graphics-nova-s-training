"""Convert a SCANNED worksheet (image only) into tactile pages.

Step 1 (AI vision): structured reading of the scan -> scan_reading.json
        (problem numbers, label text, which side each label belongs to,
         rough corner positions, right-angle corner, text problems).
Step 2 (code): fit the real ink lines near each rough side, intersect them for
        exact corners, measure page tilt and straighten.
Step 3: render tactile pages + automatic checks.
"""
import json, math, subprocess, sys
import numpy as np, cv2
from tactile import (Page, MARGIN, PAGE_W, PAGE_H, LINE_PITCH, BRL_ASCII,
                     to_braille, braille_size)

scan = cv2.imread("dl/scan.jpg", cv2.IMREAD_GRAYSCALE)
reading = json.load(open("scan_reading.json"))

# ---------- Step 2: refine geometry from the actual ink ----------
ink = cv2.adaptiveThreshold(scan, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 15)

def fit_side(p, q, band=12, trim=0.18):
    """Fit a line to ink pixels in a narrow band around the rough side p->q,
    ignoring the ends (where corners, right-angle marks and labels crowd)."""
    p, q = np.array(p, float), np.array(q, float)
    d = q - p; L = np.linalg.norm(d); u = d / L; n = np.array([-u[1], u[0]])
    ys, xs = np.nonzero(ink)
    P = np.stack([xs, ys], 1).astype(float) - p
    t, s = P @ u, P @ n
    sel = (t > trim*L) & (t < (1-trim)*L) & (np.abs(s) < band)
    pts = P[sel] + p
    if len(pts) < 20:
        raise RuntimeError(f"no ink found along side {p}->{q}")
    for b2 in (None, 3.0):            # second pass: keep only pixels hugging the first fit (drops nearby label text)
        if b2:
            dist = np.abs((pts - [x0, y0]) @ np.array([-vy, vx]))
            pts = pts[dist < b2]
        vx, vy, x0, y0 = cv2.fitLine(pts.astype(np.float32), cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
    return np.array([x0, y0]), np.array([vx, vy]), pts

def intersect(l1, l2):
    (p1, d1), (p2, d2) = l1, l2
    A = np.array([d1, -d2]).T
    t = np.linalg.solve(A, p2 - p1)
    return p1 + t[0]*d1

refined, tilts = {}, []
for pr in reading["problems"]:
    if "corners" not in pr: continue
    C = pr["corners"]
    lines, pix = [], []
    for i in range(3):
        p0, d, pts = fit_side(C[i], C[(i+1) % 3])
        lines.append((p0, d)); pix.append(pts)
    if "right" in pr:   # the worksheet marks this corner 90 deg: trust the longer leg's direction, square the shorter one
        r = pr["right"]; legs = [(r-1) % 3, r]
        length = lambda i: np.linalg.norm(np.subtract(C[(i+1) % 3], C[i]))
        long_i, short_i = sorted(legs, key=length, reverse=True)
        dl = lines[long_i][1]
        lines[short_i] = (pix[short_i].mean(0), np.array([-dl[1], dl[0]]))
    for p0, d in lines:
        ang = math.degrees(math.atan2(d[1], d[0])) % 180
        for target in (0, 90, 180):          # near-horizontal / near-vertical sides reveal page tilt
            if abs(ang - target) < 6: tilts.append(ang - target)
    V = [intersect(lines[(i-1) % 3], lines[i]) for i in range(3)]   # corner i = side(i-1) x side(i)
    refined[pr["n"]] = V
    shift = max(np.linalg.norm(np.array(C[i]) - V[i]) for i in range(3))
    print(f"problem {pr['n']}: corners moved up to {shift:.1f}px from the rough read")
tilt = float(np.median(tilts))
print(f"page tilt measured from {len(tilts)} sides: {tilt:+.2f} degrees")
R = np.array([[math.cos(math.radians(-tilt)), -math.sin(math.radians(-tilt))],
              [math.sin(math.radians(-tilt)),  math.cos(math.radians(-tilt))]])
straight = {k: [R @ v for v in V] for k, V in refined.items()}
json.dump({k: [list(map(float, v)) for v in V] for k, V in straight.items()}, open("out/scan_geometry.json", "w"))

# ---------- Step 3: tactile pages ----------
def cells_from_ascii(a):
    return [BRL_ASCII.index(c) for c in a.translate(str.maketrans("`{|}~", "@[\\]^")).upper()]

def draw_triangle(page, V, right, labels, top, slot_h):
    V = np.array(V)
    (mx, my), (Mx, My) = V.min(0), V.max(0)
    bx0, by0, bx1, by1 = MARGIN + 32, top + 14, PAGE_W - MARGIN - 30, top + slot_h - 16
    s = min((bx1-bx0)/(Mx-mx), (by1-by0)/(My-my), 1.6)          # cap so small figures don't balloon
    ox = bx0 + ((bx1-bx0) - (Mx-mx)*s)/2; oy = by0 + ((by1-by0) - (My-my)*s)/2
    P = [(ox + (x-mx)*s, oy + (y-my)*s) for x, y in V]
    page.add(P, width=1.5, closed=True)
    # right-angle mark: 6 mm square in the corner
    c = np.array(P[right]); a = np.array(P[(right+1) % 3]) - c; b = np.array(P[(right-1) % 3]) - c
    a, b = a/np.linalg.norm(a)*6, b/np.linalg.norm(b)*6
    page.add([tuple(c+a), tuple(c+a+b), tuple(c+b)], width=1.0)
    cen = np.mean(P, 0)
    page.bounds = (MARGIN, top, PAGE_W - MARGIN, top + slot_h - 2)
    for text, (i, j) in labels:
        m = (np.array(P[i]) + np.array(P[j]))/2
        out = m - cen; out /= np.linalg.norm(out)
        page.label(text, *(m + out*0.5))       # anchor on the side, label placed outside it
    page.bounds = None

pages, cur, y = [], None, None
def new_page():
    global cur, y
    if cur: pages.append(cur)
    cur = Page(reading["title"].lower()); y = cur.top

new_page()
slot_h = 96
for sec in reading["sections"]:
    if PAGE_H - MARGIN - y < 60: new_page()
    y = cur.place_lines(sec["instruction"], MARGIN, y) + 3
    for n in sec["problems"]:
        pr = next(p for p in reading["problems"] if p["n"] == n)
        if "corners" in pr:
            if y + slot_h > PAGE_H - MARGIN - LINE_PITCH*2.2:
                new_page()
            cur.place_text(f"{n})", MARGIN, y)
            draw_triangle(cur, straight[n], pr["right"], [(l["text"], l["side"]) for l in pr["labels"]], y, slot_h)
            y += slot_h
        else:
            if y + LINE_PITCH*3 > PAGE_H - MARGIN: new_page()
            num = cells_from_ascii(to_ascii := None) if False else to_braille(f"{n})")
            body = cells_from_ascii(pr["braille"]) if "braille" in pr else to_braille(pr["text"])
            line = num + [0] + body
            cur.place_cells(line, MARGIN, y); y += LINE_PITCH*1.5
pages.append(cur)

files = []
for k, pg in enumerate(pages, 1):
    f = f"/tmp/scan_p{k}.pdf"; pg.render(f); files.append(f)
    print(f"page {k}: key {pg.key}  QA {pg.qa()}")
subprocess.run(["pdfunite", *files, "out/scanned_worksheet.pdf"], check=True)
print("wrote out/scanned_worksheet.pdf")
