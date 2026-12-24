"""graphics.novastraining.com — order site for AI-made tactile graphics."""
from __future__ import annotations
from starlette.concurrency import run_in_threadpool
import hashlib, hmac, io, json, os, re, secrets, shutil, threading, time, traceback, logging
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import notify, config, db, emails, jobs, mailer, paypal, security, retention, adminauth, discounts
from app.braille import TEXT_NAMES, MATH_NAMES, ENGLISH_CODES
log = logging.getLogger("main")
from app.pricing import order_price_cents, dollars

logging.basicConfig(level=logging.INFO)
HERE = os.path.dirname(__file__)
from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app):
    db.conn()
    from app import settings, backup
    if not settings.get("test_key_migrated"):          # one-time carry-over, see config.LEGACY_TEST_KEY_HASH
        if "TEST_KEY_HASH" not in os.environ:
            settings.set("test_key_hash", config.LEGACY_TEST_KEY_HASH)
        settings.set("test_key_migrated", True)
    backup.start()
    jobs.start()
    retention.start()
    mailer.start_pairing()
    yield

app = FastAPI(title="Nova's Training Tactile Graphics", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
tpl = Jinja2Templates(directory=os.path.join(HERE, "templates"))
tpl.env.globals.update(year=time.strftime("%Y"), dollars=dollars, config=config, TEXT_NAMES=TEXT_NAMES, MATH_NAMES=MATH_NAMES, ENGLISH_CODES=ENGLISH_CODES)
from datetime import datetime
from zoneinfo import ZoneInfo
tpl.env.filters["datefmt"] = lambda t: datetime.fromtimestamp(t or 0, ZoneInfo("America/New_York")).strftime("%b %d, %Y %I:%M %p")
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exception_handlers import http_exception_handler


@app.exception_handler(StarletteHTTPException)
async def friendly_errors(request: Request, exc: StarletteHTTPException):
    """People get a real page; scripts (status checks, the email relay) keep getting JSON."""
    wants_html = "text/html" in request.headers.get("accept", "")
    if not wants_html or exc.status_code < 400 or request.url.path.startswith(("/relay/", "/healthz")) \
            or request.url.path.endswith(".json"):
        return await http_exception_handler(request, exc)
    heading = {404: "Page not found", 402: "Not paid yet", 410: "Files deleted", 429: "Please slow down",
               401: "Please log in", 403: "Not allowed"}.get(exc.status_code, "Something went wrong")
    message = exc.detail if isinstance(exc.detail, str) and exc.detail not in ("Not Found",) else \
        "We couldn't find that page. Check the link, or use one of the links below."
    r = page(request, "error.html", status=exc.status_code, heading=heading, message=message)
    for k, v in (exc.headers or {}).items():
        r.headers[k] = v
    return r


basic_auth = HTTPBasic(auto_error=False)
security.quiet_logs()


@app.middleware("http")
async def protect(request: Request, call_next):
    path = request.url.path
    if security.cross_site_post(request.method, path, request.headers):
        return PlainTextResponse("This form can only be sent from graphics.novastraining.com.", status_code=403)
    guessable = path.startswith(("/o/", "/packs/balance", "/packs/return", "/packs/reminders"))
    ip = client_ip(request) if guessable else ""
    if guessable and security.too_many("guess", ip, security.GUESS_MAX, security.GUESS_WINDOW):
        return PlainTextResponse("Too many wrong links or codes from your connection. Please wait an hour, or "
                                 "email info@novastraining.com.", status_code=429)
    resp = await call_next(request)
    if guessable and (resp.status_code == 404 or "pack_unknown" in resp.headers.get("location", "")
                      or resp.headers.get("x-guess-miss")):
        security.record("guess", ip, security.GUESS_WINDOW)
    if "x-guess-miss" in resp.headers:
        del resp.headers["x-guess-miss"]
    if path.startswith("/admin") and path != "/admin/logout" and resp.status_code < 400 \
            and adminauth.needs_renewal(request.cookies.get(adminauth.SESSION_COOKIE, "")) \
            and "set-cookie" not in resp.headers:
        set_admin_cookie(resp, request, remember=True)
    for k, v in security.HEADERS.items():
        resp.headers.setdefault(k, v)
    if config.PUBLIC_URL.startswith("https://"):
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if security.PRIVATE.match(path):
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return resp

ALLOWED = {".png", ".jpg", ".jpeg", ".jfif", ".jpe", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".pdf", ".gif"}
MIME_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/heic": ".heic",
            "image/heif": ".heif", "image/gif": ".gif", "image/bmp": ".bmp", "image/tiff": ".tif",
            "application/pdf": ".pdf"}   # phones sometimes send camera/photo-library files without an extension
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
STATUS_TEXT = {
    "queued": "Your order is in line for conversion.",
    "processing": "Converting your pages now. This usually takes one to three minutes.",
    "revising": "Making the changes you asked for.",
    "proof": "Your proof is ready.",
    "paid": "Paid. Your tactile file is ready to download.",
    "not_workable": "We couldn't make a clear tactile graphic from this upload. You have not been charged.",
    "failed": "Something went wrong converting your order. Nova's Training has been notified and you have not been charged.",
    "cancelled": "This order was cancelled. You have not been charged.",
    "refunded": "This order was refunded.",
    "expired": "This proof expired 30 days after it was made, and its files were deleted. You were not charged. "
               "Start a new order anytime.",
    "deleted": "You deleted this order. Its pictures, files and your details have been removed.",
}


def page(request, name, status=200, **ctx):
    return tpl.TemplateResponse(request, name, ctx, status_code=status)


def is_test(o) -> bool:
    return bool(o.get("test"))


def test_key_hash() -> str:
    """The test key's hash: from the server's env file, else from the admin settings (turned off on the admin page)."""
    from app import settings
    return config.TEST_KEY_HASH or (settings.get("test_key_hash") or "")


def test_key_ok(key: str) -> bool:
    """True only for the secret test key (typing a test email address is not enough)."""
    h = test_key_hash()
    return bool(h and key) and hmac.compare_digest(h, hashlib.sha256(key.encode()).hexdigest())


def get_order(oid: str, t: str, request: Request | None = None):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o or not hmac.compare_digest(o["token"], t or ""):
        raise HTTPException(404, "Order not found. Check the link you were given.")
    return o


def _admin_failed(ip: str):
    n = security.record("admin", ip, security.ADMIN_WINDOW)
    logging.warning("admin login failed from %s (%d in 15 min)", ip, n)
    if n == security.ADMIN_FAILS:
        mailer.send(config.NOTIFY_EMAIL, "Admin login blocked on graphics.novastraining.com",
                    f"{n} wrong admin passwords from {ip} in 15 minutes. That address is blocked for 15 minutes. "
                    "If this wasn't you, nothing is needed. If it keeps happening, reset the password from "
                    f"{config.PUBLIC_URL}/admin/forgot.")


