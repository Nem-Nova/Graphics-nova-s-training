"""AI vision step: one page image -> tactile "scene" (see app/convert.py).

Calls the Claude Messages API with the image and forces a structured answer
through a tool schema. Coordinates come back in pixels of the image we send.
"""
from __future__ import annotations
import base64, json, os, time
import httpx

API_URL = "https://api.anthropic.com/v1/messages"
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
MAX_SIDE = 1568
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}   # long edge we send; coordinates are in this image's pixels

SEGMENTS = {
    "type": "array",
    "description": "Text in reading order. Use {text} for words and {mathml, text} for any math "
                   "(numbers with operators, variables, roots, fractions, exponents, degree measures).",
    "items": {"type": "object", "properties": {
        "text": {"type": "string"},
        "mathml": {"type": "string", "description": "Presentation MathML, e.g. <math><mn>65</mn><mo>°</mo></math>"}}},
}
POINT = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}

SCENE_TOOL = {
    "name": "submit_tactile_plan",
    "description": "Submit the tactile graphic plan for this page.",
    "input_schema": {
        "type": "object",
        "required": ["status", "title", "description", "items"],
        "properties": {
            "status": {"type": "string", "enum": ["ok", "simplified", "not_workable"]},
            "status_reason": {"type": "string", "description": "What was simplified or why it cannot be made tactile. Written to the customer."},
            "title": {"type": "string", "description": "Short title (the worksheet or picture title)."},
            "description": {"type": "string", "description": "Plain-language description of what the tactile version shows, for the customer's proof (2-5 sentences)."},
            "items": {"type": "array", "description": "Everything to keep, in reading order.", "items": {
                "type": "object", "required": ["type"],
                "properties": {
                    "type": {"type": "string", "enum": ["text", "figure"]},
                    "segments": SEGMENTS,
                    "number": {"type": "string", "description": "Problem/figure number exactly as printed, e.g. '3)'."},
                    "kind": {"type": "string", "enum": ["diagram", "artwork"], "description": "artwork = a child's or hand-made drawing or painting."},
                    "shapes": {"type": "array", "items": {"type": "object", "required": ["kind"], "properties": {
                        "kind": {"type": "string", "enum": ["line", "polyline", "polygon", "arrow", "ellipse"]},
                        "points": {"type": "array", "items": POINT, "description": "Vertices in image pixels. For an arrow, the last point is the tip. Empty only for an ellipse."},
                        "center": POINT, "radius": POINT,
                        "weight": {"type": "string", "enum": ["main", "detail"]},
                        "dashed": {"type": "boolean"}, "filled": {"type": "boolean"},
                        "texture": {"type": "string", "enum": ["none", "solid", "dots", "horizontal", "vertical",
                                                                "diagonal", "diagonal_wide", "grid"],
                                    "description": "Area texture for a polygon or ellipse; 'none' for outline only."},
                        "texture_meaning": {"type": "string", "description": "What this texture stands for, 1-4 words, for the key (e.g. 'shaded part', 'land', 'boys'). Empty if a label inside the area already says it."}}}},
                    "right_angles": {"type": "array", "items": {"type": "object", "properties": {"corner": POINT}}},
                    "labels": {"type": "array", "items": {"type": "object", "required": ["segments", "anchor"], "properties": {
                        "segments": SEGMENTS,
                        "anchor": {**POINT, "description": "Point ON the thing the label names: a side's midpoint, inside an angle near its vertex, or on the object."}}}},
                }}},
        },
    },
}

def _strict(schema):
    """Strict tool use: every object closed, no array length limits (we check those ourselves)."""
    if isinstance(schema, dict):
        out = {k: _strict(v) for k, v in schema.items() if k not in ("minItems", "maxItems")}
        if out.get("type") == "object":
            out["additionalProperties"] = False
            if "properties" in out:          # optional fields get skipped in strict mode: require them all
                out["required"] = list(out["properties"])
        return out
    if isinstance(schema, list):
        return [_strict(x) for x in schema]
    return schema


