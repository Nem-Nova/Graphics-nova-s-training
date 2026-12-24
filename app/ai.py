"""AI vision step: one page image -> tactile "scene" (see app/convert.py).

Calls the Claude Messages API with the image and forces a structured answer
through a tool schema. Coordinates come back in pixels of the image we send.
"""
from __future__ import annotations
import base64, logging, math, json, os, threading, time
import httpx

API_URL = "https://api.anthropic.com/v1/messages"
log = logging.getLogger('nova.ai')
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
MODELS = {"claude-sonnet-5-5": "Claude Sonnet 5.5", "claude-opus-5-5": "Claude Opus 5.5",
          "claude-fable-5-2": "Claude Fable 5.2", "gemini-4-neon": "Gemini 4 Neon (Google)"}


def current_model() -> str:
    """The model chosen on the admin page, else the server's CLAUDE_MODEL."""
    try:
        from app import settings
        m = settings.get("ai_model")
        if m in MODELS:
            return m
    except Exception:
        pass
    return MODEL
MAX_SIDE = 2576          # Claude 4.7 and later: high-resolution image tier
MAX_VISUAL_TOKENS = 4784  # one token per 28x28 patch; the API shrinks anything bigger, moving coordinates
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}   # long edge we send; coordinates are in this image's pixels