def admin(request: Request, creds: HTTPBasicCredentials | None = Depends(basic_auth)):
    """Logged-in admin session (login page), or a username and password sent with the request (scripts)."""
    if adminauth.session_ok(request.cookies.get(adminauth.SESSION_COOKIE, "")):
        return True
    ip = client_ip(request)
    if security.too_many("admin", ip, security.ADMIN_FAILS, security.ADMIN_WINDOW):
        raise HTTPException(429, "Too many wrong passwords. Wait 15 minutes and try again.")
    if creds:
        if hmac.compare_digest(creds.username, config.ADMIN_USER) and adminauth.password_ok(creds.password):
            return True
        _admin_failed(ip)
        raise HTTPException(401, "Wrong admin password.")
    if request.method == "GET":                     # a browser: send it to the login page
        raise HTTPException(303, headers={"Location": f"/admin/login?next={request.url.path}"})
    raise HTTPException(401, "Please log in.")


def _safe_next(nxt: str) -> str:
    return nxt if re.fullmatch(r"/admin(/[A-Za-z0-9/_.-]*)?", nxt or "") else "/admin"


def set_admin_cookie(r, request: Request, remember: bool = True):
    r.set_cookie(adminauth.SESSION_COOKIE, adminauth.new_session(remember),
                 max_age=adminauth.REMEMBER_DAYS * 86400 if remember else None,   # shared computer: gone on close
                 httponly=True, samesite="strict", path="/admin", secure=request.url.scheme == "https")
    return r


def _login_response(nxt: str, request: Request, remember: bool = True):
    return set_admin_cookie(RedirectResponse(_safe_next(nxt), status_code=303), request, remember)


@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request, next: str = "/admin", msg: str = ""):
    return page(request, "admin_login.html", next=_safe_next(next), msg=msg, error="")


@app.post("/admin/login")
def admin_login(request: Request, password: str = Form(""), next: str = Form("/admin"), shared: str = Form("")):
    ip = client_ip(request)
    if security.too_many("admin", ip, security.ADMIN_FAILS, security.ADMIN_WINDOW):
        return page(request, "admin_login.html", status=429, next=_safe_next(next), msg="",
                    error="Too many wrong passwords. Wait 15 minutes, or reset your password.")
    if adminauth.password_ok(password):
        return _login_response(next, request, remember=not shared)
    _admin_failed(ip)
    return page(request, "admin_login.html", status=401, next=_safe_next(next), msg="",
                error="That password isn't right. Try again, or reset it.")


@app.post("/admin/logout")
def admin_logout(request: Request, everywhere: str = Form("")):
    if everywhere and adminauth.session_ok(request.cookies.get(adminauth.SESSION_COOKIE, "")):
        adminauth.sign_out_everywhere()
        admin_log("admin", "", "signed out on every device")
    r = RedirectResponse("/admin/login?msg=" + ("everywhere" if everywhere else "out"), status_code=303)
    r.delete_cookie(adminauth.SESSION_COOKIE, path="/admin")
    return r


@app.get("/admin/forgot", response_class=HTMLResponse)
def admin_forgot_page(request: Request):
    return page(request, "admin_forgot.html", sent=False)


@app.post("/admin/forgot", response_class=HTMLResponse)
def admin_forgot(request: Request):
    ip = client_ip(request)
    # at most 3 reset emails an hour from one address and 6 an hour overall
    if security.record("reset", ip, 3600) <= 3 and security.record("reset", "all", 3600) <= 6:
        link = f"{config.PUBLIC_URL}/admin/reset?k={adminauth.new_reset_token()}"
        mailer.send(config.NOTIFY_EMAIL, "Reset your tactile graphics admin password",
                    "Someone asked to reset the admin password for graphics.novastraining.com.\n\n"
                    f"To choose a new password, open this link within {adminauth.RESET_MINUTES} minutes:\n{link}\n\n"
                    "If this wasn't you, ignore this email. Your password stays the same.")
        logging.warning("admin password reset requested from %s", ip)
    return page(request, "admin_forgot.html", sent=True)


@app.get("/admin/reset", response_class=HTMLResponse)
def admin_reset_page(request: Request, k: str = ""):
    return page(request, "admin_reset.html", k=k, valid=adminauth.reset_token_ok(k), error="")


@app.post("/admin/reset")
def admin_reset(request: Request, k: str = Form(""), password: str = Form(""), again: str = Form("")):
    if not adminauth.reset_token_ok(k):
        security.record("guess", client_ip(request), security.GUESS_WINDOW)
        return page(request, "admin_reset.html", status=400, k="", valid=False, error="")
    problem = adminauth.password_problem(password, again)
    if problem:
        return page(request, "admin_reset.html", status=400, k=k, valid=True, error=problem)
    adminauth.set_password(password)
    mailer.send(config.NOTIFY_EMAIL, "Your tactile graphics admin password was changed",
                "The admin password for graphics.novastraining.com was just changed. If this wasn't you, reset it "
                f"again now at {config.PUBLIC_URL}/admin/forgot and check your email account's security.")
    return _login_response("/admin", request)


# ------------------------------------------------------------------ ordering
FAQS = [
    ("What is a tactile graphic?",
     "A tactile graphic is a picture made to be read by touch. Lines, shapes and braille labels are raised so a "
     "blind or low-vision reader can explore a diagram, graph or map with their fingers."),
    ("What do I need to print it?",
     "Your download is a print-ready PDF. Print it on swell paper (also called capsule or microcapsule paper) and run "
     "it through a fuser such as a PIAF or Swell Form machine. Many graphics embossers can print it from a normal "
     "printer driver too; versions tuned for specific embossers are on the way. Don't have equipment? Mailed copies "
     "are coming soon."),
    ("Can you turn my child's drawing into something I can feel?",
     "Yes. Snap a photo of the drawing and we'll trace your child's own lines into a raised picture, with each thing "
     "they drew labeled in braille, like \"sun\", \"house\" or \"dog\". It's the same price as any page."),
    ("Which braille codes can I choose?",
     "Words can be in Unified English Braille (UEB), contracted or uncontracted, or in the braille of about 60 other "
     "languages, including Spanish, French, German, Portuguese, Chinese, Vietnamese, Arabic, Russian, Ukrainian, Korean "
     "and Hindi. Math can be in UEB or in Nemeth Code, with Nemeth placed inside UEB text the standard way. We keep "
     "the words in the language they're printed in; we don't translate."),
    ("How accurate is it?",
     "Lines are measured from your picture, right angles are kept square, and braille is spaced to Library of Congress "
     "dimensions with labels kept clear of lines. You always see a proof first and can ask for changes up to "
     f"{config.MAX_REVISIONS} times before you pay."),
    ("What if my picture is too busy?",
     "We simplify it to what the reader needs, following BANA tactile graphics principles. Tell us the purpose when "
     "you upload and we'll keep the right parts. If a picture can't become a clear tactile graphic, you aren't charged."),
    ("How long does it take?",
     "Most pages are ready to proof in one to three minutes. You'll get a link by email so you can come back later."),
    ("What happens to my files?",
     "We use your uploads only to make your tactile graphic. We don't sell them or use them for marketing."),
    ("Can my school pay by purchase order?",
     "Yes. Email info@novastraining.com and we'll send an invoice. Page packs work well for a whole caseload."),
    ("Can you mail printed copies?",
     "Not yet, but it's coming. Choose \"Mail me printed tactile copies\" in the order form to tell us you need it."),
]