STRICT_TOOL = {"name": SCENE_TOOL["name"], "description": SCENE_TOOL["description"], "strict": True,
               "input_schema": _strict(SCENE_TOOL["input_schema"])}

SYSTEM = """You are an expert tactile graphics transcriber following the BANA Guidelines and Standards for Tactile Graphics.
You receive one page image (a worksheet, diagram, chart, map or photo) and produce a plan for a tactile version that a blind student will read by touch on swell paper.

Principles:
- Keep only what the reader needs for the stated purpose. Remove decoration, shading, color, borders, clip art, answer blanks and name/date lines.
- Draw shapes as simple outlines with as few vertices as faithfully represent them. Straight edges must be straight; give vertices precisely (we snap them to the ink).
- Every label must be attached to what it names: put its anchor ON the side (midpoint), INSIDE the angle near its vertex, or on the object.
- Mark right angles with right_angles when the print shows a right-angle box.
- Rays/arrows: use kind "arrow" with the tip as the last point.
- Charts: redraw from the data (axes, bars, gridlines) rather than tracing; label axes and values.
- Photos and busy pictures: produce a clean simplified line drawing of the main subject only, guided by the purpose. A photo of a whole scene with many overlapping objects (a busy street, a crowd, a cluttered room) and no purpose naming one subject is "not_workable": say why and suggest uploading a photo of one object or giving a purpose. Never output a jumble of fragments; if the result wouldn't be recognisable by touch, decline.
- If you removed or simplified meaningful content, set status "simplified" and say what in status_reason.
- Text: transcribe instructions and problem text faithfully as "text" items in reading order; put math in mathml segments.
- Coordinates are pixels in the image as given (origin top-left).
- Every field must be present: use "" or [] for fields that don't apply (e.g. points [] for an ellipse, center/radius [] otherwise, mathml "" for plain words). Every line, polyline, polygon and arrow MUST have its points.
- Never draw the edge of the paper, the table or background behind it, tape, shadows, or a frame the artist didn't draw.
- Coordinate grids: draw the frame and both axes as "main"; draw gridlines as "detail", and leave them out if the grid is denser than 1 line per 15 mm at full page width. Put axis number labels OUTSIDE the grid, along the bottom and left edges (every second number if crowded), never between gridlines. Label plotted points next to the point.

Area textures (BANA Guidelines and Standards for Tactile Graphics):
- Use an area texture wherever the print uses shading, color or a fill to MEAN something: the shaded part of a fraction model or circle, bars or slices that a legend tells apart, regions on a map by category, the land vs. water when that matters. Decorative shading gets no texture.
- Texture the area's own closed outline (polygon or ellipse). For a shaded slice of a circle, give the slice as its own polygon (center, points along the arc, back to center).
- At most 5 different textures in a figure (at most 3 for young children or artwork). Same meaning = same texture, everywhere in the page.
- Areas that touch each other must get strongly different textures: pair a line texture with dots or solid, never two similar line textures side by side. Prefer: solid, dots, diagonal, horizontal, grid, then vertical, diagonal_wide.
- Leave the most common or background area smooth ("none") - e.g. unshaded parts, water, white space.
- Use "solid" only for small or very important areas; it should not overpower lines, axes or plotted lines.
- Give texture_meaning for every texture unless a braille label inside that area already says it. If the print shows a legend/key for the shading, use the legend's words.
- If the reader needs a COLOR name to answer a question, put the color name as a label instead of (or as well as) a texture.
- Don't texture areas smaller than about a fingertip at full page size; outline them and label them instead.
- Pie/circle graphs: outer circle "main", dividing lines "detail". Bar graphs: texture bars only when the print tells bar sets apart by shading.

Children's drawings and other hand-made artwork (figure kind "artwork"):
- The goal is for a blind child or parent to feel the drawing as the artist made it. Keep the artist's own shapes and their positions; trace the main outlines faithfully (wobbly lines are fine), don't redraw them as clip art or tidy them up.
- Keep every recognisable thing (people, sun, house, car, flowers, pets) as an outline. Skip coloring scribbles and tiny strokes. Large deliberately colored areas (a colored-in sun, roof, shirt, sky or grass band) may get a texture so they feel different, up to 3 textures, with the color or thing as texture_meaning (e.g. "yellow sun", "red roof").
- Label each recognisable thing with one or two plain words ("sun", "house", "mom", "dog"), anchored on it. Include any words the child wrote.
- Use status "ok" unless something meaningful had to be dropped. Title like "Drawing: our house and apple tree". In description, describe the picture warmly and simply, as you would to the child."""