GRAPH_TYPES = ["none", "number_line", "coordinate_plane", "line_graph", "bar_graph", "histogram", "scatter_plot",
               "circle_graph", "box_plot", "line_plot", "pictograph", "clock", "spinner", "thermometer", "ruler",
               "protractor", "geometry", "three_d", "net", "venn", "map", "chemistry", "circuit", "physics",
               "biology", "flow_chart", "timeline", "table", "other"]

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
            "declined_changes": {"type": "string", "description": "Only when revising for a customer's change request: one or two plain sentences to the customer naming any part of the request you did not do because it is outside what a change request can do (see CHANGE REQUESTS), and suggesting they upload that material as its own order. Empty if you did everything asked."},
            "title": {"type": "string", "description": "Short title (the worksheet or picture title)."},
            "description": {"type": "string", "description": "Plain-language description of what the tactile version shows, for the customer's proof (2-5 sentences). Present tense, objective, general first then details, the page's own terms; for graphs say the graph type, axes and their ranges, and the data. Never give away an answer to a question on the page."},
            "items": {"type": "array", "description": "Everything to keep, in reading order.", "items": {
                "type": "object", "required": ["type"],
                "properties": {
                    "type": {"type": "string", "enum": ["text", "figure"]},
                    "segments": SEGMENTS,
                    "number": {"type": "string", "description": "Problem/figure number exactly as printed, e.g. '3)'."},
                    "kind": {"type": "string", "enum": ["diagram", "artwork"], "description": "artwork = a child's or hand-made drawing or painting."},
                    "graph_type": {"type": "string", "enum": GRAPH_TYPES,
                                   "description": "What kind of figure this is; it decides braille rules such as the numeric indicator."},
                    "measure": {"type": "boolean", "description": "True only if the reader must measure this drawing with a ruler or protractor."},
                    "view": {"type": "string", "enum": ["flat", "front", "side", "top", "cross_section", "perspective"],
                             "description": "How the drawing shows its subject. 'perspective' (a 3-D view showing more than one face) only for a geometry solid whose depth is the point (a prism, a pyramid); everything else, including cross-sections and stacks of cubes, is drawn as a flat 2-D view."},
                    "shapes": {"type": "array", "items": {"type": "object", "required": ["kind"], "properties": {
                        "kind": {"type": "string", "enum": ["line", "polyline", "polygon", "arrow", "ellipse", "point"]},
                        "points": {"type": "array", "items": POINT, "description": "Vertices in image pixels. For an arrow, the last point is the tip. Empty for an ellipse or point."},
                        "center": POINT, "radius": POINT,
                        "weight": {"type": "string", "enum": ["bold", "main", "detail", "grid"],
                                   "description": "bold = plotted data lines (strongest); main = outlines, axes; detail = inner/secondary lines, tick marks; grid = grid lines (weakest)."},
                        "style": {"type": "string", "enum": ["solid", "dashed", "dotted"]},
                        "filled": {"type": "boolean"},
                        "arrowhead": {"type": "string", "enum": ["solid", "open"], "description": "Arrows only. open for chemical arrows."},
                        "arrow_ends": {"type": "string", "enum": ["end", "both"], "description": "Arrows only. both = arrowheads at both ends (axes, number lines that print them)."},
                        "symbol": {"type": "string", "enum": ["filled_circle", "open_circle", "square", "triangle"], "description": "Point symbols only."},
                        "meaning": {"type": "string", "description": "For a line style or point symbol that stands for something (e.g. 'boys', 'hidden edge', 'river', 'city'), 1-4 words for the key. Empty otherwise."},
                        "texture": {"type": "string", "enum": ["none", "solid", "dots", "horizontal", "vertical",
                                                                "diagonal", "diagonal_wide", "grid"],
                                    "description": "Area texture for a polygon or ellipse; 'none' for outline only."},
                        "texture_meaning": {"type": "string", "description": "What this texture stands for, 1-4 words, for the key (e.g. 'shaded part', 'land', 'boys'). Empty if a label inside the area already says it."},
                        "trace": {"type": "string", "enum": ["none", "area", "land"],
                                  "description": "Polygons only: let the program trace the exact printed outline from the picture. 'area' = the printed area of one colour that contains seed (a colour region on a map, a painted organ or body); 'land' = seed is a point in the sea or plain background, and the outline is everything that background doesn't reach inside the figure (all coastlines of a map, a body on white paper). 'none' to use points as given. Still give rough points."},
                        "seed": {**POINT, "description": "A pixel well inside the area ('area') or inside the sea or background ('land'), away from lines and lettering. [] when trace is 'none'."}}}},
                    "right_angles": {"type": "array", "items": {"type": "object", "properties": {"corner": POINT}}},
                    "labels": {"type": "array", "items": {"type": "object", "required": ["segments", "anchor"], "properties": {
                        "segments": SEGMENTS,
                        "anchor": {**POINT, "description": "Point ON the thing the label names: a side's midpoint, inside an angle near its vertex, or on the object."},
                        "printed": {"type": "boolean", "description": "true only if these exact words, numbers or symbols are printed on the page for this thing. false if you are supplying them: an answer, a name for a blank the student fills in, a part or value the print doesn't name, or a name the customer gave."}}}},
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



def api_size(width: int, height: int, max_edge: int = MAX_SIDE, max_tokens: int = MAX_VISUAL_TOKENS):
    """The size the API would shrink an image to (Anthropic's reference rule). Sending exactly this size means the
    model's pixel coordinates are our pixel coordinates."""
    import math

    def fits(w, h):
        return (math.ceil(w / 28) * 28 <= max_edge and math.ceil(h / 28) * 28 <= max_edge
                and math.ceil(w / 28) * math.ceil(h / 28) <= max_tokens)
    if fits(width, height):
        return width, height
    if height > width:
        rh, rw = api_size(height, width, max_edge, max_tokens)
        return rw, rh
    aspect = width / height
    lo, hi = 1, width
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            lo = mid
        else:
            hi = mid
    return lo, max(round(lo / aspect), 1)


def prepare_image(path_in: str, path_out: str) -> tuple[int, int]:
    """Normalise an uploaded page image for the AI step; returns (w, h)."""
    import cv2
    img = cv2.imread(path_in, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("unreadable image")
    h, w = img.shape[:2]
    nw, nh = api_size(w, h)
    if (nw, nh) != (w, h):
        img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)
    cv2.imwrite(path_out, img)
    return img.shape[1], img.shape[0]


def usage_cost(model, u) -> float:
    """Dollars for one plan's tokens at the model's list price (cache writes 1.25x, reads 0.1x input)."""
    from app import config
    pin, pout = config.MODEL_PRICES.get(model, (config.AI_PRICE_IN, config.AI_PRICE_OUT))
    return (u.get("input_tokens", 0) * pin + u.get("output_tokens", 0) * pout
            + u.get("cache_creation_input_tokens", 0) * pin * 1.25 + u.get("cache_read_input_tokens", 0) * pin * 0.1) / 1e6


def classify_page(data: str, purpose: str, api_key: str, client, headers) -> tuple[list | None, dict]:
    """First look: which kinds of content the page holds, so only the guidelines it needs are sent with it.
    Returns (topics, usage); topics is None if the look failed, which sends every guideline."""
    from app import prompt as P
    import hashlib
    used = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0, "calls": 0}
    key = "cls-" + hashlib.sha256(json.dumps([current_model(), PLAN_VERSION, P.CLASSIFY_SYSTEM, P.TOPIC_HELP, purpose,
                                              hashlib.sha256(data.encode()).hexdigest()]).encode()).hexdigest()
    cached = _plan_cache_get(key)
    if isinstance(cached, list):
        return cached, used
    body = {"model": current_model(), "max_tokens": 2000, "system": P.CLASSIFY_SYSTEM, "tools": [P.CLASSIFY_TOOL],
            "tool_choice": {"type": "tool", "name": "describe_page"}, "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
                {"type": "text", "text": f"Customer's purpose: {purpose or '(none given)'}\nCall describe_page."}]}]}
    try:
        for _ in range(2):
            r = client.post(API_URL, json=body, headers=headers)
            if r.status_code == 400 and "thinking" in body:
                body.pop("thinking"); body["tool_choice"] = {"type": "auto"}   # a model that must think
                continue
            break
        if r.status_code >= 400:
            return None, used
        msg = r.json()
        for k in used:
            if k != "calls":
                used[k] += int((msg.get("usage") or {}).get(k) or 0)
        used["calls"] += 1
        for b in msg.get("content", []):
            if b.get("type") == "tool_use" and b.get("name") == "describe_page":
                topics = [t for t in (b.get("input") or {}).get("topics", []) if t in P.TOPICS]
                if topics:
                    _plan_cache_put(key, topics)
                    return topics, used
    except Exception:
        log.warning("page classification failed; sending every guideline", exc_info=True)
    return None, used


