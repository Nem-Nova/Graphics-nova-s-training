"""Mutate saved AI plans and check validate_scene + refine_scene + build_pdf never crash.
Usage: python tools/fuzz_scenes.py ORDERS_DIR [seed] [count]
ORDERS_DIR holds order folders with raw-N.json / scene-N.json (e.g. DATA_DIR/orders on the server).
Failing inputs are saved as /tmp/fuzz_fail_N.json."""
import json, sys, glob, random, copy, math, traceback, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from app.ai import validate_scene
from app.convert import build_pdf, refine_scene
import cv2
ROOT = sys.argv[1]
random.seed(int(sys.argv[2]) if len(sys.argv) > 2 else 1)
N = int(sys.argv[3]) if len(sys.argv) > 3 else 200
scenes = []
for f in glob.glob(os.path.join(ROOT, '*', 'raw-*.json')) + glob.glob(os.path.join(ROOT, '*', 'scene-*.json')):
    d = json.load(open(f))
    if 'input' in d: d = d['input']
    img = os.path.join(os.path.dirname(f), 'src-01.png')
    scenes.append((d, img if os.path.exists(img) else None))
WEIRD = [None, "", [], {}, -1, 0, 1e12, -1e12, float('nan'), float('inf'), "12", [1], [1, 2, 3], ["a", "b"],
         True, "‮\u0000﻿☃️🦄", "x" * 3000, [[0, 0]], [[1e9, 1e9], [2e9, 2e9]], {"a": 1}]
def mutate(o, depth=0):
    if isinstance(o, dict):
        o = dict(o)
        for k in list(o):
            r = random.random()
            if r < 0.04: del o[k]
            elif r < 0.10: o[k] = copy.deepcopy(random.choice(WEIRD))
            else: o[k] = mutate(o[k], depth + 1)
        return o
    if isinstance(o, list):
        o = [mutate(x, depth + 1) for x in o if random.random() > 0.03]
        if o and random.random() < 0.05: o = o * random.randint(2, 6)
        return o
    if isinstance(o, (int, float)) and random.random() < 0.05:
        return random.choice([o * 1000, -o, 0, o + 0.5, float('nan')])
    if isinstance(o, str) and random.random() < 0.05:
        return random.choice(["", o * 20, "∑∫√π≠≤ ½ ¾ °C", "<b>&amp;</b>", "\n\n\t"])
    return o
bad = 0
for i in range(N):
    sc, img = random.choice(scenes)
    m = mutate(copy.deepcopy(sc))
    try:
        v = validate_scene(m, 1400, 1800)
        if img and random.random() < 0.3:
            v = refine_scene(v, img)
        build_pdf(v, '/tmp/fuzz.pdf', random.choice(['ueb1', 'ueb2']), random.choice(['ueb', 'nemeth']))
    except Exception as e:
        bad += 1
        tb = traceback.format_exc().strip().splitlines()
        print(f"#{i} {type(e).__name__}: {str(e)[:120]} @ {[l for l in tb if 'File' in l][-1].strip()[:150]}")
        json.dump(m, open(f'/tmp/fuzz_fail_{i}.json', 'w'), default=str)
print('failures', bad, 'of', N)
