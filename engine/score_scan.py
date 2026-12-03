"""Score the scan-recovered triangles against the original vector worksheet."""
import json, math, warnings, numpy as np
warnings.filterwarnings("ignore"); import pymupdf
pg = pymupdf.open("samples/pythag.pdf")[0]
segs = [[(q.x, q.y) for it in d["items"] for q in it[1:] if hasattr(q, "x")] for d in pg.get_drawings() if len(d["items"]) == 1]
tris = []
for s in (s for s in segs if math.dist(*s) > 25):
    for t in tris:
        if any(math.dist(a, b) < 1 for a in s for e in t for b in e): t.append(s); break
    else: tris.append([s])
def verts(t):
    V = []
    for e in t:
        for p in e:
            if not any(math.dist(p, v) < 1 for v in V): V.append(p)
    return V
gts = sorted((verts(t) for t in tris if len(t) == 3), key=lambda V: (round(np.mean(V, 0)[1]/60), np.mean(V, 0)[0]))
gt = {i+1: V for i, V in enumerate(gts)}
rec = {int(k): v for k, v in json.load(open("out/scan_geometry.json")).items()}
def angles(V):
    V = np.array(V, float)
    return sorted(math.degrees(math.acos(np.clip(np.dot(V[i-1]-V[i], V[(i+1)%3]-V[i]) /
           np.linalg.norm(V[i-1]-V[i]) / np.linalg.norm(V[(i+1)%3]-V[i]), -1, 1))) for i in range(3))
def dirs(V):
    V = np.array(V, float); return [math.degrees(math.atan2(*(V[(i+1)%3]-V[i])[::-1])) % 180 for i in range(3)]
def circ(a, b): d = abs(a-b) % 180; return min(d, 180-d)
def ratios(V):
    V = np.array(V, float); L = sorted(np.linalg.norm(V[(i+1)%3]-V[i]) for i in range(3)); return [l/L[-1] for l in L]
W = [0, 0, 0]
for n in sorted(gt):
    ae = max(abs(a-b) for a, b in zip(angles(gt[n]), angles(rec[n])))
    de = max(min(circ(a, b) for b in dirs(gt[n])) for a in dirs(rec[n]))       # each recovered side vs nearest true side
    re = max(abs(a-b) for a, b in zip(ratios(gt[n]), ratios(rec[n]))) * 100
    W = [max(W[0], ae), max(W[1], de), max(W[2], re)]
    print(f"problem {n}: true {[round(a,1) for a in angles(gt[n])]} recovered {[round(a,1) for a in angles(rec[n])]}"
          f" | angle err {ae:.2f}  straightness err {de:.2f}  side-length err {re:.1f}%")
print(f"WORST: angle {W[0]:.2f} deg, straightness {W[1]:.2f} deg, side lengths {W[2]:.1f}%")