def request_text(w, h, purpose="", feedback="", previous=None, expert="", history="", coords="pixels",
                 personal=False, subjects=""):
    """The words sent with the picture: its size, the purpose, the order's history, expert instructions and,
    for a revision, the previous plan with the requested changes."""
    if coords == "pixels":
        text = f"Image size: {w} x {h} pixels.\n"
    else:
        text = ("Coordinates: give every x and y on a 0 to 1000 scale across the image (x from the left edge, "
                "y from the top edge), and radii on the same scale.\n")
    if personal:
        text += "Order type: a personal picture to enjoy by touch (see <personal_picture>).\n"
        if subjects:
            text += f"Who or what is in the picture, in the customer's words: {subjects}\n"
        text += f"What the customer wants from it: {purpose or '(not given)'}\n"
    else:
        text += f"Purpose given by the customer: {purpose or '(not given; keep what a student would need)'}\n"
    if history:
        text += f"\nEarlier in this order (oldest first):\n{history[:6000]}\n"
    if expert:
        text += ("\nINSTRUCTIONS FROM NOVA'S TRAINING'S TACTILE GRAPHICS EXPERT (a certified assistive technology "
                 "instructor who reads tactile graphics by touch). Follow them exactly; where they conflict with the "
                 f"general guidance or with the customer's earlier requests, they win:\n{expert}\n")
    if previous is not None:
        previous = {k: v for k, v in previous.items() if not k.startswith("_")}
        if expert and not feedback:
            text += ("\nYour previous plan is below. Revise it to follow the expert's instructions and keep everything "
                     f"else:\nPREVIOUS PLAN: {json.dumps(previous)[:60000]}\n")
        else:
            text += ("\nYour previous plan is below. The customer asked for these changes; revise the plan accordingly "
                     f"and keep everything else:\nCHANGES REQUESTED: {feedback}\nPREVIOUS PLAN: {json.dumps(previous)[:60000]}\n")
    text += ("\nCall submit_tactile_plan with the plan." if coords == "pixels" else
             "\nReturn the complete plan as JSON in the given format.")
    return text


