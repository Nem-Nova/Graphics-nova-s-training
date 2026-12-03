"""graphics.novastraining.com — order site for AI-made tactile graphics."""
from __future__ import annotations
import hmac, io, json, os, re, secrets, time, logging
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import config, db, jobs, mailer, paypal
from app.braille import TEXT_NAMES, MATH_NAMES
from app.pricing import order_price_cents, dollars

logging.basicConfig(level=logging.INFO)
HERE = os.path.dirname(__file__)
from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app):
    db.conn()
    jobs.start()
    yield

app = FastAPI(title="Nova's Training Tactile Graphics", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
tpl = Jinja2Templates(directory=os.path.join(HERE, "templates"))
tpl.env.globals.update(dollars=dollars, config=config, TEXT_NAMES=TEXT_NAMES, MATH_NAMES=MATH_NAMES)
security = HTTPBasic()

ALLOWED = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".pdf"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
STATUS_TEXT = {
    "queued": "Your order is in line for conversion.",
    "processing": "Converting your pages now. This usually takes one to three minutes.",
    "revising": "Making the changes you asked for.",
    "proof": "Your proof is ready.",
    "paid": "Paid. Your tactile file is ready to download.",
    "not_workable": "We couldn't make a clear tactile graphic from this upload. You have not been charged.",
    "failed": "Something went wrong converting your order. Nova's Training has been notified and you have not been charged.",
}


def page(request, name, status=200, **ctx):
    return tpl.TemplateResponse(request, name, ctx, status_code=status)


def is_test(o) -> bool:
    return bool(config.TEST_EMAIL) and o["email"].strip().lower() == config.TEST_EMAIL


def get_order(oid: str, t: str):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o or not hmac.compare_digest(o["token"], t or ""):
        raise HTTPException(404, "Order not found. Check the link you were given.")
    return o


def admin(creds: HTTPBasicCredentials = Depends(security)):
    ok = config.ADMIN_PASSWORD and hmac.compare_digest(creds.username, config.ADMIN_USER) \
        and hmac.compare_digest(creds.password, config.ADMIN_PASSWORD)
    if not ok:
        raise HTTPException(401, "Admin login required", headers={"WWW-Authenticate": "Basic"})
    return True


# ------------------------------------------------------------------ ordering
@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return page(request, "index.html", errors=[], form={})


def _save_upload_pages(files: list[UploadFile], d: str) -> int:
    """Store every uploaded page as src-N.png. Returns page count."""
    import cv2, numpy as np
    n = 0
    total = 0
    for f in files:
        if not f.filename:
            continue
        ext = os.path.splitext(f.filename.lower())[1]
        if ext not in ALLOWED:
            raise ValueError(f"{f.filename}: please upload a picture (JPG, PNG, HEIC) or a PDF.")
        data = f.file.read()
        total += len(data)
        if total > config.MAX_UPLOAD_MB * 1024 * 1024:
            raise ValueError(f"Uploads are limited to {config.MAX_UPLOAD_MB} MB per order.")
        if ext == ".pdf":
            import pymupdf
            doc = pymupdf.open(stream=data, filetype="pdf")
            for pg in doc:
                n += 1
                if n > config.MAX_SOURCE_PAGES:
                    raise ValueError(f"Please upload at most {config.MAX_SOURCE_PAGES} pages per order.")
                pg.get_pixmap(dpi=150).save(os.path.join(d, f"src-{n:02d}.png"))
            continue
        if ext in (".heic", ".heif"):
            try:
                from PIL import Image
                import pillow_heif
                pillow_heif.register_heif_opener()
                Image.open(io.BytesIO(data)).convert("RGB").save(os.path.join(d, f"src-{n+1:02d}.png"))
                n += 1
                continue
            except Exception:
                raise ValueError(f"{f.filename}: this iPhone photo format couldn't be read. Please send it as JPG.")
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError(f"{f.filename}: this file couldn't be read as a picture.")
        n += 1
        if n > config.MAX_SOURCE_PAGES:
            raise ValueError(f"Please upload at most {config.MAX_SOURCE_PAGES} pages per order.")
        cv2.imwrite(os.path.join(d, f"src-{n:02d}.png"), img)
    return n


@app.post("/order")
async def create_order(request: Request, files: list[UploadFile] = File(default=[]),
                       email: str = Form(""), name: str = Form(""), purpose: str = Form(""),
                       code: str = Form("ueb2"), math_code: str = Form("ueb"), rights: str = Form("")):
    form = {"email": email, "name": name, "purpose": purpose, "code": code, "math_code": math_code}
    errors = []
    if not EMAIL_RE.match(email.strip()):
        errors.append(("email", "Enter your email address so we can send your proof link."))
    if code not in TEXT_NAMES:
        errors.append(("code", "Choose a braille code."))
    if math_code not in MATH_NAMES:
        errors.append(("math_code", "Choose a code for math."))
    if not rights:
        errors.append(("rights", "Confirm you have the right to make an accessible copy of this material."))
    if not any(f.filename for f in files):
        errors.append(("files", "Choose at least one picture or PDF to upload."))
    oid = secrets.token_hex(4)
    d = jobs.order_dir(oid)
    if not errors:
        os.makedirs(d, exist_ok=True)
        try:
            n = _save_upload_pages(files, d)
            if n == 0:
                raise ValueError("No pages were found in your upload.")
        except ValueError as e:
            errors.append(("files", str(e)))
            import shutil; shutil.rmtree(d, ignore_errors=True)
    if errors:
        return page(request, "index.html", status=400, errors=errors, form=form)
    token = secrets.token_urlsafe(18)
    now = time.time()
    db.run("""INSERT INTO orders(id, token, email, name, created, updated, status, code, math_code, purpose, source_pages)
              VALUES(?,?,?,?,?,?,?,?,?,?,?)""", oid, token, email.strip(), name.strip()[:100], now, now,
           "queued", code, math_code, purpose.strip()[:1500], n)
    jobs.enqueue(oid)
    link = f"{config.PUBLIC_URL}/o/{oid}?t={token}"
    mailer.send(email.strip(), "Your tactile graphics order", f"We're converting your pages now. Your order page:\n{link}\n\nNova's Training")
    return RedirectResponse(f"/o/{oid}?t={token}&new=1", status_code=303)


@app.get("/o/{oid}", response_class=HTMLResponse)
def order_page(request: Request, oid: str, t: str = "", new: int = 0, msg: str = ""):
    o = get_order(oid, t)
    prev_dir = os.path.join(jobs.order_dir(oid), "preview")
    previews = sorted(os.listdir(prev_dir)) if os.path.isdir(prev_dir) else []
    return page(request, "order.html", o=o, t=t, new=new, msg=msg, previews=previews,
                status_text=STATUS_TEXT.get(o["status"], o["status"]),
                notes=json.loads(o["notes"] or "[]"), packs=config.PACKS, test=is_test(o),
                link=f"{config.PUBLIC_URL}/o/{oid}?t={t}")


@app.get("/o/{oid}/scene/{n}.json")
def scene_json(oid: str, n: int, t: str = ""):
    o = get_order(oid, t)
    path = os.path.join(jobs.order_dir(oid), f"scene-{n}.json")
    if not is_test(o) or not os.path.exists(path):
        raise HTTPException(404)
    return FileResponse(path, media_type="application/json")


@app.get("/o/{oid}/status.json")
def order_status(oid: str, t: str = ""):
    o = get_order(oid, t)
    return JSONResponse({"status": o["status"], "text": STATUS_TEXT.get(o["status"], o["status"])})


@app.get("/o/{oid}/preview/{name}")
def preview_img(oid: str, name: str, t: str = ""):
    get_order(oid, t)
    if not re.fullmatch(r"page-\d+\.png", name):
        raise HTTPException(404)
    path = os.path.join(jobs.order_dir(oid), "preview", name)
    if not os.path.exists(path):
        raise HTTPException(404)
    return FileResponse(path, media_type="image/png")


@app.post("/o/{oid}/revise")
def revise(oid: str, t: str = "", feedback: str = Form("")):
    o = get_order(oid, t)
    if o["status"] != "proof":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    if not feedback.strip():
        return RedirectResponse(f"/o/{oid}?t={t}&msg=empty_feedback", status_code=303)
    if o["revisions"] >= config.MAX_REVISIONS:
        return RedirectResponse(f"/o/{oid}?t={t}&msg=revision_limit", status_code=303)
    db.update_order(oid, status="revising", feedback=feedback.strip()[:2000], revisions=o["revisions"] + 1)
    jobs.enqueue(oid)
    return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)