def schema_ld():
    org = {"@type": "Organization", "@id": "https://novastraining.com/#organization", "name": "Nova's Training",
           "url": "https://novastraining.com/", "logo": "https://novastraining.com/wp-content/uploads/2025/10/novatr.png",
           "email": "info@novastraining.com", "telephone": "+1-980-316-7008",
           "sameAs": ["https://www.facebook.com/share/1DBVrbbNUp/", "https://www.instagram.com/novastraining",
                      "https://x.com/novastraining"]}
    offers = [{"@type": "Offer", "name": "First page", "price": f"{config.FIRST_PAGE_CENTS/100:.2f}", "priceCurrency": "USD"},
              {"@type": "Offer", "name": "Each additional page", "price": f"{config.EXTRA_PAGE_CENTS/100:.2f}", "priceCurrency": "USD"}]
    offers += [{"@type": "Offer", "name": p["name"], "price": f"{p['cents']/100:.2f}", "priceCurrency": "USD"}
               for p in config.PACKS.values()]
    return {"@context": "https://schema.org", "@graph": [
        org,
        {"@type": "Service", "@id": f"{config.PUBLIC_URL}/#service", "name": "Tactile graphics service",
         "serviceType": "Tactile graphics and braille conversion",
         "description": "Upload a worksheet, diagram, chart or photo and get a tactile graphic with UEB or Nemeth "
                        "braille labels, ready for swell paper or a graphics embosser.",
         "provider": {"@id": "https://novastraining.com/#organization"}, "areaServed": "US",
         "url": f"{config.PUBLIC_URL}/", "image": f"{config.PUBLIC_URL}/static/og-image.png",
         "audience": {"@type": "Audience", "audienceType": "Teachers of students with visual impairments, parents, "
                      "braille transcribers"},
         "offers": offers},
        {"@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": q,
                                             "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in FAQS]},
    ]}


def index_page(request, status=200, **ctx):
    ctx.setdefault("errors", []); ctx.setdefault("form", {})
    if request.query_params.get("for") == "drawing" and not ctx["form"].get("purpose"):
        ctx["form"] = {**ctx["form"], "purpose": "A drawing by my child", "mode": "personal"}
    return page(request, "index.html", status=status, faqs=FAQS, schema=schema_ld(), **ctx)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return index_page(request)


def start_page(request, status=200, **ctx):
    """The order form on its own page: what the "Start an order" buttons open, and where form errors are shown."""
    ctx.setdefault("errors", []); ctx.setdefault("form", {})
    if request.query_params.get("for") == "drawing" and not ctx["form"].get("purpose"):
        ctx["form"] = {**ctx["form"], "purpose": "A drawing by my child", "mode": "personal"}
    return page(request, "start.html", status=status, **ctx)


@app.get("/start", response_class=HTMLResponse)
def start(request: Request):
    return start_page(request)


@app.get("/drawings")
def drawings():
    return RedirectResponse("/#drawings", status_code=301)


def client_ip(request: Request) -> str:
    """The visitor's address. nginx appends the real one to X-Forwarded-For, so take the LAST entry:
    anything before it was sent by the visitor and can be made up."""
    xff = request.headers.get("x-forwarded-for", "")
    if xff.strip():
        return xff.split(",")[-1].strip()
    return request.client.host if request.client else "?"


def visitor_id(request: Request) -> str:
    """Anonymous, non-reversible visitor id (salted hash of IP and browser), only for counting unique people."""
    ip = client_ip(request)
    ua = request.headers.get("user-agent", "")
    return hashlib.sha256(f"{config.VISITOR_SALT}|{ip}|{ua}".encode()).hexdigest()[:16]


def log_interest(kind, email="", message="", source="", visitor=""):
    db.run("INSERT INTO interest(kind, created, email, message, source, visitor) VALUES(?,?,?,?,?,?)",
           kind, time.time(), email[:200], message[:4000], source[:40], visitor)


_beacon_last: dict[str, float] = {}


@app.post("/interest/mail", status_code=204)
def interest_beacon(request: Request):
    """Logs every time someone picks 'mail me printed copies'. Only a burst guard (2 seconds) against scripted spam."""
    v = visitor_id(request)
    now = time.time()
    if now - _beacon_last.get(v, 0) >= 2:
        _beacon_last[v] = now
        log_interest("mail_selected", source="form", visitor=v)
    if len(_beacon_last) > 5000:
        _beacon_last.clear()


@app.get("/mailed-copies", response_class=HTMLResponse)
def mailed_page(request: Request, thanks: int = 0):
    return page(request, "mailed.html", thanks=thanks)


@app.post("/mail-interest")
def mail_interest(request: Request, message: str = Form(""), email: str = Form("")):
    message, email = message.strip(), email.strip()
    if not message and not email:
        return page(request, "mailed.html", status=400, error="Type a short message or your email address so we know what you need.",
                    mi_message=message, mi_email=email)
    if email and not EMAIL_RE.match(email):
        return page(request, "mailed.html", status=400, error="That email address doesn't look right. Check it, or leave it blank.",
                    mi_message=message, mi_email=email)
    log_interest("mail_feedback", email=email, message=message, source="form", visitor=visitor_id(request))
    notify.send("new", "New message about mailed copies.", title="Mailed-copy message",
                url=f"{config.PUBLIC_URL}/admin/feedback")
    mailer.send(config.INFO_EMAIL, "Request: mailed tactile graphics",
                f"Someone asked for mailed tactile copies on {config.PUBLIC_URL}.\n\n"
                f"Email: {email or '(not given)'}\n\nMessage:\n{message or '(no message)'}\n", reply_to=email)
    return RedirectResponse("/mailed-copies?thanks=1", status_code=303)


@app.post("/relay/pair")
async def relay_pair(request: Request):
    try:
        key = (await request.json()).get("key", "")
    except Exception:
        key = ""
    res = mailer.relay_pair(str(key))
    code = {"ok": 200, "already_paired": 409, "window_closed": 403, "bad_key": 400}[res]
    return JSONResponse({"result": res}, status_code=code)


def _relay_auth(request: Request):
    if not mailer.relay_key_ok(request.headers.get("x-nova-key", "")):
        raise HTTPException(401, "bad key")
    mailer.relay_seen()


@app.get("/relay/outbox")
def relay_outbox(request: Request):
    _relay_auth(request)
    rows = db.all_("SELECT id, to_addr AS \"to\", subject, body, reply_to FROM outbox WHERE sent IS NULL ORDER BY id LIMIT 20")
    for r in rows:                      # HTML copy with the logo; the plain text stays as the fallback
        r["html"] = emails.to_html(r["subject"] or "", r["body"] or "")
    return {"messages": rows}


@app.post("/relay/ack")
async def relay_ack(request: Request):
    _relay_auth(request)
    ids = [int(i) for i in (await request.json()).get("ids", []) if str(i).isdigit()][:50]
    for i in ids:
        db.run("UPDATE outbox SET sent=? WHERE id=? AND sent IS NULL", time.time(), i)
    return {"acked": len(ids)}


@app.get("/healthz")
def healthz():
    """Public status for the uptime monitor: 503 when something that customers need is broken.
    It names what is wrong, but no server details."""
    try:                                     # written by deploy/update.sh at each update
        version = open(os.path.join(os.path.dirname(HERE), "VERSION")).read().strip() or "unknown"
    except OSError:
        version = "unknown"
    from app import backup, settings
    checks = {}
    try:
        db.one("SELECT 1 AS x")
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "error"
    checks["converter"] = "ok" if jobs.workers_alive() else "stopped"
    checks["ai"] = "waiting for the AI service" if settings.get("ai_down_since") else "ok"
    try:
        free = shutil.disk_usage(config.DATA_DIR).free
        checks["disk"] = "ok" if free > 1_000_000_000 else "low"
    except OSError:
        checks["disk"] = "error"
    checks["backup"] = backup.health()
    bad = [k for k, v in checks.items() if v not in ("ok", "not set up yet")]
    st = mailer.relay_status()
    body = {"ok": not bad, "problems": bad, "checks": checks, "version": version,
            "email_relay": bool(st.get("paired")), "email_relay_detail": st.get("detail", ""),
            "emails_waiting": st.get("pending", 0), "data_cleanup": _cleanup_status()}
    return JSONResponse(body, status_code=200 if not bad else 503)


def _cleanup_status():
    st = retention.status()
    if not st:
        return "not run yet"
    return {"last_run_minutes_ago": round((time.time() - st["last_run"]) / 60), "removed_so_far": st.get("totals", {})}


def hardening_summary() -> dict:
    """Written by deploy/harden.sh (run once as root by the updater)."""
    try:
        return json.load(open(os.path.join(config.DATA_DIR, "hardening.json")))
    except (OSError, ValueError):
        return {}


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request):
    return page(request, "privacy.html")