def prepare_image(path_in: str, path_out: str) -> tuple[int, int]:
    """Normalise an uploaded page image for the AI step; returns (w, h)."""
    import cv2
    img = cv2.imread(path_in, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("unreadable image")
    h, w = img.shape[:2]
    s = min(1.0, MAX_SIDE / max(h, w))
    if s < 1.0:
        img = cv2.resize(img, (int(w*s), int(h*s)), interpolation=cv2.INTER_AREA)
    cv2.imwrite(path_out, img)
    return img.shape[1], img.shape[0]


def read_page(image_path: str, purpose: str = "", feedback: str = "", previous: dict | None = None,
              api_key: str | None = None, client: httpx.Client | None = None) -> dict:
    api_key = api_key or os.environ["ANTHROPIC_API_KEY"]
    import cv2
    h, w = cv2.imread(image_path).shape[:2]
    data = base64.standard_b64encode(open(image_path, "rb").read()).decode()
    text = (f"Image size: {w} x {h} pixels.\n"
            f"Purpose given by the customer: {purpose or '(not given; keep what a student would need)'}\n")
    if previous is not None:
        text += ("\nYour previous plan is below. The customer asked for these changes; revise the plan accordingly "
                 f"and keep everything else:\nCHANGES REQUESTED: {feedback}\nPREVIOUS PLAN: {json.dumps(previous)[:60000]}\n")
    text += "\nCall submit_tactile_plan with the plan."
    body = {
        "model": MODEL, "max_tokens": 32000, "system": SYSTEM,
        "tools": [STRICT_TOOL], "tool_choice": {"type": "auto"},
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
            {"type": "text", "text": text}]}],
    }
    own = client is None
    client = client or httpx.Client(timeout=600)
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}

    def post():
        """POST with backoff on rate limits, overloads, server errors and dropped connections."""
        waits = [5, 15, 45]
        for i in range(len(waits) + 1):
            try:
                r = client.post(API_URL, json=body, headers=headers)
            except httpx.TransportError as e:
                if i == len(waits):
                    raise RuntimeError(f"Claude API unreachable: {e}") from e
                time.sleep(waits[i]); continue
            if r.status_code in RETRY_STATUS and i < len(waits):
                try:
                    wait = min(120.0, float(r.headers.get("retry-after", "")))
                except ValueError:
                    wait = waits[i]
                time.sleep(max(wait, 1.0)); continue
            return r
        return r

    try:
        used = {"input_tokens": 0, "output_tokens": 0}
        for attempt in range(2):
            r = post()
            if r.status_code == 400 and body["tools"][0].get("strict"):
                # strict schema rejected by the API: fall back to the plain tool rather than fail the order
                body["tools"] = [SCENE_TOOL]
                r = post()
            if r.status_code >= 400:
                raise RuntimeError(f"Claude API error {r.status_code}: {r.text[:1500]}")
            msg = r.json()
            for k in used:
                used[k] += int((msg.get("usage") or {}).get(k) or 0)
            if msg.get("stop_reason") == "max_tokens":
                raise RuntimeError("Claude's plan was cut off (too long for one page). Try splitting the page.")
            for block in msg.get("content", []):
                if block.get("type") == "tool_use" and block.get("name") == "submit_tactile_plan":
                    scene = validate_scene(block["input"], w, h)
                    scene["_usage"] = used
                    scene["_raw"] = {"stop_reason": msg.get("stop_reason"), "input": block["input"]}
                    return scene
            # The model answered in text instead of calling the tool: ask once more.
            body["messages"] = body["messages"][:1] + [
                {"role": "assistant", "content": msg.get("content") or [{"type": "text", "text": "(no answer)"}]},
                {"role": "user", "content": "Please call submit_tactile_plan now with the full plan."}]
    finally:
        if own:
            client.close()
    raise RuntimeError("AI did not return a plan")