# ------------------------------------------------------------------ paying
@app.post("/o/{oid}/pay/paypal")
def pay_paypal(oid: str, t: str = ""):
    o = get_order(oid, t)
    if o["status"] != "proof":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    ret = f"{config.PUBLIC_URL}/o/{oid}/paypal-return?t={t}"
    pid, url = paypal.create_order(o["price_cents"], f"Tactile graphics order {oid} ({o['workable_pages']} page(s))",
                                   f"order:{oid}", ret, f"{config.PUBLIC_URL}/o/{oid}?t={t}&msg=cancelled")
    db.run("INSERT OR REPLACE INTO payments(paypal_order_id, kind, ref, amount_cents, status, created) VALUES(?,?,?,?,?,?)",
           pid, "order", oid, o["price_cents"], "created", time.time())
    db.update_order(oid, paypal_order_id=pid)
    return RedirectResponse(url, status_code=303)


def _capture_checked(pid: str, kind: str, ref: str):
    pay = db.one("SELECT * FROM payments WHERE paypal_order_id=?", pid)
    if not pay or pay["kind"] != kind or pay["ref"] != ref:
        raise HTTPException(400, "Payment not recognised.")
    if pay["status"] == "captured":
        return True
    done, amount, custom, raw = paypal.capture(pid)
    ok = done and amount == pay["amount_cents"] and custom == f"{kind}:{ref}"
    db.run("UPDATE payments SET status=?, captured=?, raw=? WHERE paypal_order_id=?",
           "captured" if ok else "failed", time.time(), json.dumps(raw)[:20000], pid)
    return ok


