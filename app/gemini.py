"""Gemini as the planner (for comparison against Claude): the same instructions, plan format and checks.

Gemini works natively in coordinates normalised to 0-1000, so it is asked for those and the plan is scaled back
to the image's pixels; everything after that (validation, the one check-back, tracing, layout) is shared.
"""
import base64, json, time, logging, hashlib
import httpx

log = logging.getLogger(__name__)
URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
RETRY_STATUS = {429, 500, 502, 503, 504}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _scale_scene(scene, fx, fy):
    """Multiply every coordinate in a plan by (fx, fy); radii likewise. Anything malformed is left as it is
    (or dropped) so validate_scene can reject it cleanly instead of this crashing."""
    def pt(p):
        if isinstance(p, (list, tuple)) and len(p) >= 2 and _num(p[0]) and _num(p[1]):
            return [p[0] * fx, p[1] * fy]
        return p
    if not isinstance(scene, dict):
        return scene
    items = scene.get("items")
    if not isinstance(items, list):
        scene["items"] = items = []
    scene["items"] = items = [it for it in items if isinstance(it, dict)]
    for it in items:
        shapes = it.get("shapes")
        if isinstance(shapes, list):
            it["shapes"] = shapes = [sh for sh in shapes if isinstance(sh, dict)]
        else:
            it["shapes"] = shapes = []
        for sh in shapes:
            if isinstance(sh.get("points"), list):
                sh["points"] = [pt(p) for p in sh["points"]]
            for k in ("center", "seed"):
                if sh.get(k):
                    sh[k] = pt(sh[k])
            r = sh.get("radius")
            if _num(r):
                sh["radius"] = [r * fx, r * fy]
            elif isinstance(r, (list, tuple)) and r and all(_num(x) for x in r):
                sh["radius"] = [r[0] * fx, r[1] * fy] if len(r) >= 2 else [r[0] * fx]
        labels = it.get("labels")
        for lb in labels if isinstance(labels, list) else []:
            if isinstance(lb, dict) and lb.get("anchor"):
                lb["anchor"] = pt(lb["anchor"])
        ras = it.get("right_angles")
        for ra in ras if isinstance(ras, list) else []:
            if isinstance(ra, dict) and ra.get("corner"):
                ra["corner"] = pt(ra["corner"])
    return scene


def _key():
    from app import settings
    k = settings.get("gemini_key")
    if not k:
        raise RuntimeError("No Gemini key is saved (Admin, Gemini key).")
    return k


def _post(client, model, body):
    waits = [5, 15, 45]
    for i in range(len(waits) + 1):
        try:
            r = client.post(URL.format(model=model), json=body, headers={"x-goog-api-key": _key()})
        except httpx.TransportError as e:
            if i == len(waits):
                raise RuntimeError(f"Gemini API unreachable: {e}") from e
            time.sleep(waits[i]); continue
        if r.status_code in RETRY_STATUS and i < len(waits):
            time.sleep(waits[i]); continue
        return r
    return r


class CutOff(RuntimeError):
    pass


def _json_request(client, model, system, parts, schema, history=None, max_tokens=65536, level=None):
    """One structured call. Tries the documented ways to attach a JSON schema in turn, since the field names
    have changed between API versions. Returns (parsed JSON, model content, usage)."""
    contents = (history or []) + [{"role": "user", "parts": parts}]
    variants = [
        {"responseFormat": {"text": {"mimeType": "application/json", "schema": schema}}},
        {"responseMimeType": "application/json", "responseJsonSchema": schema},
        {"responseMimeType": "application/json"},
    ]
    last = None
    for gc in variants:
        from app import settings
        level = level or settings.get("gemini_thinking") or "high"
        body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                "generationConfig": dict(gc, maxOutputTokens=max_tokens, thinkingConfig={"thinkingLevel": level})}
        r = _post(client, model, body)
        if r.status_code == 400 and "maxOutputTokens" in r.text and max_tokens > 32768:
            return _json_request(client, model, system, parts, schema, history, 32768, level)
        if r.status_code == 400:
            last = r.text[:800]
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Gemini API error {r.status_code}: {r.text[:800]}")
        msg = r.json()
        cand = (msg.get("candidates") or [{}])[0]
        content = cand.get("content") or {}
        text = "".join(p.get("text", "") for p in content.get("parts", []) if not p.get("thought"))
        if cand.get("finishReason") == "MAX_TOKENS":
            raise CutOff("Gemini's plan was cut off (too long for one page).")
        u = msg.get("usageMetadata") or {}
        usage = {"input_tokens": int(u.get("promptTokenCount") or 0) - int(u.get("cachedContentTokenCount") or 0),
                 "output_tokens": int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0),
                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": int(u.get("cachedContentTokenCount") or 0)}
        t = text.strip()
        if t.startswith("```"):
            t = t.strip("`").split("\n", 1)[1] if "\n" in t else t
        plan = None
        try:
            plan = json.loads(t)
        except ValueError:
            s, e = t.find("{"), t.rfind("}")
            if s >= 0 and e > s:
                try:
                    plan = json.loads(t[s:e + 1])
                except ValueError:
                    plan = None
        if not isinstance(plan, dict):
            raise RuntimeError("Gemini did not return a plan as JSON")
        return plan, content, usage
    raise RuntimeError(f"Gemini API rejected the request: {last}")