def _unstring(v, depth=0):
    """The model sometimes returns nested lists/objects as JSON text. Turn those back into data."""
    if isinstance(v, str) and depth < 4:
        t = v.strip()
        if t[:1] in "[{":
            try:
                return _unstring(json.loads(t), depth + 1)
            except ValueError:
                return v
        return v
    if isinstance(v, list):
        return [_unstring(x, depth) for x in v]
    if isinstance(v, dict):
        return {k: (_unstring(x, depth) if k != "mathml" else x) for k, x in v.items()}
    return v


def validate_scene(scene: dict, w: int, h: int) -> dict:
    """Drop malformed parts instead of failing the whole order."""
    scene = _unstring(scene) if isinstance(scene, (dict, str)) else {}
    if not isinstance(scene, dict):
        scene = {}
    seg_ok = lambda segs: isinstance(segs, list) and all(isinstance(x, dict) for x in segs) and segs
    inside = lambda p: isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(v, (int, float)) for v in p) \
        and -0.05*w <= p[0] <= 1.05*w and -0.05*h <= p[1] <= 1.05*h
    items = []
    for it in scene.get("items", []) if isinstance(scene.get("items"), list) else []:
        if not isinstance(it, dict):
            continue
        if isinstance(it.get("segments"), str):
            it["segments"] = [{"text": it["segments"]}]
        if it.get("type") == "text" and seg_ok(it.get("segments")):
            items.append({"type": "text", "segments": it["segments"]})
        elif it.get("type") == "figure":
            shapes = []
            for sh in it.get("shapes", []) if isinstance(it.get("shapes"), list) else []:
                if not isinstance(sh, dict):
                    continue
                # strict mode sends placeholders ([] / "") for fields that don't apply: drop them
                if sh.get("kind") == "ellipse":
                    sh.pop("points", None)
                else:
                    sh.pop("center", None); sh.pop("radius", None)
                if sh.get("kind") == "ellipse":
                    if inside(sh.get("center")) and isinstance(sh.get("radius"), list) and len(sh["radius"]) == 2:
                        shapes.append(sh)
                elif isinstance(sh.get("points"), list) and len([p for p in sh["points"] if inside(p)]) >= 2:
                    sh["points"] = [p for p in sh["points"] if inside(p)]
                    shapes.append(sh)
            if not shapes:
                continue
            # textures: closed shapes only; at most 5 kinds per figure (3 for artwork), BANA 3.2.2 / 11.4.2
            cap = 3 if it.get("kind") == "artwork" else 5
            kinds = []
            for sh in shapes:
                t = sh.get("texture")
                if t in (None, "", "none") or sh.get("kind") not in ("polygon", "ellipse"):
                    sh.pop("texture", None); sh.pop("texture_meaning", None)
                    continue
                if t not in kinds:
                    if len(kinds) >= cap:
                        sh.pop("texture", None); sh.pop("texture_meaning", None)
                        continue
                    kinds.append(t)
            labels = []
            for lb in it.get("labels", []) if isinstance(it.get("labels"), list) else []:
                if isinstance(lb, dict) and isinstance(lb.get("segments"), str):
                    lb["segments"] = [{"text": lb["segments"]}]
                if isinstance(lb, dict) and inside(lb.get("anchor")) and seg_ok(lb.get("segments")):
                    labels.append(lb)
            ras = [r for r in (it.get("right_angles") or []) if isinstance(r, dict) and inside(r.get("corner"))]
            items.append({"type": "figure", "number": it.get("number") or None, "shapes": shapes,
                          "kind": it.get("kind") if it.get("kind") in ("diagram", "artwork") else "diagram",
                          "labels": labels, "right_angles": ras})
    return {"status": scene.get("status", "ok"), "status_reason": scene.get("status_reason", ""),
            "title": str(scene.get("title", ""))[:120], "description": str(scene.get("description", "")), "items": items}