@app.get("/o/{oid}/paypal-return")
def paypal_return(oid: str, t: str = "", token: str = ""):
    o = get_order(oid, t)
    if o["status"] == "paid":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    if not token or token != o["paypal_order_id"]:
        return RedirectResponse(f"/o/{oid}?t={t}&msg=payment_failed", status_code=303)
    if _capture_checked(token, "order", oid):
        db.update_order(oid, status="paid", paid_via="paypal", paid_at=time.time())
        _paid_mail(oid)
        return RedirectResponse(f"/o/{oid}?t={t}&msg=paid", status_code=303)
    return RedirectResponse(f"/o/{oid}?t={t}&msg=payment_failed", status_code=303)


@app.post("/o/{oid}/pay/pack")
def pay_pack(oid: str, t: str = "", pack_code: str = Form("")):
    o = get_order(oid, t)
    if o["status"] != "proof":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    code = pack_code.strip().upper()
    need = o["workable_pages"]
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute("UPDATE packs SET pages_left = pages_left - ? WHERE code=? AND status='active' AND pages_left >= ?",
                           (need, code, need))
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            p = db.one("SELECT * FROM packs WHERE code=?", code)
            m = "pack_short" if p and p["status"] == "active" else "pack_unknown"
            return RedirectResponse(f"/o/{oid}?t={t}&msg={m}", status_code=303)
        conn.execute("INSERT INTO pack_uses(code, order_id, pages, created) VALUES(?,?,?,?)", (code, oid, need, time.time()))
        conn.execute("UPDATE orders SET status='paid', paid_via='pack', pack_code=?, paid_at=?, updated=? WHERE id=?",
                     (code, time.time(), time.time(), oid))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    _paid_mail(oid)
    return RedirectResponse(f"/o/{oid}?t={t}&msg=paid", status_code=303)


def _paid_mail(oid):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    link = f"{config.PUBLIC_URL}/o/{oid}?t={o['token']}"
    mailer.send(o["email"], "Your tactile graphic is ready to download", f"Download it here:\n{link}\n\nNova's Training")
    mailer.send(config.NOTIFY_EMAIL, f"Paid tactile order {oid}",
                f"{o['email']} paid for order {oid} ({o['workable_pages']} page(s)) via {o['paid_via']}.")


@app.get("/o/{oid}/download")
def download(oid: str, t: str = ""):
    o = get_order(oid, t)
    if o["status"] != "paid" and not (is_test(o) and o["status"] == "proof"):
        raise HTTPException(402, "This order hasn't been paid yet.")
    return FileResponse(os.path.join(jobs.order_dir(oid), "tactile.pdf"), media_type="application/pdf",
                        filename=f"tactile-graphics-{oid}.pdf")


# ------------------------------------------------------------------ page packs
def new_pack_code():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "NOVA-" + "".join(secrets.choice(alphabet) for _ in range(4)) + "-" + "".join(secrets.choice(alphabet) for _ in range(4))


@app.get("/packs", response_class=HTMLResponse)
def packs_page(request: Request, msg: str = ""):
    return page(request, "packs.html", packs=config.PACKS, msg=msg, errors=[], form={})