def read_page(image_path: str, purpose: str = "", feedback: str = "", previous: dict | None = None,
              api_key: str | None = None, client: httpx.Client | None = None, expert: str = "",
              history: str = "", rules: list[str] | None = None, mode: str = "professional",
              subjects: str = "") -> dict:
    personal = mode == "personal"
    if current_model().startswith("gemini"):
        from app import gemini
        return gemini.read_page(image_path, purpose=purpose, feedback=feedback, previous=previous, expert=expert,
                                history=history, rules=rules, personal=personal, subjects=subjects)
    api_key = api_key or os.environ["ANTHROPIC_API_KEY"]
    import cv2
    h, w = cv2.imread(image_path).shape[:2]
    data = base64.standard_b64encode(open(image_path, "rb").read()).decode()
    text = request_text(w, h, purpose, feedback, previous, expert, history, personal=personal, subjects=subjects)
    from app import settings
    from app import prompt as P
    own = client is None
    client = client or httpx.Client(timeout=600)
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    topics, cls_used = classify_page(data, purpose, api_key, client, headers)
    full = P.build_system(topics, revision=previous is not None and bool(feedback), rules=rules, personal=personal)
    guidelines = {"topics": topics if topics is not None else "all (first look failed)",
                  "sections": P.modules_for(topics, previous is not None and bool(feedback))}
    system = full
    if settings.get("prompt_cache"):
        # The tool, instructions and house rules are identical on every call until a rule changes; cache them
        # for 5 minutes (prefix order: tools, then system), so further pages pay a small fraction for them.
        system = [{"type": "text", "text": full, "cache_control": {"type": "ephemeral"}}]
    # Same request, same plan: an identical picture with identical settings, instructions and house rules reuses
    # the plan made before (repeatable results, and a bad plan can be studied exactly as it was made).
    import hashlib
    key = hashlib.sha256(json.dumps([current_model(), PLAN_VERSION, full, text, hashlib.sha256(data.encode()).hexdigest()])
                         .encode()).hexdigest()
    cached = _plan_cache_get(key)
    if cached is not None:
        scene = validate_scene(cached, w, h)
        scene["_usage"] = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
                           "cache_read_input_tokens": 0, "calls": 0, "plan_reused": 1}
        scene["_raw"] = {"stop_reason": "reused", "input": cached}
        scene["_guidelines"] = guidelines
        if own:
            client.close()
        return scene
    body = {
        "model": current_model(), "max_tokens": 32000, "system": system,
        "tools": [STRICT_TOOL], "tool_choice": {"type": "auto"},
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
            {"type": "text", "text": text}]}],
    }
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
        used = dict(cls_used)
        checked, first = False, None
        for attempt in range(3):
            r = post()
            if r.status_code == 400 and body["tools"][0].get("strict"):
                # strict schema rejected by the API: fall back to the plain tool rather than fail the order
                body["tools"] = [SCENE_TOOL]
                r = post()
            if r.status_code >= 400:
                raise RuntimeError(f"Claude API error {r.status_code}: {r.text[:1500]}")
            msg = r.json()
            for k in used:
                if k != "calls":
                    used[k] += int((msg.get("usage") or {}).get(k) or 0)
            used["calls"] += 1
            if msg.get("stop_reason") == "max_tokens":
                raise RuntimeError("Claude's plan was cut off (too long for one page). Try splitting the page.")
            for block in msg.get("content", []):
                if block.get("type") == "tool_use" and block.get("name") == "submit_tactile_plan":
                    scene = validate_scene(block["input"], w, h)
                    problems = plan_problems(scene)
                    if problems and not checked:
                        # One look back: send the problems and take the corrected plan (or the same plan,
                        # if the print really is that way).
                        checked = True
                        body["messages"] = body["messages"][:1] + [
                            {"role": "assistant", "content": msg["content"]},
                            {"role": "user", "content": [
                                {"type": "tool_result", "tool_use_id": block["id"],
                                 "content": "Please check the plan against the page: " + " ".join(problems)
                                 + " Fix what is wrong and call submit_tactile_plan again with the complete plan; "
                                   "if the plan is already right, submit it unchanged."}]}]
                        first = scene
                        break
                    scene["_usage"] = used
                    scene["_raw"] = {"stop_reason": msg.get("stop_reason"), "input": block["input"]}
                    scene["_guidelines"] = dict(guidelines, model=current_model(), usage=dict(used),
                                                cost=round(usage_cost(current_model(), used), 4))
                    if not plan_problems(scene):
                        _plan_cache_put(key, block["input"])
                    return scene
            else:
                block = None
            if block is not None:
                continue
            # The model answered in text instead of calling the tool: ask once more.
            body["messages"] = body["messages"][:1] + [
                {"role": "assistant", "content": msg.get("content") or [{"type": "text", "text": "(no answer)"}]},
                {"role": "user", "content": "Please call submit_tactile_plan now with the full plan."}]
    finally:
        if own:
            client.close()
    if first is not None:                  # the check-back call failed to answer: keep the first plan
        first["_usage"] = used
        return first
    raise RuntimeError("AI did not return a plan")


