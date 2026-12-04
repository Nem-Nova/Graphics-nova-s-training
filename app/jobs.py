"""Background worker: uploaded pages -> AI reading -> refined tactile PDF + proof previews."""
from __future__ import annotations
import json, logging, os, queue, shutil, subprocess, threading, traceback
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


def start():
    global _started
    if _started:
        return
    _started = True
    for o in db.all_("SELECT id FROM orders WHERE status IN ('queued','processing','revising')"):
        _q.put(o["id"])
    for i in range(max(1, config.WORKERS)):          # several orders convert at once
        threading.Thread(target=_loop, daemon=True, name=f"converter-{i}").start()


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
            process(oid)
        except Exception:
            log.error("order %s failed:\n%s", oid, traceback.format_exc())
            db.update_order(oid, status="failed", error=traceback.format_exc()[-2000:])
            o = db.one("SELECT * FROM orders WHERE id=?", oid)
            if o:
                subject, body = emails.owner_failed(o)
                mailer.send(config.NOTIFY_EMAIL, subject, body)
        finally:
            with _active_lock:
                _active.discard(oid)


def process(oid: str):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o or o["status"] not in ("queued", "processing", "revising"):
        return
    revising = o["status"] == "revising"
    db.update_order(oid, status="processing")
    d = order_dir(oid)
    pages = sorted(f for f in os.listdir(d) if f.startswith("src-") and f.endswith(".png"))
    scenes, pdfs, notes, reports = [], [], [], []
    page_errors = []
    brf_pages = []
    skipped = []                                   # pages left out: [{"page": n, "reason": "..."}]
    workable = 0
    for i, src in enumerate(pages, 1):
        prepared = os.path.join(d, f"ai-{i}.png")
        if not os.path.exists(prepared):
            prepare_image(os.path.join(d, src), prepared)
        scene_path = os.path.join(d, f"scene-{i}.json")
        previous = json.load(open(scene_path)) if (revising and os.path.exists(scene_path)) else None
        scene = None
        for attempt in range(2):                   # one bad page shouldn't sink the whole order
            try:
                scene = AI_READ(prepared, purpose=o["purpose"] or "",
                                feedback=(o["feedback"] or "") if revising else "", previous=previous)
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
            db.run("UPDATE orders SET ai_in=COALESCE(ai_in,0)+?, ai_out=COALESCE(ai_out,0)+? WHERE id=?",
                   int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0)), oid)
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
        try:
            refined, rep = refine_scene(json.loads(json.dumps(scene)), prepared)
            pdf = os.path.join(d, f"out-{i}.pdf")
            res = build_pdf(refined, pdf, o["code"], o["math_code"])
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
        raise RuntimeError("every page failed:\n" + "\n".join(page_errors))
    if page_errors:
        db.update_order(oid, error="\n".join(page_errors)[-4000:])
    description = "\n\n".join(sc.get("description", "") for sc in scenes if sc.get("description"))
    if not pdfs:
        db.update_order(oid, status="not_workable", description=description, skipped=json.dumps(skipped),
                        status_reason=" ".join(notes) or "This picture can't be made into a clear tactile graphic.",
                        notes=json.dumps(notes), report=json.dumps(reports), source_pages=len(pages), workable_pages=0)
        o = db.one("SELECT * FROM orders WHERE id=?", oid)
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
                               os.path.join(d, "tactile-index.zip"))
    except Exception:
        log.warning("embosser formats failed for %s:\n%s", oid, traceback.format_exc())
    prev = os.path.join(d, "preview")
    shutil.rmtree(prev, ignore_errors=True)
    n_tactile = len(previews(final, prev))
    db.update_order(oid, status="proof", description=description, notes=json.dumps(notes),
                    report=json.dumps(reports), source_pages=len(pages), workable_pages=workable,
                    tactile_pages=n_tactile, price_cents=order_price_cents(workable),
                    error=("\n".join(page_errors)[-4000:] or None),
                    skipped=json.dumps(skipped) if skipped else None, partial_ok=0)
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    mailer.send(o["email"], "Your tactile graphics proof is ready" if not skipped else
                "Your proof is ready: please check the pages we couldn't convert",
                emails.proof_ready(f"{config.PUBLIC_URL}/o/{oid}?t={o['token']}", o, skipped))
    if skipped:
        mailer.send(config.NOTIFY_EMAIL, f"Tactile order {oid}: {len(skipped)} of {len(pages)} pages skipped, "
                    f"waiting for the customer", emails.owner_partial(o, skipped))