@app.get("/terms", response_class=HTMLResponse)
def terms_page(request: Request):
    return page(request, "terms.html")


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return (f"User-agent: *\nAllow: /\nDisallow: /o/\nDisallow: /admin\nDisallow: /packs/\n"
            f"Sitemap: {config.PUBLIC_URL}/sitemap.xml\n")


@app.get("/sitemap.xml")
def sitemap():
    urls = [f"{config.PUBLIC_URL}/", f"{config.PUBLIC_URL}/start", f"{config.PUBLIC_URL}/packs", f"{config.PUBLIC_URL}/privacy", f"{config.PUBLIC_URL}/terms"]
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"  <url><loc>{u}</loc></url>\n" for u in urls) + "</urlset>\n")
    return Response(body, media_type="application/xml")


def _save_upload_pages(files: list[UploadFile], d: str) -> int:
    """Store every uploaded page as src-N.png. Returns page count."""
    import cv2, numpy as np
    n = 0
    total = 0
    for f in files:
        if not f.filename:
            continue
        data = f.file.read()
        ext = os.path.splitext((f.filename or "").lower())[1]
        if ext not in ALLOWED:
            ext = MIME_EXT.get((f.content_type or "").split(";")[0].strip().lower(), ext)
        if ext not in ALLOWED:
            ext = sniff_ext(data) or ext                # trust the contents, not the file name
        if ext not in ALLOWED:
            raise ValueError(f"{f.filename}: please upload a picture (JPG, PNG, HEIC) or a PDF.")
        total += len(data)
        if total > config.MAX_UPLOAD_MB * 1024 * 1024:
            raise ValueError(f"Uploads are limited to {config.MAX_UPLOAD_MB} MB per order.")
        if ext == ".pdf" or data[:5] == b"%PDF-":
            import pymupdf
            try:
                doc = pymupdf.open(stream=data, filetype="pdf")
            except Exception:
                raise ValueError(f"{f.filename}: this PDF couldn't be opened. It may be damaged; "
                                 "try saving or exporting it again.")
            if doc.needs_pass:
                raise ValueError(f"{f.filename}: this PDF is password-protected. Please remove the password "
                                 "(or print it to a new PDF) and upload it again.")
            blank = 0
            for pg in doc:
                if n + 1 > config.MAX_SOURCE_PAGES:
                    raise ValueError(f"Please upload at most {config.MAX_SOURCE_PAGES} pages per order.")
                # 150 dpi, but never more than 5000 px on a side (posters, CAD sheets)
                long_in = max(pg.rect.width, pg.rect.height, 1) / 72
                dpi = max(20, min(150, int(5000 / long_in)))
                try:
                    pix = pg.get_pixmap(dpi=dpi)
                except Exception:
                    raise ValueError(f"{f.filename}: page {pg.number + 1} couldn't be read.")
                if _is_blank(pix.samples, pix.n):
                    blank += 1                  # "this page intentionally left blank": skip, don't charge
                    continue
                n += 1
                pix.save(os.path.join(d, f"src-{n:02d}.png"))
            continue
        if ext in (".heic", ".heif"):
            try:
                import pillow_heif
                pillow_heif.register_heif_opener()
            except Exception:
                pass
        n += 1
        if n > config.MAX_SOURCE_PAGES:
            raise ValueError(f"Please upload at most {config.MAX_SOURCE_PAGES} pages per order.")
        try:
            img = normalise_picture(data)
        except ValueError as e:
            raise ValueError(f"{f.filename}: {e}")
        except Exception:
            if ext in (".heic", ".heif"):
                raise ValueError(f"{f.filename}: this iPhone photo format couldn't be read. Please send it as JPG.")
            raise ValueError(f"{f.filename}: this file couldn't be read as a picture.")
        img.save(os.path.join(d, f"src-{n:02d}.png"))
    return n


def _is_blank(samples: bytes, channels: int = 3) -> bool:
    """True for a page with nothing on it (almost every pixel the same)."""
    import numpy as np
    a = np.frombuffer(samples, np.uint8)
    if a.size == 0:
        return True
    a = a[::max(1, channels)][::7]
    return float(a.std()) < 2.0 and (a < a.mean() - 60).sum() < 20


def sniff_ext(data: bytes) -> str:
    if data[:5] == b"%PDF-":
        return ".pdf"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftyphevc"):
        return ".heic"
    try:
        from PIL import Image
        Image.open(io.BytesIO(data)).verify()
        return ".png"                     # any raster PIL can read goes through normalise_picture
    except Exception:
        return ""


_cap_alerted = {"day": ""}