# Bump when the instructions change in a way that should make old stored plans stale (the instruction text is
# part of the key anyway; this is for code changes that alter what a plan means).
PLAN_VERSION = 4


def _plan_cache_dir():
    from app import config
    d = os.path.join(config.DATA_DIR, "plan_cache")
    os.makedirs(d, exist_ok=True)
    return d


def _plan_cache_get(key):
    try:
        return json.load(open(os.path.join(_plan_cache_dir(), key + ".json")))
    except Exception:
        return None


CURRENT_ORDER = threading.local()     # set by the converter, so saved readings can be deleted with their order


def _plan_cache_put(key, plan):
    try:
        oid = getattr(CURRENT_ORDER, "oid", None)
        if oid:
            from app import jobs
            d = jobs.order_dir(oid)
            if os.path.isdir(d):
                with open(os.path.join(d, "plan_keys.txt"), "a") as f:
                    f.write(key + "\n")
        path = os.path.join(_plan_cache_dir(), key + ".json")
        tmp = path + ".tmp"
        json.dump(plan, open(tmp, "w"))
        os.replace(tmp, path)
    except Exception:
        log.warning("could not store plan", exc_info=True)


LABELLED_TYPES = {"number_line", "coordinate_plane", "line_graph", "bar_graph", "histogram", "scatter_plot",
                  "circle_graph", "box_plot", "line_plot", "pictograph", "clock", "thermometer", "ruler", "protractor",
                  "map", "chemistry", "circuit", "physics", "biology", "flow_chart", "timeline", "table", "venn"}


def plan_problems(scene: dict) -> list[str]:
    """Things a finished plan should almost never have; checked once with the model before drawing."""
    out = []
    figs = [it for it in scene.get("items", []) if it.get("type") == "figure"]
    for n, it in enumerate(figs, 1):
        if it.get("view") == "perspective" and it.get("graph_type") not in ("geometry", "three_d", "net"):
            out.append(f"Figure {n} is drawn in perspective (3-D). Draw it as a flat 2-D view instead: a cross-section "
                       "drawn as a block shows only its front face, with the layers and parts in their real shapes.")
        if it.get("kind") == "artwork" or it.get("graph_type") not in LABELLED_TYPES:
            continue
        if len(it.get("shapes", [])) >= 3 and not it.get("labels"):
            out.append(f"Figure {n} ({it.get('graph_type')}) has no labels at all. Every word, number, letter "
                       "and formula printed in or beside the drawing must be a label anchored at its place.")
    coins = ("penny", "nickel", "dime", "quarter", "half dollar", "dollar coin")
    for n, it in enumerate(figs, 1):
        names = " ".join(" ".join((sg.get("text") or "") for sg in lb.get("segments", [])).lower()
                         for lb in it.get("labels", []))
        circles = sum(1 for sh in it.get("shapes", []) if sh.get("kind") == "ellipse")
        if circles >= 2 and any(c in names for c in coins):
            out.append(f"Figure {n} draws coins. Never draw coins or bills (BANA 6.4): write them in words instead.")
    return out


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


