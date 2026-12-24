"""Background worker: uploaded pages -> AI reading -> refined tactile PDF + proof previews."""
from __future__ import annotations
import json, logging, time, os, queue, shutil, subprocess, threading, traceback
from app import config, db, emails, formats, mailer
from app.ai import prepare_image, read_page
from app.braille import TEXT_NAMES
from app.convert import refine_scene, build_pdf, previews, foreign_text_share
from app.pricing import order_price_cents

log = logging.getLogger("jobs")
_q: "queue.Queue[str]" = queue.Queue()
_started = False

# Tests swap this for a stand-in so no real API call is made.
AI_READ = read_page


def order_dir(oid):
    return os.path.join(config.DATA_DIR, "orders", oid)


def enqueue(oid):
    _q.put(oid)


def enqueue_later(seconds, oid):
    tm = threading.Timer(max(1, seconds), _q.put, args=(oid,))
    tm.daemon = True
    tm.start()


def start():
    global _started
    if _started:
        return
    _started = True
    for o in db.all_("SELECT id, ai_wait_until, starts FROM orders WHERE status IN ('queued','processing','revising')"):
        if (o.get("starts") or 0) >= 3:       # it brought the service down 3 times: stop retrying it
            db.update_order(o["id"], status="failed", starts=0,
                            error="The service stopped 3 times while converting this order (probably out of memory).")
            try:
                from app import notify
                notify.send("failed", f"Order {o['id']} was stopped after it crashed the service 3 times.",
                            url=notify.order_url(o["id"]))
            except Exception:
                pass
            continue
        wait = (o.get("ai_wait_until") or 0) - time.time()
        if wait > 0:
            enqueue_later(wait, o["id"])
        else:
            _q.put(o["id"])
    for i in range(max(1, config.WORKERS)):          # several orders convert at once
        threading.Thread(target=_loop, daemon=True, name=f"converter-{i}").start()


def workers_alive() -> bool:
    """False if the converter threads have stopped (or were never started, as in tests that don't start them)."""
    if not _started:
        return True
    return any(t.name.startswith("converter-") and t.is_alive() for t in threading.enumerate())


_active = set()
_active_lock = threading.Lock()


def _loop():
    while True:
        oid = _q.get()
        with _active_lock:                     # never convert the same order in two workers at once
            if oid in _active:
                threading.Timer(15, _q.put, args=(oid,)).start()
                continue
            _active.add(oid)
        try:
            _run(oid)
        except Exception:                      # a broken alert must never stop this worker for good
            log.error("worker error on %s:\n%s", oid, traceback.format_exc())
            with _active_lock:
                _active.discard(oid)


def _run(oid):
    """Convert one order; on a crash, mark it failed (or keep a paid order paid) and alert the owner."""
    if True:
        db.run("UPDATE orders SET starts=COALESCE(starts,0)+1 WHERE id=?", oid)
        try:
            process(oid)
        except Exception:
            log.error("order %s failed:\n%s", oid, traceback.format_exc())
            before = (db.one("SELECT status_before FROM orders WHERE id=?", oid) or {}).get("status_before")
            err = traceback.format_exc()[-2000:]
            cur = db.one("SELECT * FROM orders WHERE id=?", oid) or {}
            busy = ("queued", "processing", "revising")
            if before == "paid":               # an admin re-run of a paid order broke: the customer keeps what they had
                db.update_order_if(oid, busy, status="paid", error=err, admin_instruction=None,
                                   admin_mode=None, admin_notify=0, status_before=None)
                db.add_message(oid, "claude", "The new conversion failed with a technical error, so the order "
                               "keeps its earlier files. See Error below.")
            elif cur.get("status") == "revising" and _has_proof(oid, cur):
                # a change request broke: keep the proof the customer already had, so they can still pay for it
                db.update_order_if(oid, busy, status="proof", error=err, admin_instruction=None,
                                   admin_mode=None, admin_notify=0, status_before=None)
                db.add_message(oid, "claude", "We couldn't make the changes because of a technical problem. "
                               "Your earlier proof is unchanged.")
            else:
                db.update_order_if(oid, busy, status="failed", error=err, admin_instruction=None,
                                   admin_mode=None, admin_notify=0, status_before=None)
            o = db.one("SELECT * FROM orders WHERE id=?", oid)
            if o and o["status"] == "failed" and o.get("email") and not o.get("admin_mode"):
                mailer.send(o["email"], "We had a problem with your tactile graphics order",
                            emails.customer_failed(f"{config.PUBLIC_URL}/o/{oid}?t={o['token']}"))
            if o:
                subject, body = emails.owner_failed(o)
                mailer.send(config.NOTIFY_EMAIL, subject, body)
                from app import notify
                notify.send("failed", f"Order {oid} failed to convert"
                            + (" (it was paid; the customer keeps the earlier files)" if o["status"] == "paid" else "")
                            + ". Details are on the order page.", url=notify.order_url(oid), test_order=bool(o.get("test")))
        finally:
            db.run("UPDATE orders SET starts=0 WHERE id=?", oid)   # it finished (well or not) without killing us
            with _active_lock:
                _active.discard(oid)