def page_limits(n: int, email: str, ip: str) -> str:
    """'' if this upload may go ahead, else a message for the customer."""
    since = time.time() - 86400
    total = db.one("SELECT COALESCE(SUM(source_pages),0) AS n FROM orders WHERE created>?", since)["n"]
    if total + n > config.DAILY_PAGE_CAP:
        day = time.strftime("%Y-%m-%d")
        if _cap_alerted["day"] != day:
            _cap_alerted["day"] = day
            mailer.send(config.NOTIFY_EMAIL, "Tactile graphics: daily page cap reached",
                        f"New uploads are paused: {total} pages were converted in the last 24 hours, and the cap "
                        f"is {config.DAILY_PAGE_CAP} (DAILY_PAGE_CAP on the server). Raise it with set-secret.sh "
                        f"if this is real demand.\n\nAdmin: {config.PUBLIC_URL}/admin\n")
        return ("We're very busy right now and can't take new uploads for a few hours. Please try again later, "
                "or email info@novastraining.com.")
    unpaid = db.one("SELECT COALESCE(SUM(source_pages),0) AS n FROM orders WHERE created>? AND status!='paid' "
                    "AND (ip=? OR lower(email)=lower(?))", since, ip, email)["n"]
    if unpaid + n > config.FREE_PAGES_PER_DAY:
        return (f"You've reached today's limit of {config.FREE_PAGES_PER_DAY} pages of free proofs. Pay for an "
                "earlier proof, or try again tomorrow. Schools that need more can email info@novastraining.com.")
    return ""


def normalise_picture(data: bytes):
    """Any uploaded picture -> upright RGB on white. Phones store rotation in EXIF; web diagrams are often
    transparent PNGs, whose see-through background must become white, not black."""
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 120_000_000
    im = Image.open(io.BytesIO(data))
    w, h = im.size
    if w * h > 80_000_000:                       # checked before decoding: a 15000x15000 image needs >1 GB
        im.draft("RGB", (5000, 5000))            # JPEGs can be decoded smaller directly
        if im.size[0] * im.size[1] > 80_000_000:
            raise ValueError("this picture is too large (over 80 megapixels). Please send a smaller copy.")
    if min(w, h) < 100:
        raise ValueError("this picture is too small to read. Please send a larger or clearer copy.")
    if max(w, h) / max(min(w, h), 1) > 12:
        raise ValueError("this picture is a very long, thin strip. Please crop it to the part you need.")
    im.seek(0)                                   # first frame of an animated GIF
    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, im)
    im = im.convert("RGB")
    if max(im.size) > 5000:                      # huge scans/photos: plenty of detail at 5000 px
        im.thumbnail((5000, 5000))
    if _is_blank(im.convert("L").tobytes(), 1):
        raise ValueError("this picture looks blank. Please check you chose the right file.")
    return im


@app.post("/order")
async def create_order(request: Request, files: list[UploadFile] = File(default=[]),
                       email: str = Form(""), name: str = Form(""), purpose: str = Form(""),
                       code: str = Form("ueb2"), math_code: str = Form("ueb"), paper: str = Form("letter"),
                       mode: str = Form(""), subjects: str = Form(""), rights: str = Form(""),
                       delivery: str = Form("digital"), test_key: str = Form(""), draft: str = Form("")):
    testing = test_key_ok(test_key)
    if not testing and security.record("order", client_ip(request), security.ORDERS_WINDOW) > security.ORDERS_MAX:
        return start_page(request, status=429, errors=[("files", "Too many uploads from your connection in the "
                          "last few minutes. Please wait 10 minutes and try again.")], form={})
    form = {"email": email, "name": name, "purpose": purpose, "code": code, "math_code": math_code, "delivery": delivery,
            "paper": paper, "mode": mode, "subjects": subjects, "rights": bool(rights)}
    if delivery == "mail":
        log_interest("mail_selected", email=email.strip(), message=purpose.strip(), source="order-submit",
                     visitor=visitor_id(request))
        return page(request, "mailed.html", mi_email=email.strip(), mi_message=purpose.strip())
    errors = []
    if not EMAIL_RE.match(email.strip()):
        errors.append(("email", "Enter your email address so we can send your proof link." if not email.strip() else
                       "That email address doesn't look complete. Check it has an @ and an ending like .com or .org."))
    if code not in TEXT_NAMES:
        errors.append(("code", "Choose a braille code."))
    if math_code not in MATH_NAMES:
        errors.append(("math_code", "Choose a code for math."))
    if paper not in config.PAPERS:
        errors.append(("paper", "Choose the paper you'll print on."))
    if mode not in ("personal", "professional"):
        errors.append(("mode", "Choose whether this is a personal picture or for school or work."))
    elif mode == "professional" and not purpose.strip():
        errors.append(("purpose", "For school or work, tell us what the reader needs from the page."))
    if not rights:
        errors.append(("rights", "Confirm you have the right to make an accessible copy of this material."))
    # The pages are saved first, into a holding folder, so a mistake elsewhere on the form doesn't mean
    # choosing (or taking) the photos again: the form remembers the folder and says the files were kept.
    drafts = os.path.join(config.DATA_DIR, "drafts")
    held, names, n = "", [], 0
    if any(f.filename for f in files):
        held = secrets.token_urlsafe(16)
        hd = os.path.join(drafts, held)
        os.makedirs(hd, exist_ok=True)
        try:
            n = await run_in_threadpool(_save_upload_pages, files, hd)   # keep the site responsive
            if n == 0:
                raise ValueError("No pages with anything on them were found in your upload.")
            names = [f.filename for f in files if f.filename][:40]
            json.dump(names, open(os.path.join(hd, "names.json"), "w"))
        except ValueError as e:
            errors.insert(0, ("files", str(e)))
            import shutil; shutil.rmtree(hd, ignore_errors=True)
            held = ""
    elif re.fullmatch(r"[A-Za-z0-9_-]{20,30}", draft or "") and os.path.isdir(os.path.join(drafts, draft)):
        held = draft
        hd = os.path.join(drafts, held)
        n = len([f for f in os.listdir(hd) if f.startswith("src-")])
        try:
            names = json.load(open(os.path.join(hd, "names.json")))
        except (OSError, ValueError):
            names = []
    else:
        errors.insert(0, ("files", "Choose at least one picture or PDF to upload."))
    oid = secrets.token_hex(6)
    d = jobs.order_dir(oid)
    ip = client_ip(request)
    if not errors:
        limit_msg = "" if testing else page_limits(n, email.strip(), ip)
        if limit_msg:
            errors.append(("files", limit_msg))
    if errors:
        return start_page(request, status=400, errors=errors, form=form, held=held, held_names=names, held_pages=n)
    os.makedirs(os.path.dirname(d), exist_ok=True)
    os.rename(os.path.join(drafts, held), d)                # the held pages become the order's pages
    try:
        os.remove(os.path.join(d, "names.json"))
    except OSError:
        pass
    token = secrets.token_urlsafe(18)
    now = time.time()
    db.run("""INSERT INTO orders(id, token, email, name, created, updated, status, code, math_code, purpose, source_pages)
              VALUES(?,?,?,?,?,?,?,?,?,?,?)""", oid, token, email.strip(), name.strip()[:100], now, now,
           "queued", code, math_code, purpose.strip()[:1500], n)
    db.run("UPDATE orders SET ip=?, test=?, paper=?, mode=?, subjects=? WHERE id=?", ip[:64], 1 if testing else 0,
           paper, mode, subjects.strip()[:300], oid)
    notify.send("new", f"New order {oid}: {n} page{'s' if n != 1 else ''}"
                + (f" from {name.strip()[:60]}" if name.strip() else ""), url=notify.order_url(oid), test_order=testing)
    db.add_message(oid, "customer", f"Placed the order ({n} page{'s' if n != 1 else ''}). What the reader needs: "
                   f"{purpose.strip()[:1500] or '(not given)'}")
    jobs.enqueue(oid)
    link = f"{config.PUBLIC_URL}/o/{oid}?t={token}"
    n_pages = (db.one("SELECT source_pages FROM orders WHERE id=?", oid) or {}).get("source_pages") or 0
    if n_pages >= config.BIG_ORDER_PAGES:         # small orders are proofed in a minute or two: skip this email
        mailer.send(email.strip(), "We're making your tactile graphics", emails.order_received(link, n_pages))
    return RedirectResponse(f"/o/{oid}?t={token}&new=1", status_code=303)