SHAPE_KINDS = ("line", "polyline", "polygon", "arrow", "ellipse", "point")
POINT_SYMBOLS = ("filled_circle", "open_circle", "square", "triangle")
TEXTURES = ("solid", "dots", "horizontal", "vertical", "diagonal", "diagonal_wide", "grid")


def _num(v):
    """A finite number, or None. Accepts numbers written as text ("12.5")."""
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        try:
            v = float(v.strip())
        except ValueError:
            return None
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


def _str(v, limit=2000):
    if isinstance(v, bool) or v is None:
        return ""
    if isinstance(v, (int, float)):
        return "" if isinstance(v, float) and not math.isfinite(v) else (str(int(v)) if v == int(v) else str(v))
    if not isinstance(v, str):
        return ""
    v = "".join(ch for ch in v if ch in "\n\t" or (ord(ch) >= 32 and not 0x202a <= ord(ch) <= 0x202e
                                                   and ch not in "\ufeff\u200b"))
    return v.strip()[:limit]


def _segments(v, limit=2000):
    """Clean text segments: [{"text": str, "mathml": str}] with something in them, or []."""
    if isinstance(v, str):
        v = [{"text": v}]
    if isinstance(v, dict):
        v = [v]
    out = []
    for sg in v if isinstance(v, list) else []:
        if isinstance(sg, str):
            sg = {"text": sg}
        if not isinstance(sg, dict):
            continue
        text, mathml = _str(sg.get("text"), limit), _str(sg.get("mathml"), 4000)
        if not mathml.lstrip().startswith("<math"):
            mathml = ""
        if text or mathml:
            out.append({"text": text, "mathml": mathml})
    return out