def drop_unprinted_labels(scene) -> list[str]:
    """School and work pages: remove figure labels the AI says aren't printed on the page (answers filled in,
    parts or values the print doesn't name). Returns the removed label texts."""
    gone = []
    for it in scene.get("items", []):
        if it.get("type") != "figure" or not it.get("labels"):
            continue
        keep = []
        for lb in it["labels"]:
            if lb.get("printed", True) is False:
                gone.append(" ".join((sg.get("text") or sg.get("mathml") or "") for sg in lb.get("segments", [])))
            else:
                keep.append(lb)
        it["labels"] = keep
    return gone


def _has_proof(oid, o) -> bool:
    d = order_dir(oid)
    return bool(o.get("price_cents")) and os.path.exists(os.path.join(d, "tactile.pdf")) \
        and os.path.isdir(os.path.join(d, "preview"))


AI_RETRY_MINUTES = [5, 10, 20, 30, 60, 60, 60, 60, 60, 60]   # about 7 hours of tries before giving up


def _ai_unavailable(oid, o, page_errors) -> bool:
    """Every page failed at the AI step (outage, empty credit, rate limit). Hold the order and try again
    later instead of failing it. Returns False once the retries are used up."""
    n = int(o.get("ai_retries") or 0)
    if n >= len(AI_RETRY_MINUTES):
        return False
    wait = AI_RETRY_MINUTES[n] * 60
    back = "revising" if o["status"] == "revising" else "queued"
    db.update_order_if(oid, ("queued", "processing", "revising"), status=back, ai_retries=n + 1,
                       ai_wait_until=time.time() + wait, error="\n".join(page_errors)[-4000:])
    from app import settings, notify
    first = not settings.get("ai_down_since")
    settings.set("ai_down_since", settings.get("ai_down_since") or time.time())
    if first:                                   # one alert per outage, not one per order
        mailer.send(config.NOTIFY_EMAIL, "The AI service is not answering: orders are waiting",
                    emails.owner_ai_down(page_errors))
        notify.send("failed", "The AI service is not answering, so new orders are waiting and will retry "
                    "on their own. Check the Gemini credit and status.", title="AI unavailable")
    enqueue_later(wait, oid)
    return True


def ai_recovered():
    from app import settings
    if settings.get("ai_down_since"):
        settings.set("ai_down_since", None)