def proof_words(oid: str, pages: int) -> list[dict]:
    """The words in each page's braille (titles and drawing labels), so a customer who can't see the preview
    can check them before paying."""
    from app.braille import _seg_plain
    out = []
    for i in range(1, (pages or 0) + 1):
        try:
            sc = json.load(open(os.path.join(jobs.order_dir(oid), f"scene-{i}.json")))
        except (OSError, ValueError):
            continue
        if sc.get("status") == "not_workable":
            continue
        labels = []
        for it in sc.get("items", []):
            if it.get("type") == "figure":
                for lb in it.get("labels", []):
                    w = "".join(_seg_plain(sg) for sg in lb.get("segments", [])).strip()
                    if w and w not in labels:
                        labels.append(w)
        if labels or sc.get("title"):
            out.append({"page": i, "title": sc.get("title") or "", "labels": labels[:80]})
    return out


@app.get("/o/{oid}", response_class=HTMLResponse)
def order_page(request: Request, oid: str, t: str = "", new: int = 0, msg: str = ""):
    o = get_order(oid, t)
    prev_dir = os.path.join(jobs.order_dir(oid), "preview")
    previews = sorted(os.listdir(prev_dir)) if os.path.isdir(prev_dir) else []
    return page(request, "order.html", o=o, t=t, new=new, msg=msg, previews=previews, formats=order_formats(oid),
                status_text=("This order was cancelled after it was paid for."
                             if o["status"] == "cancelled" and (o.get("paid_at") or o.get("paid_via"))
                             else STATUS_TEXT.get(o["status"], o["status"])),
                notes=json.loads(o["notes"] or "[]"), packs=config.PACKS, test=is_test(o),
                skipped=json.loads(o.get("skipped") or "[]") if o["status"] == "proof" else [],
                link=f"{config.PUBLIC_URL}/o/{oid}?t={t}", discount=discounts.get(o.get("discount_code") or ""),
                off=discounts.order_discount(o), total=discounts.final_cents(o),
                words=proof_words(oid, o.get("source_pages")) if o["status"] == "proof" else [])


@app.get("/o/{oid}/scene/{n}.json")
def scene_json(oid: str, n: int, t: str = "", raw: int = 0):
    o = get_order(oid, t)
    path = os.path.join(jobs.order_dir(oid), f"{'raw' if raw else 'scene'}-{n}.json")
    if not is_test(o) or not os.path.exists(path):
        raise HTTPException(404)
    return FileResponse(path, media_type="application/json")


@app.get("/o/{oid}/status.json")
def order_status(oid: str, t: str = ""):
    o = get_order(oid, t)
    text = STATUS_TEXT.get(o["status"], o["status"])
    if o["status"] == "cancelled" and (o.get("paid_at") or o.get("paid_via")):
        text = "This order was cancelled after it was paid for."
    return JSONResponse({"status": o["status"], "text": text})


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
    with order_lock(oid):
        if not db.update_order_if(oid, "proof", status="revising", feedback=feedback.strip()[:2000],
                                  revisions=o["revisions"] + 1, paypal_order_id=None, ai_retries=0, ai_wait_until=None):
            return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    db.add_message(oid, "customer", f"Asked for changes: {feedback.strip()[:2000]}")
    notify.send("new", f"Order {oid}: the customer asked for changes.", title="Change request",
                url=notify.order_url(oid), test_order=bool(o.get("test")))
    jobs.enqueue(oid)
    return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)


# ------------------------------------------------------------------ paying
def needs_decision(o) -> bool:
    return bool(json.loads(o.get("skipped") or "[]")) and not o.get("partial_ok")


@app.post("/o/{oid}/partial")
def partial_choice(oid: str, t: str = "", choice: str = Form("")):
    o = get_order(oid, t)
    if o["status"] != "proof":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    if choice == "cancel":
        db.update_order(oid, status="cancelled")
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    db.update_order(oid, partial_ok=1)
    return RedirectResponse(f"/o/{oid}?t={t}&msg=partial_ok", status_code=303)


@app.post("/o/{oid}/delete")
def delete_order(oid: str, t: str = "", confirm: str = Form("")):
    """Customer deletes their uploads, files and details now."""
    o = get_order(oid, t)
    if o["status"] in ("queued", "processing", "revising"):
        return RedirectResponse(f"/o/{oid}?t={t}&msg=delete_wait#delete", status_code=303)
    if confirm != "yes":
        return RedirectResponse(f"/o/{oid}?t={t}&msg=delete_confirm#delete", status_code=303)
    retention.forget_order(oid, status="deleted")
    return RedirectResponse(f"/o/{oid}?t={t}&msg=deleted", status_code=303)


@app.get("/o/{oid}/reminders", response_class=HTMLResponse)
def reminders_page(request: Request, oid: str, t: str = "", done: int = 0):
    """A page with a button (not a link that acts), so email scanners that open links can't switch these off."""
    o = get_order(oid, t)
    return page(request, "reminders.html", what=f"order {oid}", action=f"/o/{oid}/reminders?t={t}",
                off=bool(o.get("no_reminders")), done=done)


@app.post("/o/{oid}/reminders")
def reminders_set(oid: str, t: str = "", on: str = Form("")):
    get_order(oid, t)
    db.update_order(oid, no_reminders=0 if on else 1)
    return RedirectResponse(f"/o/{oid}/reminders?t={t}&done=1", status_code=303)


_order_locks: dict = {}
_order_locks_guard = threading.Lock()


def order_lock(oid: str) -> threading.Lock:
    """One request at a time may pay for, or change, an order (double clicks, two PayPal returns)."""
    with _order_locks_guard:
        if len(_order_locks) > 5000:
            _order_locks.clear()
        return _order_locks.setdefault(oid, threading.Lock())