def validate_scene(scene: dict, w: int, h: int) -> dict:
    """Rebuild the AI's plan from checked values: wrong types, missing fields, NaN or far-off coordinates
    and junk text are dropped part by part instead of failing the whole page."""
    scene = _unstring(scene) if isinstance(scene, (dict, str)) else {}
    if not isinstance(scene, dict):
        scene = {}

    def pt(p):
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            return None
        x, y = _num(p[0]), _num(p[1])
        if x is None or y is None or not (-0.05*w <= x <= 1.05*w and -0.05*h <= y <= 1.05*h):
            return None
        return [x, y]

    items = []
    raw_items = scene.get("items") if isinstance(scene.get("items"), list) else []
    for it in raw_items[:400]:
        if not isinstance(it, dict):
            continue
        if it.get("type") == "text":
            segs = _segments(it.get("segments"))
            if segs:
                items.append({"type": "text", "segments": segs})
            continue
        if it.get("type") != "figure":
            continue
        shapes = []
        for sh in (it.get("shapes") if isinstance(it.get("shapes"), list) else [])[:3000]:
            if not isinstance(sh, dict) or sh.get("kind") not in SHAPE_KINDS:
                continue
            style = sh.get("style") if sh.get("style") in ("solid", "dashed", "dotted") else \
                ("dashed" if sh.get("dashed") is True else "solid")
            out = {"kind": sh["kind"], "weight": sh.get("weight") if sh.get("weight") in ("bold", "main", "detail", "grid")
                   else "main", "style": style, "filled": sh.get("filled") is True}
            meaning = _str(sh.get("meaning"), 60)
            if meaning:
                out["meaning"] = meaning
            if sh["kind"] == "arrow":
                out["arrowhead"] = "open" if sh.get("arrowhead") == "open" else "solid"
                out["arrow_ends"] = "both" if sh.get("arrow_ends") == "both" else "end"
            if sh["kind"] == "point":
                c = pt(sh.get("center"))
                if c is None:
                    ps = sh.get("points") if isinstance(sh.get("points"), list) else []
                    c = pt(ps[0]) if ps else None
                if c is None:
                    continue
                out.update(center=c, symbol=sh.get("symbol") if sh.get("symbol") in POINT_SYMBOLS else "filled_circle")
                shapes.append(out)
                continue
            if sh["kind"] == "ellipse":
                c = pt(sh.get("center"))
                r = sh.get("radius")
                if isinstance(r, (int, float, str)) and not isinstance(r, bool):
                    r = [r, r]
                rx, ry = (_num(r[0]), _num(r[1])) if isinstance(r, (list, tuple)) and len(r) == 2 else (None, None)
                if c is None or rx is None or ry is None:
                    continue
                rx, ry = abs(rx), abs(ry)
                if rx < 0.5 or ry < 0.5 or rx > 1.1*max(w, h) or ry > 1.1*max(w, h):
                    continue
                out.update(center=c, radius=[rx, ry])
            else:
                pts = [q for q in (pt(p) for p in (sh.get("points") if isinstance(sh.get("points"), list) else [])[:5000])
                       if q is not None]
                seed = pt(sh.get("seed"))
                if sh["kind"] == "polygon" and sh.get("trace") in ("area", "land") and seed is not None:
                    out.update(trace=sh["trace"], seed=seed)
                    if len(pts) < 3:                 # traced from the seed alone: a stand-in until it is traced
                        pts = [[seed[0]-5, seed[1]-5], [seed[0]+5, seed[1]-5], [seed[0]+5, seed[1]+5]]
                if len(pts) < 2:
                    continue
                out["points"] = pts
            tex = sh.get("texture")
            if tex in TEXTURES and out["kind"] in ("polygon", "ellipse"):
                out["texture"] = tex
                meaning = _str(sh.get("texture_meaning"), 60)
                if meaning:
                    out["texture_meaning"] = meaning
            shapes.append(out)
        if not shapes:
            continue
        # textures: at most 5 kinds per figure (3 for artwork), BANA 3.2.2 / 11.4.2
        kind = it.get("kind") if it.get("kind") in ("diagram", "artwork") else "diagram"
        cap = 3 if kind == "artwork" else 5
        kinds = []
        for sh in shapes:
            t = sh.get("texture")
            if t and t not in kinds:
                if len(kinds) >= cap:
                    sh.pop("texture", None); sh.pop("texture_meaning", None)
                    continue
                kinds.append(t)
        labels = []
        for lb in (it.get("labels") if isinstance(it.get("labels"), list) else [])[:300]:
            if not isinstance(lb, dict):
                continue
            a, segs = pt(lb.get("anchor")), _segments(lb.get("segments"), 300)
            if a is not None and segs:
                labels.append({"segments": segs, "anchor": a, "printed": lb.get("printed") is not False})
        ras = []
        for r in (it.get("right_angles") if isinstance(it.get("right_angles"), list) else [])[:100]:
            c = pt(r.get("corner")) if isinstance(r, dict) else None
            if c is not None:
                ras.append({"corner": c})
        # BANA 3.2.2 / 11.4.2: at most 5 line styles and 5 point symbols that carry meaning (3 for artwork)
        for key, name in ((lambda sh: (sh["weight"], sh["style"]), "line"), (lambda sh: sh.get("symbol"), "point")):
            seen = []
            for sh in shapes:
                if not sh.get("meaning") or (name == "point") != (sh["kind"] == "point"):
                    continue
                k = key(sh)
                if k not in seen:
                    if len(seen) >= cap:
                        sh.pop("meaning", None)
                        continue
                    seen.append(k)
        gt = it.get("graph_type") if it.get("graph_type") in GRAPH_TYPES else "none"
        items.append({"type": "figure", "number": _str(it.get("number"), 80) or None, "shapes": shapes,
                      "kind": kind, "labels": labels, "right_angles": ras, "graph_type": gt,
                      "measure": it.get("measure") is True,
                      "view": it.get("view") if it.get("view") in ("flat", "front", "side", "top", "cross_section",
                                                                    "perspective") else "flat"})
    status = scene.get("status") if scene.get("status") in ("ok", "simplified", "not_workable") else "ok"
    return {"status": status, "status_reason": _str(scene.get("status_reason"), 1000),
            "declined_changes": _str(scene.get("declined_changes"), 600),
            "title": _str(scene.get("title"), 120), "description": _str(scene.get("description"), 4000),
            "items": items}