def process(oid: str):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o or o["status"] not in ("queued", "processing", "revising"):
        return
    revising = o["status"] == "revising"
    expert = o.get("admin_instruction") or ""             # instructions typed by the admin, if this run is theirs
    admin_run = bool(o.get("admin_mode"))                 # started from the admin's "Work with Claude" box
    was_paid = admin_run and o.get("status_before") == "paid"
    history = ""
    if expert:
        history = "\n".join(f"- {m['role']}: {m['text'][:600]}" for m in db.messages(oid)[:-1]
                             if m["role"] in ("customer", "admin"))
    if (o.get("ai_wait_until") or 0) > time.time() + 5:          # woken early (a restart): wait the rest
        enqueue_later(o["ai_wait_until"] - time.time(), oid)
        return
    if not revising:                    # a change request keeps "revising", so a restart still knows it was one
        if not db.update_order_if(oid, ("queued", "processing"), status="processing"):
            return
    d = order_dir(oid)
    from app import ai as _ai_mod
    _ai_mod.CURRENT_ORDER.oid = oid
    pages = sorted(f for f in os.listdir(d) if f.startswith("src-") and f.endswith(".png"))
    scenes, pdfs, notes, reports = [], [], [], []
    page_errors = []
    brf_pages = []
    skipped = []                                   # pages left out: [{"page": n, "reason": "..."}]
    workable = 0
    mode_kw = {"mode": o.get("mode") or "professional", "subjects": o.get("subjects") or ""}
    for i, src in enumerate(pages, 1):
        prepared = os.path.join(d, f"ai-{i}.png")
        if not os.path.exists(prepared):
            prepare_image(os.path.join(d, src), prepared)
        scene_path = os.path.join(d, f"scene-{i}.json")
        previous = json.load(open(scene_path)) if (revising and os.path.exists(scene_path)) else None
        scene = None
        rules = db.active_rules()
        for attempt in range(2):                   # one bad page shouldn't sink the whole order
            try:
                if expert:
                    scene = AI_READ(prepared, purpose=o["purpose"] or "", feedback="", previous=previous,
                                    expert=expert, history=history, rules=rules, **mode_kw)
                else:
                    scene = AI_READ(prepared, purpose=o["purpose"] or "",
                                    feedback=(o["feedback"] or "") if revising else "", previous=previous,
                                    rules=rules, **mode_kw)
                break
            except Exception:
                log.warning("page %s of %s failed (attempt %s):\n%s", i, oid, attempt + 1, traceback.format_exc())
                page_errors.append(f"page {i}: {traceback.format_exc()[-600:]}")
        if scene is None:
            notes.append(f"Page {i}: we had a technical problem with this page, so it isn't included and you won't be charged for it.")
            skipped.append({"page": i, "reason": "We had a technical problem with this page."})
            continue
        raw = scene.pop("_raw", None)
        if raw is not None:
            json.dump(raw, open(os.path.join(d, f"raw-{i}.json"), "w"))
        u = scene.pop("_usage", None) or {}
        if u:
            cw, cr = int(u.get("cache_creation_input_tokens", 0)), int(u.get("cache_read_input_tokens", 0))
            from app import ai as _ai
            usd = _ai.usage_cost((scene.get("_guidelines") or {}).get("model") or _ai.current_model(), u)
            db.run("UPDATE orders SET ai_in=COALESCE(ai_in,0)+?, ai_out=COALESCE(ai_out,0)+?, "
                   "ai_cw=COALESCE(ai_cw,0)+?, ai_cr=COALESCE(ai_cr,0)+?, ai_usd=COALESCE(ai_usd,?)+? WHERE id=?",
                   int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0)), cw, cr,
                   _old_estimate(oid), usd, oid)
            from app import settings
            db.run("INSERT INTO ai_calls(created, oid, calls, input, output, cache_write, cache_read, cached) "
                   "VALUES(?,?,?,?,?,?,?,?)", time.time(), oid, int(u.get("calls", 1)), int(u.get("input_tokens", 0)),
                   int(u.get("output_tokens", 0)), cw, cr, 1 if settings.get("prompt_cache") else 0)
        base_path = os.path.join(d, f"base-{i}.json")       # how much content the page started with
        size = content_size(scene)
        customer_revision = revising and not expert
        if customer_revision and previous is not None and os.path.exists(base_path):
            base = json.load(open(base_path)).get("size", 0)
            if size > base * (1 + GROWTH_LIMIT) and size - base > GROWTH_MIN:
                log.info("order %s page %s: revision grew content %s -> %s, kept the previous version", oid, i, base, size)
                scene = previous
                scene["declined_changes"] = (
                    "We kept this page as it was: the changes asked for would add more than half again as much "
                    "content as the original page. We can change how a page is shown, but not add new material to it. "
                    "To get other material in braille, upload it as its own order.")
        elif not customer_revision:                  # the first conversion, or the admin's own changes: new baseline
            json.dump({"size": size}, open(base_path, "w"))
        declined = scene.get("declined_changes") if customer_revision else ""
        if declined:
            notes.append(f"Page {i}: {declined}")
        json.dump(scene, open(scene_path, "w"))
        scenes.append(scene)
        if scene["status"] == "not_workable" or not scene["items"]:
            notes.append(f"Page {i}: {scene.get('status_reason') or 'could not be made tactile.'}")
            skipped.append({"page": i, "reason": scene.get("status_reason") or "It couldn't be made into a clear tactile graphic."})
            continue
        share, scripts = foreign_text_share(scene, o["code"])
        if share > 0.5:                    # mostly in a language the chosen braille code can't write: don't charge
            why = (f"Its text is in {' and '.join(scripts)}, which the braille code you chose "
                   f"({TEXT_NAMES.get(o['code'], o['code'])}) can't write. Upload it again and choose that "
                   "language's braille code, or email info@novastraining.com.")
            scene["status"], scene["status_reason"] = "not_workable", why
            json.dump(scene, open(scene_path, "w"))
            notes.append(f"Page {i}: {why}")
            skipped.append({"page": i, "reason": why})
            continue
        workable += 1
        if mode_kw["mode"] != "personal":
            dropped = drop_unprinted_labels(scene)
            if dropped:
                log.info("order %s page %s: removed %s label(s) not printed on the page: %s", oid, i,
                         len(dropped), "; ".join(dropped)[:300])
                scene["_dropped_labels"] = dropped
                json.dump(scene, open(scene_path, "w"))      # the saved plan is what is drawn
        try:
            refined, rep = refine_scene(json.loads(json.dumps(scene)), prepared)
            pdf = os.path.join(d, f"out-{i}.pdf")
            if mode_kw["mode"] == "personal":
                refined["_personal"] = True
            res = build_pdf(refined, pdf, o["code"], o["math_code"], paper=o.get("paper") or "letter")
        except Exception:
            workable -= 1
            page_errors.append(f"page {i} layout: {traceback.format_exc()[-600:]}")
            notes.append(f"Page {i}: we had a technical problem with this page, so it isn't included and you won't be charged for it.")
            skipped.append({"page": i, "reason": "We had a technical problem with this page."})
            continue
        reports.append({"page": i, **rep, **{k: res[k] for k in ("pages", "min_clearance_mm")}})
        brf_pages += res.get("brf", [])
        notes += [f"Page {i}: {n}" for n in res["notes"]]
        if scene["status"] == "simplified" and scene.get("status_reason"):
            notes.append(f"Page {i} was simplified: {scene['status_reason']}")
        pdfs.append(pdf)

    if page_errors and not pdfs and not any(sc.get("status") == "not_workable" for sc in scenes):
        if not admin_run and _ai_unavailable(oid, o, page_errors):
            return
        raise RuntimeError("every page failed:\n" + "\n".join(page_errors))
    if not page_errors or pdfs:
        ai_recovered()
    BUSY = ("processing", "revising")
    if page_errors:
        db.update_order(oid, error="\n".join(page_errors)[-4000:])
    description = "\n\n".join(sc.get("description", "") for sc in scenes if sc.get("description"))
    _claude_reply(oid, scenes, notes, len(pdfs))
    if not pdfs and was_paid:                 # an admin retry of a paid order that didn't work: keep what they had
        db.update_order_if(oid, BUSY, status="paid", admin_instruction=None, admin_mode=None, admin_notify=0, status_before=None)
        return
    if not pdfs and revising and _has_proof(oid, o):    # the change request didn't work: keep the earlier proof
        db.update_order_if(oid, BUSY, status="proof", admin_instruction=None, admin_mode=None, admin_notify=0,
                           status_before=None, ai_retries=0, ai_wait_until=None)
        db.add_message(oid, "claude", "We couldn't make those changes clearly, so your earlier proof is unchanged. "
                       + " ".join(notes))
        return
    if not pdfs:
        if not db.update_order_if(oid, BUSY, status="not_workable", description=description, skipped=json.dumps(skipped),
                        status_reason=" ".join(notes) or "This picture can't be made into a clear tactile graphic.",
                        notes=json.dumps(notes), report=json.dumps(reports), source_pages=len(pages), workable_pages=0):
            return
        o = db.one("SELECT * FROM orders WHERE id=?", oid)
        db.update_order(oid, admin_instruction=None, admin_mode=None, admin_notify=0, status_before=None)
        if not admin_run or o.get("admin_notify"):
            mailer.send(o["email"], "We couldn't make a tactile graphic from your upload",
                        emails.not_workable(f"{config.PUBLIC_URL}/o/{oid}?t={o['token']}"))
        return
    final = os.path.join(d, "tactile.pdf")

    def combine(parts, out):
        if len(parts) == 1:
            shutil.copy(parts[0], out)
        else:
            subprocess.run(["pdfunite", *parts, out], check=True)
    combine(pdfs, final)
    try:                                              # embosser formats; never block the swell-paper proof
        combine([p[:-4] + "-viewplus.pdf" for p in pdfs], os.path.join(d, "tactile-viewplus.pdf"))
        combine([p[:-4] + "-lines.pdf" for p in pdfs], os.path.join(d, "tactile-lines.pdf"))
        formats.write_brf(brf_pages, os.path.join(d, "tactile.brf"))
        formats.make_index_zip(final, os.path.join(d, "tactile-lines.pdf"), os.path.join(d, "tactile.brf"),
                               os.path.join(d, "tactile-index.zip"), paper=o.get("paper") or "letter")
    except Exception:
        log.warning("embosser formats failed for %s:\n%s", oid, traceback.format_exc())
    prev = os.path.join(d, "preview")
    shutil.rmtree(prev, ignore_errors=True)
    n_tactile = len(previews(final, prev))
    notify = bool(o.get("admin_notify"))
    if was_paid:                    # fixing a paid order: new files, same payment, nothing to approve again
        db.update_order_if(oid, BUSY, status="paid", description=description, notes=json.dumps(notes),
                        report=json.dumps(reports), tactile_pages=n_tactile,
                        error=("\n".join(page_errors)[-4000:] or None),
                        admin_instruction=None, admin_mode=None, admin_notify=0, status_before=None)
        if notify:
            o = db.one("SELECT * FROM orders WHERE id=?", oid)
            mailer.send(o["email"], "Your updated tactile graphics are ready",
                        "We've updated your tactile graphics. Download the new files here:\n"
                        f"{config.PUBLIC_URL}/o/{oid}?t={o['token']}" + emails.SIGN)
        return
    if not db.update_order_if(oid, BUSY, status="proof", description=description, notes=json.dumps(notes),
                    report=json.dumps(reports), source_pages=len(pages), workable_pages=workable,
                    tactile_pages=n_tactile, price_cents=order_price_cents(workable),
                    error=("\n".join(page_errors)[-4000:] or None),
                    skipped=json.dumps(skipped) if skipped else None, partial_ok=0,
                    admin_instruction=None, admin_mode=None, admin_notify=0, status_before=None,
                    ai_retries=0, ai_wait_until=None, paypal_order_id=None):
        log.warning("order %s changed while converting (cancelled or paid by the admin); result not applied", oid)
        return
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if admin_run and not notify:    # the admin is refining it quietly; the customer hears nothing yet
        return
    mailer.send(o["email"], "Your tactile graphics proof is ready" if not skipped else
                "Your proof is ready: please check the pages we couldn't convert",
                emails.proof_ready(f"{config.PUBLIC_URL}/o/{oid}?t={o['token']}", o, skipped))
    if skipped:
        mailer.send(config.NOTIFY_EMAIL, f"Tactile order {oid}: {len(skipped)} of {len(pages)} pages skipped, "
                    f"waiting for the customer", emails.owner_partial(o, skipped))