@app.post("/o/{oid}/pay/paypal")
def pay_paypal(oid: str, t: str = ""):
    o = get_order(oid, t)
    if o["status"] != "proof":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    if needs_decision(o):
        return RedirectResponse(f"/o/{oid}?t={t}&msg=decide_first#decide", status_code=303)
    total = discounts.final_cents(o)
    if total <= 0:                                   # a discount code covers it all
        return RedirectResponse(f"/o/{oid}?t={t}#pay", status_code=303)
    ret = f"{config.PUBLIC_URL}/o/{oid}/paypal-return?t={t}"
    try:
        pid, url = paypal.create_order(total, f"Tactile graphics order {oid} ({o['workable_pages']} page(s))",
                                       f"order:{oid}", ret, f"{config.PUBLIC_URL}/o/{oid}?t={t}&msg=cancelled")
    except Exception:
        log.warning("PayPal checkout failed for %s", oid, exc_info=True)
        return RedirectResponse(f"/o/{oid}?t={t}&msg=paypal_down#pay", status_code=303)
    db.run("INSERT OR REPLACE INTO payments(paypal_order_id, kind, ref, amount_cents, status, created) VALUES(?,?,?,?,?,?)",
           pid, "order", oid, total, "created", time.time())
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
    db.run("UPDATE payments SET status=?, captured=?, raw=?, capture_id=? WHERE paypal_order_id=?",
           "captured" if ok else "failed", time.time(), json.dumps(raw)[:20000], paypal.capture_id(raw), pid)
    return ok


@app.get("/o/{oid}/paypal-return")
def paypal_return(oid: str, t: str = "", token: str = ""):
    get_order(oid, t)
    msg = finish_paypal(oid, token)
    if msg == "already":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    return RedirectResponse(f"/o/{oid}?t={t}&msg={msg}" + ("#pay" if msg in ("price_changed", "discount_bad") else ""),
                            status_code=303)


def finish_paypal(oid: str, token: str) -> str:
    """Capture an approved PayPal checkout for an order and mark it paid. Used by the customer's return from
    PayPal and by the sweep that catches customers who approved but closed the tab. Returns a message code:
    paid, already, payment_failed, price_changed or discount_bad."""
    with order_lock(oid):
        o = db.one("SELECT * FROM orders WHERE id=?", oid)
        if not o:
            return "payment_failed"
        if o["status"] == "paid":
            return "already"
        if o["status"] != "proof" or not token or token != o["paypal_order_id"]:
            return "payment_failed"
        pay = db.one("SELECT * FROM payments WHERE paypal_order_id=?", token)
        if not pay or pay["amount_cents"] != discounts.final_cents(o):
            # the order changed after the customer left for PayPal (a revision, or a code added or removed):
            # don't take the old amount; they pay again at today's price
            db.update_order(oid, paypal_order_id=None)
            return "price_changed"
        off = max(0, (o.get("price_cents") or 0) - pay["amount_cents"])
        code = o.get("discount_code") or ""
        if off and not discounts.take_use(code):      # the code ran out while this customer was at PayPal
            db.update_order(oid, paypal_order_id=None)
            return "discount_bad"
        try:
            ok = _capture_checked(token, "order", oid)
        except Exception:
            if off:
                discounts.give_back(code)
            log.warning("PayPal capture error for %s:\n%s", oid, traceback.format_exc())
            return "payment_failed"
        if not ok and off:
            discounts.give_back(code)
        if ok and db.update_order_if(oid, "proof", status="paid", paid_via="paypal", paid_at=time.time()):
            discounts.mark_used(oid, off=off, count=False)
            _paid_mail(oid)
            return "paid"
        if ok:          # money was taken but the order had moved on: never lose it silently
            notify.send("failed", f"Order {oid}: a PayPal payment was captured but the order was no longer a proof. "
                        "Check it and refund or mark paid.", url=notify.order_url(oid), test_order=bool(o.get("test")))
        else:
            notify.send("failed", f"Order {oid}: PayPal capture failed or the amount didn't match. Check PayPal.",
                        url=notify.order_url(oid), test_order=bool(o.get("test")))
        return "payment_failed"


def sweep_paypal(now: float | None = None) -> int:
    """Customers who approved a payment on PayPal but never came back (closed the tab, lost signal): capture it
    for them, so they get their files and PayPal doesn't leave the approval hanging. Runs from the hourly job."""
    now = now or time.time()
    done = 0
    for pay in db.all_("SELECT p.paypal_order_id, p.ref FROM payments p JOIN orders o ON o.id=p.ref "
                       "WHERE p.kind='order' AND p.status='created' AND o.status='proof' "
                       "AND o.paypal_order_id=p.paypal_order_id AND p.created BETWEEN ? AND ?",
                       now - 72 * 3600, now - 15 * 60):
        try:
            if paypal.order_status(pay["paypal_order_id"]) != "APPROVED":
                continue
        except Exception:
            log.warning("PayPal status check failed for %s", pay["ref"], exc_info=True)
            continue
        if finish_paypal(pay["ref"], pay["paypal_order_id"]) == "paid":
            done += 1
            admin_log("order", pay["ref"], "PayPal payment captured by the hourly check (customer didn't return)")
    return done


@app.post("/o/{oid}/discount")
def apply_discount(oid: str, t: str = "", discount_code: str = Form(""), remove: str = Form("")):
    o = get_order(oid, t)
    if o["status"] != "proof":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    if remove:
        db.update_order(oid, discount_code=None)
        return RedirectResponse(f"/o/{oid}?t={t}&msg=discount_removed#pay", status_code=303)
    d = discounts.get(discount_code)
    why = discounts.problem(d)
    if why:
        r = RedirectResponse(f"/o/{oid}?t={t}&msg=discount_bad#pay", status_code=303)
        r.headers["x-guess-miss"] = "1"                     # counts toward the guessing limit
        return r
    db.update_order(oid, discount_code=d["code"])
    return RedirectResponse(f"/o/{oid}?t={t}&msg=discount_ok#pay", status_code=303)


@app.post("/o/{oid}/pay/free")
def pay_free(oid: str, t: str = ""):
    """An order whose discount code covers the whole price."""
    get_order(oid, t)
    with order_lock(oid):
        o = get_order(oid, t)
        if o["status"] != "proof" or needs_decision(o) or discounts.final_cents(o) > 0:
            return RedirectResponse(f"/o/{oid}?t={t}#pay", status_code=303)
        off = discounts.order_discount(o)
        conn = db.conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not discounts.take_use(o.get("discount_code") or ""):
                conn.execute("ROLLBACK")
                return RedirectResponse(f"/o/{oid}?t={t}&msg=discount_bad#pay", status_code=303)
            if not db.update_order_if(oid, "proof", status="paid", paid_via="discount", paid_at=time.time(),
                                      discount_cents=off):
                conn.execute("ROLLBACK")
                return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    admin_log("order", oid, "paid with discount code", o.get("discount_code") or "")
    _paid_mail(oid)
    return RedirectResponse(f"/o/{oid}?t={t}&msg=paid", status_code=303)


def admin_log(kind: str, ref: str, action: str, detail: str = ""):
    db.run("INSERT INTO admin_log(created, kind, ref, action, detail) VALUES(?,?,?,?,?)",
           time.time(), kind, ref, action, (detail or "")[:1000])


@app.post("/o/{oid}/pay/pack")
def pay_pack(oid: str, t: str = "", pack_code: str = Form("")):
    get_order(oid, t)
    with order_lock(oid):
        return _pay_pack(oid, t, pack_code)