def _add(a, b):
    for k, v in b.items():
        a[k] = a.get(k, 0) + v
    return a


def classify(client, model, data, purpose):
    from app import prompt as P, ai
    key = "cls-" + hashlib.sha256(json.dumps([model, ai.PLAN_VERSION, P.CLASSIFY_SYSTEM, P.TOPIC_HELP, purpose,
                                              hashlib.sha256(data.encode()).hexdigest()]).encode()).hexdigest()
    cached = ai._plan_cache_get(key)
    if isinstance(cached, list):
        return cached, {}
    schema = {"type": "object", "properties": {"topics": {"type": "array", "items": {"type": "string",
              "enum": list(P.TOPICS)}, "description": P.CLASSIFY_TOOL["input_schema"]["properties"]["topics"]["description"]}},
              "required": ["topics"]}
    try:
        out, _, usage = _json_request(client, model, P.CLASSIFY_SYSTEM,
                                      [{"text": f"Customer's purpose: {purpose or '(none given)'}\nReport the kinds of content."},
                                       {"inline_data": {"mime_type": "image/png", "data": data}}], schema, max_tokens=4000)
        topics = [t for t in out.get("topics", []) if t in P.TOPICS]
        if topics:
            ai._plan_cache_put(key, topics)
            return topics, dict(usage, calls=1)
    except Exception:
        log.warning("Gemini page classification failed; sending every guideline", exc_info=True)
    return None, {}


def read_page(image_path, purpose="", feedback="", previous=None, expert="", history="", rules=None,
              personal=False, subjects=""):
    import cv2
    from app import ai, prompt as P
    model = ai.current_model()
    h, w = cv2.imread(image_path).shape[:2]
    data = base64.standard_b64encode(open(image_path, "rb").read()).decode()
    if previous is not None:              # the previous plan in Gemini's 0-1000 coordinates
        previous = _scale_scene(json.loads(json.dumps({k: v for k, v in previous.items() if not k.startswith("_")})),
                                1000.0 / w, 1000.0 / h)
    text = ai.request_text(w, h, purpose, feedback, previous, expert, history, coords="norm1000",
                           personal=personal, subjects=subjects)
    revision = previous is not None and bool(feedback)
    with httpx.Client(timeout=900) as client:
        topics, used = classify(client, model, data, purpose)
        used = _add({"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
                     "cache_read_input_tokens": 0, "calls": 0}, used)
        system = P.build_system(topics, revision=revision, rules=rules, flavor="gemini", personal=personal)
        guidelines = {"topics": topics if topics is not None else "all (first look failed)",
                      "sections": P.modules_for(topics, revision)}
        key = hashlib.sha256(json.dumps([model, ai.PLAN_VERSION, system, text, hashlib.sha256(data.encode()).hexdigest()])
                             .encode()).hexdigest()
        cached = ai._plan_cache_get(key)
        if cached is not None:
            scene = ai.validate_scene(_scale_scene(json.loads(json.dumps(cached)), w / 1000.0, h / 1000.0), w, h)
            scene["_usage"] = dict(used, plan_reused=1)
            scene["_guidelines"] = dict(guidelines, model=model, usage=dict(used), cost=0.0)
            return scene
        schema = ai.STRICT_TOOL["input_schema"]
        parts = [{"text": text}, {"inline_data": {"mime_type": "image/png", "data": data}}]
        try:
            raw, content, usage = _json_request(client, model, system, parts, schema)
        except CutOff:
            # It thought until the output limit ran out: ask again with less thinking rather than fail the page.
            guidelines["thinking"] = "medium (high ran out of room)"
            raw, content, usage = _json_request(client, model, system, parts, schema, level="medium")
        except RuntimeError as e:
            if "as JSON" not in str(e):
                raise
            guidelines["retried"] = "plan was not JSON"
            raw, content, usage = _json_request(client, model, system, parts, schema)
        _add(used, dict(usage, calls=1))
        scene = ai.validate_scene(_scale_scene(json.loads(json.dumps(raw)), w / 1000.0, h / 1000.0), w, h)
        problems = ai.plan_problems(scene)
        if problems:
            # One look back, as with Claude: send the problems and take the corrected plan.
            hist = [{"role": "user", "parts": parts}, {"role": "model", "parts": content.get("parts") or [{"text": json.dumps(raw)}]}]
            try:
                raw2, _, usage2 = _json_request(client, model, system, [{"text": "Please check the plan against the page: "
                                                + " ".join(problems) + " Fix what is wrong and return the complete plan "
                                                "again; if it is already right, return it unchanged."}], schema, history=hist)
                _add(used, dict(usage2, calls=1))
                raw = raw2
                scene = ai.validate_scene(_scale_scene(json.loads(json.dumps(raw)), w / 1000.0, h / 1000.0), w, h)
            except Exception:
                log.warning("Gemini check-back failed; keeping the first plan", exc_info=True)
        scene["_usage"] = used
        scene["_raw"] = {"stop_reason": "gemini", "input": raw}
        scene["_guidelines"] = dict(guidelines, model=model, usage=dict(used), cost=round(ai.usage_cost(model, used), 4))
        if not ai.plan_problems(scene):
            ai._plan_cache_put(key, raw)
        return scene