GROWTH_LIMIT = 0.5      # a customer's change request may add at most half again the page's original content
GROWTH_MIN = 150        # ...but small pages may always gain a title, a few labels or key entries


def _old_estimate(oid):
    """Dollars already spent on an order before costs were kept per model (tokens at the configured price)."""
    from app.admin_routes import tokens_cost
    o = db.one("SELECT ai_in, ai_out, ai_cw, ai_cr FROM orders WHERE id=?", oid) or {}
    return tokens_cost(o.get("ai_in") or 0, o.get("ai_out") or 0, o.get("ai_cw") or 0, o.get("ai_cr") or 0)


def content_size(scene) -> int:
    """Roughly how much a plan puts on paper: characters of braille text plus 10 for each drawn shape."""
    import re
    n = 0

    def walk(v, key=""):
        nonlocal n
        if isinstance(v, dict):
            for k, x in v.items():
                if k in ("description", "status_reason", "declined_changes", "_raw", "_usage", "_guidelines"):
                    continue
                if k == "shapes" and isinstance(x, list):
                    n += 10 * len(x)
                walk(x, k)
        elif isinstance(v, list):
            for x in v:
                walk(x, key)
        elif isinstance(v, str) and key in ("text", "title", "meaning", "texture_meaning", "number"):
            n += len(v.strip())
        elif isinstance(v, str) and key == "mathml":
            n += len(re.sub(r"<[^>]+>", "", v).strip())
    walk(scene)
    return n


def _claude_reply(oid, scenes, notes, n_pdfs):
    """Record what Claude made this round, for the admin's conversation view."""
    parts = []
    for i, sc in enumerate(scenes, 1):
        bits = [f"Page {i}: {sc.get('title') or 'untitled'} ({sc.get('status', 'ok')})"]
        if sc.get("status_reason"):
            bits.append(f"Why: {sc['status_reason']}")
        if sc.get("description"):
            bits.append(sc["description"][:1500])
        parts.append("\n".join(bits))
    if notes:
        parts.append("Notes for the customer:\n" + "\n".join(f"- {n}" for n in notes[:12]))
    if not parts:
        parts.append("No page could be read.")
    db.add_message(oid, "claude", "\n\n".join(parts))