def _pay_pack(oid, t, pack_code):
    o = get_order(oid, t)
    if o["status"] != "proof":
        return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
    if needs_decision(o):
        return RedirectResponse(f"/o/{oid}?t={t}&msg=decide_first#decide", status_code=303)
    code = pack_code.strip().upper()
    need = o["workable_pages"]
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute("UPDATE orders SET status='paid', paid_via='pack', pack_code=?, paid_at=?, updated=? "
                           "WHERE id=? AND status='proof'", (code, time.time(), time.time(), oid))
        if cur.rowcount != 1:                    # already paid by a second click
            conn.execute("ROLLBACK")
            return RedirectResponse(f"/o/{oid}?t={t}", status_code=303)
        cur = conn.execute("UPDATE packs SET pages_left = pages_left - ? WHERE code=? AND status='active' AND pages_left >= ?",
                           (need, code, need))
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            p = db.one("SELECT * FROM packs WHERE code=?", code)
            m = "pack_short" if p and p["status"] == "active" else "pack_unknown"
            return RedirectResponse(f"/o/{oid}?t={t}&msg={m}", status_code=303)
        conn.execute("INSERT INTO pack_uses(code, order_id, pages, created) VALUES(?,?,?,?)", (code, oid, need, time.time()))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    _paid_mail(oid)
    return RedirectResponse(f"/o/{oid}?t={t}&msg=paid", status_code=303)


def _paid_mail(oid):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    how = {"paypal": "PayPal", "pack": "a page pack", "discount": "a discount code"}.get(o.get("paid_via"), "")
    amount = f"${discounts.final_cents(o) / 100:.2f}" if o.get("paid_via") == "paypal" else ""
    notify.send("paid", f"Order {oid} paid" + (f": {amount}" if amount else "") + (f" by {how}" if how else "")
                + f", {o.get('workable_pages') or 0} page{'s' if (o.get('workable_pages') or 0) != 1 else ''}.",
                url=notify.order_url(oid), test_order=bool(o.get("test")))
    link = f"{config.PUBLIC_URL}/o/{oid}?t={o['token']}"
    mailer.send(o["email"], "Your tactile graphics are ready to download", emails.paid(link, o))
    mailer.send(config.NOTIFY_EMAIL, f"Paid tactile order {oid}",
                f"{o['email']} paid for order {oid} ({o['workable_pages']} page(s)) via {o['paid_via']}.")


DOWNLOADS = {   # fmt: (file in the order folder, media type, extension)
    "swell": ("tactile.pdf", "application/pdf", "pdf"),
    "viewplus": ("tactile-viewplus.pdf", "application/pdf", "pdf"),
    "index": ("tactile-index.zip", "application/zip", "zip"),
    "brf": ("tactile.brf", "text/plain", "brf"),
}


def order_formats(oid):
    d = jobs.order_dir(oid)
    return {k: os.path.exists(os.path.join(d, v[0])) for k, v in DOWNLOADS.items()}


@app.get("/o/{oid}/download")
def download(oid: str, t: str = "", fmt: str = "swell"):
    o = get_order(oid, t)
    if o["status"] != "paid" and not (is_test(o) and o["status"] == "proof"):
        raise HTTPException(402, "This order hasn't been paid yet.")
    if o.get("files_deleted"):
        raise HTTPException(410, "These files were deleted 90 days after payment, as our privacy policy says. "
                                 "Email info@novastraining.com if you need them made again.")
    name, media, ext = DOWNLOADS.get(fmt, DOWNLOADS["swell"])
    path = os.path.join(jobs.order_dir(oid), name)
    if not os.path.exists(path):
        raise HTTPException(404, "That format isn't available for this order.")
    suffix = "" if fmt == "swell" else f"-{fmt}"
    return FileResponse(path, media_type=media, filename=f"tactile-graphics-{oid}{suffix}.{ext}")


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
        errors.append(("email", "Enter your email address so we can send your pack code." if not email.strip() else
                       "That email address doesn't look complete. Check it has an @ and an ending like .com or .org."))
    if errors:
        return page(request, "packs.html", status=400, packs=config.PACKS, msg="", errors=errors,
                    form={"pack": pack, "email": email})
    p = config.PACKS[pack]
    code = new_pack_code()
    db.run("INSERT INTO packs(code, email, pages_total, pages_left, created, source, status) VALUES(?,?,?,?,?,?,?)",
           code, email.strip(), p["pages"], p["pages"], time.time(), "paypal", "pending")
    ret = f"{config.PUBLIC_URL}/packs/return?code={code}"
    try:
        pid, url = paypal.create_order(p["cents"], f"Nova's Training tactile graphics {p['name']}", f"pack:{code}",
                                       ret, f"{config.PUBLIC_URL}/packs?msg=cancelled")
    except Exception:
        log.warning("PayPal checkout failed for a pack", exc_info=True)
        db.run("DELETE FROM packs WHERE code=? AND status='pending'", code)
        return RedirectResponse("/packs?msg=payment_failed", status_code=303)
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
        mailer.send(p["email"], "Your Nova's Training page pack code", emails.pack(code, p["pages_total"]))
        mailer.send(config.NOTIFY_EMAIL, "Page pack sold", f"{p['email']} bought {p['pages_total']} pages ({code}).")
        notify.send("paid", f"Page pack sold: {p['pages_total']} pages ({code}).", title="Page pack sold",
                    url=f"{config.PUBLIC_URL}/admin/pack/{code}")
    p = db.one("SELECT * FROM packs WHERE code=?", code)
    return page(request, "pack_done.html", p=p)


@app.get("/packs/reminders", response_class=HTMLResponse)
def pack_reminders_page(request: Request, code: str = "", done: int = 0):
    p = db.one("SELECT * FROM packs WHERE code=?", code.strip().upper()) if code else None
    if not p:
        raise HTTPException(404, "Pack not found.")
    return page(request, "reminders.html", what=f"page pack {p['code']}", action=f"/packs/reminders?code={p['code']}",
                off=bool(p.get("no_reminders")), done=done)


@app.post("/packs/reminders")
def pack_reminders_set(code: str = "", on: str = Form("")):
    p = db.one("SELECT * FROM packs WHERE code=?", code.strip().upper()) if code else None
    if not p:
        raise HTTPException(404, "Pack not found.")
    db.run("UPDATE packs SET no_reminders=? WHERE code=?", 0 if on else 1, p["code"])
    return RedirectResponse(f"/packs/reminders?code={p['code']}&done=1", status_code=303)


@app.get("/packs/balance", response_class=HTMLResponse)
def pack_balance(request: Request, code: str = ""):
    p = db.one("SELECT * FROM packs WHERE code=? AND status='active'", code.strip().upper()) if code else None
    resp = page(request, "pack_balance.html", code=code, p=p, looked=bool(code))
    if code and not p:
        resp.headers["x-guess-miss"] = "1"
    return resp


# ------------------------------------------------------------------ admin


# ------------------------------------------------------------------ admin dashboard (app/admin_routes.py)
from app import admin_routes  # noqa: E402  (imported last: it uses the helpers above)
app.include_router(admin_routes.router)