@app.post("/packs/buy")
def buy_pack(request: Request, pack: str = Form(""), email: str = Form("")):
    errors = []
    if pack not in config.PACKS:
        errors.append(("pack", "Choose a page pack."))
    if not EMAIL_RE.match(email.strip()):
        errors.append(("email", "Enter your email address so we can send your pack code."))
    if errors:
        return page(request, "packs.html", status=400, packs=config.PACKS, msg="", errors=errors,
                    form={"pack": pack, "email": email})
    p = config.PACKS[pack]
    code = new_pack_code()
    db.run("INSERT INTO packs(code, email, pages_total, pages_left, created, source, status) VALUES(?,?,?,?,?,?,?)",
           code, email.strip(), p["pages"], p["pages"], time.time(), "paypal", "pending")
    ret = f"{config.PUBLIC_URL}/packs/return?code={code}"
    pid, url = paypal.create_order(p["cents"], f"Nova's Training tactile graphics {p['name']}", f"pack:{code}",
                                   ret, f"{config.PUBLIC_URL}/packs?msg=cancelled")
    db.run("INSERT INTO payments(paypal_order_id, kind, ref, amount_cents, status, created) VALUES(?,?,?,?,?,?)",
           pid, "pack", code, p["cents"], "created", time.time())
    db.run("UPDATE packs SET paypal_order_id=? WHERE code=?", pid, code)
    return RedirectResponse(url, status_code=303)


@app.get("/packs/return", response_class=HTMLResponse)
def pack_return(request: Request, code: str = "", token: str = ""):
    p = db.one("SELECT * FROM packs WHERE code=?", code)
    if not p or token != p["paypal_order_id"]:
        return RedirectResponse("/packs?msg=payment_failed", status_code=303)
    if p["status"] != "active":
        if not _capture_checked(token, "pack", code):
            return RedirectResponse("/packs?msg=payment_failed", status_code=303)
        db.run("UPDATE packs SET status='active' WHERE code=?", code)
        mailer.send(p["email"], "Your Nova's Training page pack code",
                    f"Your pack code is {code}. It's good for {p['pages_total']} pages.\n"
                    f"Enter it on any proof page to pay. Check your balance at {config.PUBLIC_URL}/packs/balance\n\nNova's Training")
        mailer.send(config.NOTIFY_EMAIL, "Page pack sold", f"{p['email']} bought {p['pages_total']} pages ({code}).")
    p = db.one("SELECT * FROM packs WHERE code=?", code)
    return page(request, "pack_done.html", p=p)


@app.get("/packs/balance", response_class=HTMLResponse)
def pack_balance(request: Request, code: str = ""):
    p = db.one("SELECT * FROM packs WHERE code=? AND status='active'", code.strip().upper()) if code else None
    return page(request, "pack_balance.html", code=code, p=p, looked=bool(code))


# ------------------------------------------------------------------ admin
@app.get("/admin", response_class=HTMLResponse)
def admin_home(request: Request, ok=Depends(admin), msg: str = ""):
    orders = db.all_("SELECT * FROM orders ORDER BY created DESC LIMIT 200")
    packs = db.all_("SELECT * FROM packs WHERE status='active' ORDER BY created DESC LIMIT 200")
    paid = db.one("SELECT COALESCE(SUM(amount_cents),0) AS c FROM payments WHERE status='captured'")["c"]
    return page(request, "admin.html", orders=orders, packs=packs, revenue=paid, msg=msg,
                status_text=STATUS_TEXT)


@app.post("/admin/pack")
def admin_pack(ok=Depends(admin), email: str = Form(""), pages: int = Form(0), note: str = Form("")):
    if pages <= 0 or pages > 1000 or not EMAIL_RE.match(email.strip()):
        return RedirectResponse("/admin?msg=pack_invalid", status_code=303)
    code = new_pack_code()
    db.run("INSERT INTO packs(code, email, pages_total, pages_left, created, source, status, note) VALUES(?,?,?,?,?,?,?,?)",
           code, email.strip(), pages, pages, time.time(), "admin", "active", note.strip()[:300])
    return RedirectResponse(f"/admin?msg=pack_created:{code}", status_code=303)


@app.post("/admin/order/{oid}/retry")
def admin_retry(oid: str, ok=Depends(admin)):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if o and o["status"] in ("failed", "not_workable", "proof"):
        db.update_order(oid, status="queued", error=None)
        jobs.enqueue(oid)
    return RedirectResponse("/admin?msg=retried", status_code=303)


@app.get("/admin/order/{oid}", response_class=HTMLResponse)
def admin_order(oid: str, ok=Depends(admin)):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o:
        raise HTTPException(404)
    return RedirectResponse(f"/o/{oid}?t={o['token']}", status_code=303)
