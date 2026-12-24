"""Admin dashboard: overview, orders, packs, discount codes and mailed-copy messages.
Every change made here is written to admin_log and shown on the order or pack page."""
from __future__ import annotations
import json, os, re, time
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from app import settings, config, db, discounts, emails, jobs, mailer, paypal, retention
from app.pricing import dollars
from app.main import (EMAIL_RE, STATUS_TEXT, admin, admin_log, new_pack_code, page)

router = APIRouter(prefix="/admin", dependencies=[Depends(admin)])

ADMIN_FILE = re.compile(r"^(scene|raw)-\d+\.json$|^tactile(-viewplus|-lines)?\.pdf$|^tactile-index\.zip$"
                        r"|^tactile\.brf$|^src-\d+\.png$")
INSTRUCTABLE = ("proof", "not_workable", "failed", "cancelled", "paid")
SETTABLE = ("queued", "proof", "paid", "cancelled", "refunded", "not_workable", "failed")
COST_URL, USAGE_URL = "https://platform.claude.com/cost", "https://platform.claude.com/usage"


# ------------------------------------------------------------------ helpers
def mailto(email: str, subject: str, body: str = "") -> str:
    return f"mailto:{quote(email or '', safe='@')}?subject={quote(subject)}&body={quote(body)}"


def order_link(o) -> str:
    return f"{config.PUBLIC_URL}/o/{o['id']}?t={o['token']}"


def customer_name(email: str, name: str = "") -> str:
    """The name the customer gave, or the one from their latest order that has a name."""
    if (name or "").strip():
        return name.strip()
    if not email:
        return ""
    r = db.one("SELECT name FROM orders WHERE lower(email)=lower(?) AND COALESCE(name,'') != '' "
               "ORDER BY created DESC LIMIT 1", email)
    return (r or {}).get("name") or ""


def greeting(email: str, name: str = "") -> str:
    n = customer_name(email, name)
    return f"Hi {n.split()[0]}," if n else "Hi,"


def order_draft(o) -> tuple[str, str]:
    return (f"Your tactile graphics order {o['id']}",
            f"{greeting(o['email'], o.get('name'))}\n\n\n\nYour order page: {order_link(o)}\n\nNem")


def pack_draft(p) -> tuple[str, str]:
    return (f"Your Nova's Training page pack {p['code']}",
            f"{greeting(p['email'])}\n\n\n\nYour pack code: {p['code']}\n"
            f"Check what's left: {config.PUBLIC_URL}/packs/balance\n\nNem")


def order_mailto(o) -> str:
    subject, body = order_draft(o)
    return mailto(o["email"], subject, body + "\nNova's Training")


class SafeCSV:
    """csv.writer that stops spreadsheet programs running customer text as a formula (=, +, -, @ at the start)."""
    def __init__(self, out):
        import csv
        self.w = csv.writer(out)

    def writerow(self, row):
        self.w.writerow([("'" + c) if isinstance(c, str) and c[:1] in ("=", "+", "-", "@", "\t", "\r") else c
                         for c in row])


def cents(text: str) -> int | None:
    """'12.50' or '$12.50' -> 1250; blank -> None; anything else -> -1."""
    t = (text or "").strip().replace("$", "").replace(",", "")
    if not t:
        return None
    try:
        v = round(float(t) * 100)
    except ValueError:
        return -1
    return v if v >= 0 else -1


def back(url: str, msg: str = "", err: str = ""):
    url, _, frag = url.partition("#")
    sep = "&" if "?" in url else "?"
    q = (f"msg={quote(msg[:300])}" if msg else "") + (f"&err={quote(err[:300])}" if err else "")
    out = f"{url}{sep}{q.lstrip('&')}" if q else url
    return RedirectResponse(out + (f"#{frag}" if frag else ""), status_code=303)


def ai_cost(o) -> float:
    if o.get("ai_usd") is not None:                 # kept per call at the model's own price
        return float(o["ai_usd"])
    return tokens_cost(o.get("ai_in") or 0, o.get("ai_out") or 0, o.get("ai_cw") or 0, o.get("ai_cr") or 0)


def tokens_cost(i, o, cw=0, cr=0):
    """Estimated dollars: uncached input, output, and cache writes/reads at their multiples of the input price."""
    return (i * config.AI_PRICE_IN + o * config.AI_PRICE_OUT
            + cw * config.AI_PRICE_IN * config.AI_CACHE_WRITE_MULT
            + cr * config.AI_PRICE_IN * config.AI_CACHE_READ_MULT) / 1e6


def cache_report(since):
    """What prompt caching did since a time: calls that reused the cache, and dollars saved (negative = cost)."""
    r = db.one("SELECT COUNT(*) AS n, COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(cache_write),0) AS cw, "
               "COALESCE(SUM(cache_read),0) AS cr, COALESCE(SUM(CASE WHEN cache_read>0 THEN 1 END),0) AS hits "
               "FROM ai_calls WHERE created > ? AND cached=1", since)
    p = config.AI_PRICE_IN / 1e6
    with_cache = r["cw"] * p * config.AI_CACHE_WRITE_MULT + r["cr"] * p * config.AI_CACHE_READ_MULT
    without = (r["cw"] + r["cr"]) * p
    pages = db.one("SELECT AVG(source_pages) AS a FROM orders WHERE created > ? AND COALESCE(ai_in,0) > 0", since)["a"]
    return {"pages": r["n"], "hits": r["hits"], "hit_share": (r["hits"] / r["n"]) if r["n"] else 0,
            "saved": without - with_cache, "with_cache": with_cache, "without": without,
            "avg_pages": pages or 0, "on": settings.get("prompt_cache")}


@router.post("/settings/model")
def set_model(model: str = Form("")):
    from app import ai
    if model not in ai.MODELS:
        return back("/admin#model", err="Unknown model.")
    settings.set("ai_model", model)
    admin_log("settings", "", "AI model set to " + ai.MODELS[model])
    return back("/admin#model", "New pages will be made with " + ai.MODELS[model] + ".")


def launch_state() -> dict:
    """Everything that must be right before taking real money, for the top of the admin page."""
    from app import backup
    from app.main import test_key_hash
    st = backup.status()
    items = [
        ("PayPal", paypal.mode() == "live",
         "live: real payments" if paypal.mode() == "live" else "sandbox: test payments only (PayPal page)"),
        ("Test mode", not test_key_hash(),
         "off" if not test_key_hash() else "on: orders made with the test key download without paying"),
        ("Test inbox", not mailer.test_inbox(),
         "none set" if not mailer.test_inbox() else f"emails to {mailer.test_inbox()} are not sent"),
        ("Gemini key", bool(settings.get("gemini_key")), "saved" if settings.get("gemini_key") else "not saved"),
        ("Nightly backup", st["health"] == "ok", st["health"]),
        ("Off-site backup copy", st["offsite_ready"] and st["health"] == "ok",
         "set up" if st["offsite_ready"] else "not set up yet (Backups page)"),
    ]
    dep = backup.deploy_status()
    return {"items": items, "ready": all(ok for _, ok, _ in items), "deploy": dep}


@router.post("/settings/test-mode")
def test_mode_off(confirm: str = Form("")):
    if not confirm:
        return back("/admin#launch", err="Tick the box to confirm turning test mode off.")
    settings.set("test_key_hash", "")
    admin_log("settings", "", "test mode turned off")
    msg = "Test mode is off. The test key no longer skips payment."
    if config.TEST_KEY_HASH:
        msg += " (The server's settings file still sets a test key; Claude Code on the server must clear it.)"
    return back("/admin#launch", msg)


# ------------------------------------------------------------------ backups
@router.get("/backups", response_class=HTMLResponse)
def backups_page(request: Request, msg: str = "", err: str = ""):
    from app import backup
    st = backup.status()
    key = settings.get("backup_enc_key") or ""
    return page(request, "admin_backups.html", msg=msg, err=err, st=st, enc_key=key,
                s3=settings.get("backup_s3") or {})


@router.post("/backups/run")
def backups_run():
    from app import backup
    r = backup.run("by hand")
    admin_log("backup", "", "backup made by hand" if r.get("ok") else "backup failed: " + r.get("error", ""))
    if not r.get("ok"):
        return back("/admin/backups", err="The backup failed: " + r.get("error", ""))
    off = r.get("offsite")
    extra = "" if off is None else (" Copied off the server." if off.get("ok") else
                                    " But the off-site copy failed: " + off.get("error", ""))
    return back("/admin/backups", f"Backup made ({r['bytes'] // 1024} KB).{extra}")


@router.get("/backups/latest")
def backups_latest():
    from app import backup
    p = backup.latest_path()
    if not p:
        raise HTTPException(404, "No backup has been made yet.")
    admin_log("backup", "", "latest backup downloaded")
    return FileResponse(p, media_type="application/gzip", filename=os.path.basename(p))


@router.post("/backups/offsite")
def backups_offsite(endpoint: str = Form(""), bucket: str = Form(""), region: str = Form(""),
                    key_id: str = Form(""), secret: str = Form(""), remove: str = Form("")):
    from app import backup
    if remove:
        settings.set("backup_s3", {})
        admin_log("backup", "", "off-site storage removed")
        return back("/admin/backups", "Off-site storage removed. Backups stay on the server only.")
    old = settings.get("backup_s3") or {}
    new = {"endpoint": endpoint.strip() or old.get("endpoint", ""), "bucket": bucket.strip() or old.get("bucket", ""),
           "region": region.strip(), "key_id": key_id.strip() or old.get("key_id", ""),
           "secret": secret.strip() or old.get("secret", "")}
    if not all(new[k] for k in ("endpoint", "bucket", "key_id", "secret")):
        return back("/admin/backups", err="Fill in the storage address, bucket name, access key and secret key.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", new["bucket"]):
        return back("/admin/backups", err="That bucket name doesn't look right (lowercase letters, numbers, dashes).")
    settings.set("backup_s3", new)
    backup.encryption_key()
    r = backup.run("off-site test")
    off = (r or {}).get("offsite") or {}
    admin_log("backup", "", "off-site storage saved, test " + ("worked" if off.get("ok") else "failed"))
    if not off.get("ok"):
        return back("/admin/backups", err="Saved, but the test upload failed: " + off.get("error", r.get("error", "")))
    return back("/admin/backups", "Saved. A test backup was copied off the server. Now save the encryption key "
                                  "below in your password manager.")


@router.post("/settings/prompt-cache")
def toggle_prompt_cache(on: str = Form("")):
    settings.set("prompt_cache", on == "1")
    admin_log("settings", "", "prompt caching turned " + ("on" if on == "1" else "off"))
    return back("/admin#caching", "Prompt caching is now " + ("on." if on == "1" else "off."))


def paid_total(o) -> int:
    """What the customer actually paid in money for this order."""
    p = db.one("SELECT COALESCE(SUM(amount_cents),0) AS c FROM payments WHERE kind='order' AND ref=? "
               "AND status='captured'", o["id"])
    return p["c"]


def refund_paypal(pay, amount: int | None, note: str) -> tuple[str, int]:
    """Refund part or all of a captured PayPal payment. Returns (error or '', cents refunded)."""
    remaining = (pay["amount_cents"] or 0) - (pay.get("refunded_cents") or 0)
    if remaining <= 0:
        return "That payment has already been refunded in full.", 0
    amt = remaining if amount is None else amount
    if amt <= 0 or amt > remaining:
        return f"Enter an amount between $0.01 and {dollars(remaining)}.", 0
    cap = pay.get("capture_id") or ""
    if not cap:
        try:
            cap = paypal.capture_id_for(pay["paypal_order_id"])
        except Exception as e:
            return f"Couldn't reach PayPal to find the payment ({type(e).__name__}). Try again in a minute.", 0
        db.run("UPDATE payments SET capture_id=? WHERE paypal_order_id=?", cap, pay["paypal_order_id"])
    if not cap:
        return "PayPal doesn't show a completed payment to refund.", 0
    whole = amt == remaining and not pay.get("refunded_cents")
    try:
        ok, rid, status, detail = paypal.refund(cap, None if whole else amt, note,
                                                request_id=f"{pay['paypal_order_id']}-{pay.get('refunded_cents') or 0}-{amt}")
    except Exception as e:
        return f"Couldn't reach PayPal ({type(e).__name__}). Nothing was refunded; try again in a minute.", 0
    if ok:      # counted once: a second click sends the same PayPal request id and must not be added again
        cur = db.run("UPDATE payments SET refunded_cents = COALESCE(refunded_cents,0) + ? "
                     "WHERE paypal_order_id=? AND COALESCE(refunded_cents,0)=?",
                     amt, pay["paypal_order_id"], pay.get("refunded_cents") or 0)
        if cur.rowcount != 1:
            return "That refund has already been made and recorded.", 0
    db.run("INSERT INTO refunds(created, kind, ref, method, amount_cents, pages, paypal_refund_id, status, note) "
           "VALUES(?,?,?,?,?,?,?,?,?)", time.time(), pay["kind"], pay["ref"], "paypal", amt if ok else 0, None, rid,
           status, (note or detail or "")[:500])
    if not ok:
        return f"PayPal refused the refund: {status}. {detail}".strip(), 0
    return "", amt


# ------------------------------------------------------------------ overview
@router.get("", response_class=HTMLResponse)
def overview(request: Request, msg: str = "", err: str = ""):
    since = time.time() - 30 * 86400
    counts = {r["status"]: r["n"] for r in db.all_("SELECT status, COUNT(*) AS n FROM orders GROUP BY status")}
    money = db.one("SELECT COALESCE(SUM(amount_cents),0) AS paid, COALESCE(SUM(refunded_cents),0) AS refunded "
                   "FROM payments WHERE status='captured'")
    money30 = db.one("SELECT COALESCE(SUM(amount_cents),0) AS paid, COALESCE(SUM(refunded_cents),0) AS refunded "
                     "FROM payments WHERE status='captured' AND captured > ?", since)
    t = db.one("SELECT COALESCE(SUM(ai_in),0) AS i, COALESCE(SUM(ai_out),0) AS o, COALESCE(SUM(ai_cw),0) AS cw, "
               "COALESCE(SUM(ai_cr),0) AS cr, COALESCE(SUM(CASE WHEN ai_in>0 THEN source_pages END),0) AS p, "
               "COALESCE(SUM(CASE WHEN created > ? THEN ai_in END),0) AS i30, "
               "COALESCE(SUM(CASE WHEN created > ? THEN ai_out END),0) AS o30, "
               "COALESCE(SUM(CASE WHEN created > ? THEN ai_cw END),0) AS cw30, "
               "COALESCE(SUM(CASE WHEN created > ? THEN ai_cr END),0) AS cr30 FROM orders", since, since, since, since)
    rows = db.all_("SELECT created, ai_in, ai_out, ai_cw, ai_cr, ai_usd FROM orders WHERE COALESCE(ai_in,0) > 0")
    total = sum(ai_cost(dict(r)) for r in rows)
    ai = {"total": total, "last30": sum(ai_cost(dict(r)) for r in rows if r["created"] > since),
          "per_page": total / t["p"] if t["p"] else 0, "cache": cache_report(since)}
    from app import ai as _ai
    ai["model"], ai["models"] = _ai.current_model(), _ai.MODELS
    mail = {"chosen": db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_selected'")["n"],
            "chosen30": db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_selected' AND created>?", since)["n"],
            "people": db.one("SELECT COUNT(DISTINCT visitor) AS n FROM interest WHERE kind='mail_selected' "
                             "AND visitor IS NOT NULL")["n"],
            "messages": db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_feedback'")["n"],
            "unread": db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_feedback' AND COALESCE(read,0)=0")["n"]}
    return page(request, "admin.html", msg=msg, err=err, counts=counts, money=money, launch=launch_state(),
                money30=money30, ai=ai, mail=mail, relay=mailer.relay_status(), cost_url=COST_URL, usage_url=USAGE_URL,
                recent=db.all_("SELECT * FROM orders ORDER BY created DESC LIMIT 10"),
                log=db.all_("SELECT * FROM admin_log ORDER BY created DESC LIMIT 15"),
                packs_active=db.one("SELECT COUNT(*) AS n FROM packs WHERE status='active'")["n"],
                codes_active=db.one("SELECT COUNT(*) AS n FROM discounts WHERE active=1")["n"])


# ------------------------------------------------------------------ orders
PAID_VIA = ("paypal", "pack", "admin", "discount")
ORDER_FILTERS = ("oid", "customer", "status", "paid_via", "code", "date_from", "date_to", "sort")


def _day(text: str, end: bool = False):
    """'2026-12-04' -> timestamp at the start (or end) of that day in Eastern time; None if blank or invalid."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        d = datetime.strptime((text or "").strip(), "%Y-%m-%d").replace(tzinfo=ZoneInfo("America/New_York"))
    except ValueError:
        return None
    return d.timestamp() + (86399 if end else 0)


def order_query(f: dict) -> tuple[str, list]:
    sql, args = "SELECT * FROM orders WHERE 1=1", []
    if f.get("oid", "").strip():
        sql += " AND id LIKE ?"; args.append(f"%{f['oid'].strip().lower()}%")
    if f.get("customer", "").strip():
        sql += " AND (email LIKE ? OR name LIKE ?)"; args += [f"%{f['customer'].strip()}%"] * 2
    if f.get("status"):
        sql += " AND status=?"; args.append(f["status"])
    if f.get("paid_via") == "none":
        sql += " AND (paid_via IS NULL OR paid_via='')"
    elif f.get("paid_via") in PAID_VIA:
        sql += " AND paid_via=?"; args.append(f["paid_via"])
    if f.get("code", "").strip():
        sql += " AND (pack_code LIKE ? OR discount_code LIKE ?)"; args += [f"%{f['code'].strip().upper()}%"] * 2
    if _day(f.get("date_from", "")):
        sql += " AND created >= ?"; args.append(_day(f["date_from"]))
    if _day(f.get("date_to", ""), end=True):
        sql += " AND created <= ?"; args.append(_day(f["date_to"], end=True))
    sql += " ORDER BY created " + ("ASC" if f.get("sort") == "oldest" else "DESC")
    return sql, args


def _filters(request: Request, keys) -> dict:
    return {k: request.query_params.get(k, "") for k in keys}


def _qs(f: dict) -> str:
    from urllib.parse import urlencode
    return urlencode({k: v for k, v in f.items() if v})


@router.get("/orders", response_class=HTMLResponse)
def orders_page(request: Request, msg: str = "", err: str = ""):
    f = _filters(request, ORDER_FILTERS)
    if request.query_params.get("q") and not f["customer"]:           # older links
        f["customer"] = request.query_params["q"]
    sql, args = order_query(f)
    orders = db.all_(sql + " LIMIT 500", *args)
    return page(request, "admin_orders.html", orders=orders, f=f, qs=_qs(f), msg=msg, err=err,
                statuses=sorted(STATUS_TEXT), paid_vias=PAID_VIA, settable=SETTABLE, final=discounts.final_cents)


@router.get("/orders.csv")
def orders_csv(request: Request):
    import csv, io
    from fastapi.responses import Response
    sql, args = order_query(_filters(request, ORDER_FILTERS))
    out = io.StringIO()
    w = SafeCSV(out)
    w.writerow(["order", "placed", "status", "email", "name", "pages_uploaded", "pages_converted", "price",
                "discount_code", "discount", "total", "paid_by", "pack_code", "paid_at", "refunded"])
    for o in db.all_(sql, *args):
        when = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else ""
        w.writerow([o["id"], when(o["created"]), o["status"], o["email"], o["name"] or "", o["source_pages"],
                    o["workable_pages"], f"{(o['price_cents'] or 0)/100:.2f}", o.get("discount_code") or "",
                    f"{discounts.order_discount(o)/100:.2f}", f"{discounts.final_cents(o)/100:.2f}", o["paid_via"] or "",
                    o["pack_code"] or "", when(o["paid_at"]), f"{(o.get('refunded_cents') or 0)/100:.2f}"])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="orders.csv"'})


BULK_ORDER = {"set_status": "change status", "mark_paid": "mark paid", "cancel": "cancel", "resend": "send link",
              "retry": "start over (Claude converts again)", "delete_files": "delete files and details"}


@router.post("/orders/bulk")
async def orders_bulk(request: Request):
    form = await request.form()
    action, f = form.get("bulk_action", ""), {k: form.get(k, "") for k in ORDER_FILTERS}
    url = "/admin/orders" + (f"?{_qs(f)}" if _qs(f) else "")
    if action not in BULK_ORDER:
        return back(url, err="Choose what to do with the selected orders.")
    if form.get("all_listed"):
        sql, args = order_query(f)
        ids = [o["id"] for o in db.all_(sql + " LIMIT 500", *args)]
    else:
        ids = [i for i in form.getlist("ids") if re.fullmatch(r"[0-9a-f]{4,16}", i)]
    if not ids:
        return back(url, err="Select at least one order, or tick \"every order listed\".")
    if action in ("mark_paid", "cancel", "delete_files") and not form.get("confirm"):
        return back(url, err=f"Tick the box to confirm: {BULK_ORDER[action]} for {len(ids)} order(s).")
    done, skipped = 0, []
    for oid in ids:
        # bulk cancel never cancels a paid order (refund those one by one); bulk delete needs the tick passed on
        r = order_action(oid, action=action, confirm=form.get("confirm", "") if action == "delete_files" else "",
                         amount="", note=form.get("note", ""),
                         status=form.get("new_status", ""), notify=form.get("notify", ""), pages="",
                         instruction="", mode="fresh", return_to="")
        problem = _err_of(r)
        if problem:
            skipped.append(f"{oid} ({problem})")
        else:
            done += 1
    msg = f"{BULK_ORDER[action].capitalize()}: done for {done} order(s)."
    return back(url, msg, ("Skipped " + "; ".join(skipped[:10]) + (" and more" if len(skipped) > 10 else "")) if skipped else "")


def _err_of(resp) -> str:
    """The error message a single action redirected with ('' if it worked)."""
    from urllib.parse import parse_qs, urlsplit
    return (parse_qs(urlsplit(resp.headers.get("location", "")).query).get("err") or [""])[0]


@router.get("/order/{oid}", response_class=HTMLResponse)
def order_detail(request: Request, oid: str, msg: str = "", err: str = ""):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o:
        raise HTTPException(404)
    d = jobs.order_dir(oid)
    files = sorted(f for f in os.listdir(d) if ADMIN_FILE.match(f)) if os.path.isdir(d) else []
    return page(request, "admin_order.html", o=o, files=files, msg=msg, err=err, cost=ai_cost(o),
                pays=db.all_("SELECT * FROM payments WHERE kind='order' AND ref=? ORDER BY created", oid),
                refunds=db.all_("SELECT * FROM refunds WHERE kind='order' AND ref=? ORDER BY created", oid),
                log=db.all_("SELECT * FROM admin_log WHERE kind='order' AND ref=? ORDER BY created DESC", oid),
                notes=json.loads(o["notes"] or "[]"), skipped=json.loads(o.get("skipped") or "[]"),
                status_text=STATUS_TEXT.get(o["status"], o["status"]), link=order_link(o), email_link=order_mailto(o), name_shown=customer_name(o["email"], o.get("name")),
                final=discounts.final_cents(o), off=discounts.order_discount(o), paid_money=paid_total(o),
                statuses=SETTABLE, has_files="tactile.pdf" in files,
                chat=db.messages(oid, limit=6), chat_total=len(db.messages(oid)), can_instruct=can_instruct(o))


def can_instruct(o) -> bool:
    return o["status"] in INSTRUCTABLE and not o.get("files_deleted") and os.path.isdir(jobs.order_dir(o["id"]))


@router.get("/order/{oid}/state")
def order_state(oid: str):
    o = db.one("SELECT status FROM orders WHERE id=?", oid)
    if not o:
        raise HTTPException(404)
    return {"status": o["status"], "working": o["status"] in ("queued", "processing", "revising"),
            "messages": db.one("SELECT COUNT(*) n FROM order_messages WHERE oid=?", oid)["n"]}


@router.get("/order/{oid}/conversation", response_class=HTMLResponse)
def order_conversation(request: Request, oid: str, msg: str = "", err: str = ""):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o:
        raise HTTPException(404)
    return page(request, "admin_conversation.html", o=o, chat=db.messages(oid), msg=msg, err=err,
                can_instruct=can_instruct(o), status_text=STATUS_TEXT.get(o["status"], o["status"]))


@router.post("/order/{oid}/action")
def order_action(oid: str, action: str = Form(""), confirm: str = Form(""), amount: str = Form(""),
                 note: str = Form(""), status: str = Form(""), notify: str = Form(""), pages: str = Form(""),
                 instruction: str = Form(""), mode: str = Form("revise"), return_to: str = Form("")):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o:
        raise HTTPException(404)
    url = f"/admin/order/{oid}/conversation" if return_to == "conversation" else f"/admin/order/{oid}"
    note = note.strip()[:500]
    now = time.time()

    if o["status"] in ("deleted", "expired") and action not in ("note",):
        return back(url, err=f"This order is {o['status']}: its files and details are gone, so only a private note "
                             "can be added.")

    if action == "note":
        db.update_order(oid, admin_note=note)
        admin_log("order", oid, "note saved")
        return back(url, "Note saved.")

    if action in ("retry", "instruct"):
        text = instruction.strip()[:4000]
        if action == "retry":                # bulk "start over": never re-runs paid orders; customer gets the result
            text, mode, notify = "", "fresh", "1"
            if o["status"] == "paid":
                return back(url, err="Paid orders are only re-run one at a time, from the order page.")
        if o.get("files_deleted") or not os.path.isdir(jobs.order_dir(oid)):
            return back(url, err="This order's pictures have been deleted, so Claude can't work on it again.")
        if o["status"] in ("queued", "processing", "revising"):
            return back(url, err="Claude is already working on this order. Wait for this version, then reply.")
        if o["status"] not in INSTRUCTABLE:
            return back(url, err=f"Claude can't work on a {o['status']} order. Change its status first if you "
                                 "need to.")
        if mode not in ("revise", "fresh"):
            mode = "revise"
        if mode == "revise" and not text:
            return back(url, err="Type your instructions for Claude first, or choose to start over from the "
                                 "original picture.")
        if mode == "revise" and not any(f.startswith("scene-") for f in os.listdir(jobs.order_dir(oid))):
            mode = "fresh"                       # nothing to build on yet
        paid = o["status"] == "paid"
        db.add_message(oid, "admin", (text or "Start over from the original picture, no extra instructions.")
                       + (" [starting over from the original picture]" if text and mode == "fresh" else ""))
        db.update_order(oid, status="revising" if mode == "revise" else "queued", error=None,
                        admin_instruction=text or None, admin_mode=mode, admin_notify=1 if notify else 0,
                        status_before="paid" if paid else None)
        jobs.enqueue(oid)
        admin_log("order", oid, f"sent to Claude ({'builds on the last version' if mode == 'revise' else 'starts over'}"
                                f"{', customer will be emailed' if notify else ', customer not told'})")
        return back(url + ("" if return_to == "conversation" else "#claude"), "Sent to Claude. The new version is usually ready in one to three minutes; "
                                     "refresh this page to see Claude's reply.")

    if action == "resend":
        if not o["email"]:
            return back(url, err="This order has no email address any more (its details were deleted).")
        if o["status"] in ("paid",):
            mailer.send(o["email"], "Your tactile graphics are ready to download", emails.paid(order_link(o), o))
        else:
            mailer.send(o["email"], f"Your tactile graphics order {oid}",
                        f"Here's the link to your tactile graphics order:\n{order_link(o)}{emails.SIGN}")
        admin_log("order", oid, "order link emailed to customer")
        return back(url, "Order link emailed to the customer.")

    if action == "mark_paid":
        if o["status"] == "paid":
            return back(url, err="This order is already paid.")
        if not os.path.exists(os.path.join(jobs.order_dir(oid), "tactile.pdf")):
            return back(url, err="There are no finished files to deliver yet. Convert it first.")
        db.update_order(oid, status="paid", paid_via="admin", paid_at=now)
        admin_log("order", oid, "marked paid", note)
        if notify:
            mailer.send(o["email"], "Your tactile graphics are ready to download", emails.paid(order_link(o), o))
        return back(url, "Marked paid." + (" The customer was emailed their download link." if notify else ""))

    if action == "cancel":
        if o["status"] == "cancelled":
            return back(url, err="This order is already cancelled.")
        if o["status"] == "paid" and not confirm:
            return back(url, err="This order is paid. Refund it first, or tick the box to cancel it anyway.")
        db.update_order(oid, status="cancelled")
        admin_log("order", oid, "cancelled", note)
        if notify:
            mailer.send(o["email"], f"Your tactile graphics order {oid} was cancelled",
                        f"Your order {oid} has been cancelled." + (f"\n\n{note}" if note else "") + emails.SIGN)
        return back(url, "Order cancelled.")

    if action == "set_status":
        if status not in SETTABLE:
            return back(url, err="Choose a status.")
        db.update_order(oid, status=status, **({"error": None} if status == "queued" else {}))
        if status == "queued":
            jobs.enqueue(oid)
        admin_log("order", oid, f"status changed from {o['status']} to {status}", note)
        return back(url, f"Status changed to {status}.")

    if action == "refund":
        if not confirm:
            return back(url, err="Tick the box to confirm the refund.")
        if o["status"] not in ("paid", "refunded"):
            return back(url, err="Only paid orders can be refunded.")
        if o["paid_via"] == "paypal":
            pay = db.one("SELECT * FROM payments WHERE kind='order' AND ref=? AND status='captured' "
                         "ORDER BY captured DESC LIMIT 1", oid)
            if not pay:
                return back(url, err="No completed PayPal payment was found for this order.")
            amt = cents(amount)
            if amt == -1:
                return back(url, err="Enter the amount in dollars, like 4.00, or leave it blank for a full refund.")
            problem, done = refund_paypal(pay, amt, note)
            if problem:
                return back(url, err=problem)
            total_ref = (o.get("refunded_cents") or 0) + done
            full = total_ref >= paid_total(o)
            db.update_order(oid, refunded_cents=total_ref, **({"status": "refunded"} if full else {}))
            admin_log("order", oid, f"{'full' if full else 'partial'} PayPal refund {dollars(done)}", note)
            msg = f"Refunded {dollars(done)} through PayPal."
        elif o["paid_via"] == "pack":
            given = db.one("SELECT COALESCE(SUM(pages),0) n FROM refunds WHERE kind='order' AND ref=? "
                           "AND method='pack pages'", oid)["n"]
            left = (o["workable_pages"] or 0) - given
            if left <= 0:
                return back(url, err="Every page of this order has already gone back to the pack.")
            n = left if not pages.strip() else (int(pages) if pages.strip().isdigit() else -1)
            if n <= 0 or n > left:
                return back(url, err=f"Enter how many pages to give back, from 1 to {left}"
                                     + (f" ({given} already returned)." if given else "."))
            db.run("UPDATE packs SET pages_left = pages_left + ?, pages_total = MAX(pages_total, pages_left + ?) "
                   "WHERE code=?", n, n, o["pack_code"])
            db.run("INSERT INTO refunds(created, kind, ref, method, amount_cents, pages, status, note) "
                   "VALUES(?,?,?,?,?,?,?,?)", now, "order", oid, "pack pages", 0, n, "COMPLETED", note)
            full = given + n >= o["workable_pages"]
            if full:
                db.update_order(oid, status="refunded")
            admin_log("order", oid, f"{n} page(s) returned to pack {o['pack_code']}", note)
            msg = f"{n} page(s) returned to pack {o['pack_code']}."
        else:
            return back(url, err="No money was taken for this order (it was free or marked paid by you), so there's "
                                 "nothing to refund. Use Cancel or Change status instead.")
        if notify:
            mailer.send(o["email"], f"Refund for your tactile graphics order {oid}",
                        msg.replace("Refunded", "We've refunded").replace("through PayPal", "to your PayPal account")
                        + (f"\n\n{note}" if note else "") + emails.SIGN)
        return back(url, msg + (" The customer was emailed." if notify else ""))

    if action == "delete_files":
        if not confirm:
            return back(url, err="Tick the box to confirm deleting the files and customer details.")
        retention.forget_order(oid, status="deleted")
        admin_log("order", oid, "files and customer details deleted", note)
        return back(url, "Files and customer details deleted.")

    return back(url, err="Unknown action.")


@router.get("/order/{oid}/file/{name}")
def order_file(oid: str, name: str):
    if not ADMIN_FILE.match(name):
        raise HTTPException(404)
    path = os.path.join(jobs.order_dir(oid), name)
    if not os.path.exists(path):
        raise HTTPException(404)
    media = {"json": "application/json", "pdf": "application/pdf", "zip": "application/zip",
             "brf": "text/plain", "png": "image/png"}[name.rsplit(".", 1)[1]]
    return FileResponse(path, media_type=media, filename=name if media != "application/json" else None)


# kept for old links and scripts
@router.post("/order/{oid}/retry")
def order_retry(oid: str):
    return order_action(oid, action="retry", confirm="", amount="", note="", status="", notify="", pages="",
                        instruction="", mode="fresh", return_to="")


# ------------------------------------------------------------------ packs
PACK_FILTERS = ("code", "customer", "state", "source", "note")


def pack_query(f: dict) -> tuple[str, list]:
    sql, args = "SELECT * FROM packs WHERE 1=1", []
    st = f.get("state") or "active"
    if st == "used_up":
        sql += " AND status='active' AND pages_left <= 0"
    elif st != "all":
        sql += " AND status=?"; args.append(st)
    for key, col in (("code", "code"), ("note", "note")):
        if f.get(key, "").strip():
            sql += f" AND {col} LIKE ?"; args.append(f"%{f[key].strip()}%")
    if f.get("customer", "").strip():
        sql += " AND email LIKE ?"; args.append(f"%{f['customer'].strip()}%")
    if f.get("source") in ("admin", "paypal"):
        sql += " AND source=?"; args.append(f["source"])
    return sql + " ORDER BY created DESC", args


def pack_mailto(p) -> str:
    subject, body = pack_draft(p)
    return mailto(p["email"], subject, body + "\nNova's Training")


# ------------------------------------------------------------------ branded email to a customer
def _email_target(order: str, pack: str):
    if order:
        o = db.one("SELECT * FROM orders WHERE id=?", order)
        if o and o["email"]:
            return o["email"], *order_draft(o), f"/admin/order/{o['id']}", ("order", o["id"])
    if pack:
        p = db.one("SELECT * FROM packs WHERE code=?", pack.upper())
        if p and p["email"]:
            return p["email"], *pack_draft(p), f"/admin/pack/{p['code']}", ("pack", p["code"])
    raise HTTPException(404)


@router.get("/email", response_class=HTMLResponse)
def email_compose(request: Request, order: str = "", pack: str = "", msg: str = "", err: str = ""):
    to, subject, body, back_url, (kind, ref) = _email_target(order, pack)
    return page(request, "admin_email.html", to=to, subject=subject, body=body, back_url=back_url,
                kind=kind, ref=ref, order=order, pack=pack, msg=msg, err=err,
                cust=customer_name(to), sign=emails.SIGN.strip())


@router.post("/email")
def email_send(order: str = Form(""), pack: str = Form(""), subject: str = Form(""), body: str = Form(""),
               preview: str = Form("")):
    to, _, _, back_url, (kind, ref) = _email_target(order, pack)
    here = f"/admin/email?{'order=' + order if order else 'pack=' + pack}"
    subject, body = subject.strip()[:200], body.strip()[:7000]
    if not subject or not body:
        return back(here, err="Fill in both the subject and the message.")
    if not mailer.send(to, subject, body + emails.SIGN):
        return back(here, err="That email address can't receive mail from here.")
    admin_log(kind, ref, f"emailed the customer: {subject}")
    return back(back_url, f"Email to {to} queued. It goes out from info@novastraining.com within about 5 "
                          "minutes, with the logo. Replies come to info@novastraining.com.")


@router.get("/email/preview", response_class=HTMLResponse)
def email_preview(subject: str = "", body: str = ""):
    """What the customer will see, for checking before sending."""
    return HTMLResponse(emails.to_html(subject[:200], body[:7000] + emails.SIGN), headers={
        "Content-Security-Policy": "default-src 'none'; img-src https://novastraining.com; style-src 'unsafe-inline'; "
                                   "form-action 'none'; frame-ancestors 'none'"})


@router.get("/packs", response_class=HTMLResponse)
def packs_page(request: Request, msg: str = "", err: str = ""):
    f = _filters(request, PACK_FILTERS)
    if request.query_params.get("q") and not f["customer"]:
        f["customer"] = request.query_params["q"]
    if request.query_params.get("show") == "all" and not f["state"]:
        f["state"] = "all"
    sql, args = pack_query(f)
    return page(request, "admin_packs.html", packs=db.all_(sql + " LIMIT 500", *args), f=f, qs=_qs(f),
                msg=msg, err=err, mailto_for=pack_mailto)


@router.get("/packs.csv")
def packs_csv(request: Request):
    import csv, io
    from fastapi.responses import Response
    sql, args = pack_query(_filters(request, PACK_FILTERS))
    out = io.StringIO()
    w = SafeCSV(out)
    w.writerow(["code", "email", "pages_left", "pages_total", "status", "source", "created", "note"])
    for p in db.all_(sql, *args):
        w.writerow([p["code"], p["email"], p["pages_left"], p["pages_total"], p["status"], p["source"],
                    time.strftime("%Y-%m-%d", time.localtime(p["created"] or 0)), p["note"] or ""])
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="packs.csv"'})


@router.post("/packs/bulk")
async def packs_bulk(request: Request):
    form = await request.form()
    action, f = form.get("bulk_action", ""), {k: form.get(k, "") for k in PACK_FILTERS}
    url = "/admin/packs" + (f"?{_qs(f)}" if _qs(f) else "")
    names = {"deactivate": "deactivate", "reactivate": "reactivate", "delete": "delete", "resend": "send code",
             "add_pages": "add pages", "set_pages": "set pages left"}
    if action not in names:
        return back(url, err="Choose what to do with the selected packs.")
    if form.get("all_listed"):
        sql, args = pack_query(f)
        codes = [p["code"] for p in db.all_(sql + " LIMIT 500", *args)]
    else:
        codes = [c for c in form.getlist("codes") if re.fullmatch(r"[A-Z0-9-]{4,30}", c)]
    if not codes:
        return back(url, err="Select at least one pack, or tick \"every pack listed\".")
    n = form.get("pages", "").strip()
    if action in ("add_pages", "set_pages") and (not n.isdigit() or int(n) > 10000):
        return back(url, err="Enter a number of pages from 0 to 10000.")
    if action == "delete" and not form.get("confirm"):
        return back(url, err=f"Tick the box to confirm deleting {len(codes)} pack(s).")
    done, skipped = 0, []
    for code in codes:
        p = db.one("SELECT * FROM packs WHERE code=?", code)
        if not p:
            continue
        if action == "add_pages":
            pages = str(p["pages_left"] + int(n)); act = "set_pages"
        else:
            pages, act = n, action
        r = pack_action(code, action=act, confirm=form.get("confirm", ""), amount="", pages=pages,
                        note=form.get("bulk_note", "") or (f"bulk: {names[action]}"), notify="")
        problem = _err_of(r)
        (skipped.append(f"{code} ({problem})") if problem else None)
        done += 0 if problem else 1
    return back(url, f"{names[action].capitalize()}: done for {done} pack(s).",
                ("Skipped " + "; ".join(skipped[:10])) if skipped else "")


def _create_pack(email: str, pages: int, note: str):
    if pages <= 0 or pages > 1000 or not EMAIL_RE.match(email.strip()):
        return back("/admin/packs", err="Enter a valid email and between 1 and 1000 pages.")
    code = new_pack_code()
    db.run("INSERT INTO packs(code, email, pages_total, pages_left, created, source, status, note) "
           "VALUES(?,?,?,?,?,?,?,?)", code, email.strip(), pages, pages, time.time(), "admin", "active", note.strip()[:300])
    mailer.send(email.strip(), "Your Nova's Training page pack code", emails.pack(code, pages))
    admin_log("pack", code, f"created with {pages} pages", note)
    return back("/admin/packs", f"Pack {code} created and emailed to {email.strip()}.")


@router.post("/packs/create")
def pack_create(email: str = Form(""), pages: int = Form(0), note: str = Form("")):
    return _create_pack(email, pages, note)


@router.post("/pack")              # older form address
def pack_create_old(email: str = Form(""), pages: int = Form(0), note: str = Form("")):
    r = _create_pack(email, pages, note)
    loc = r.headers["location"]
    m = re.search(r"Pack%20(NOVA-[A-Z0-9-]+)", loc)
    return RedirectResponse(f"/admin?msg=pack_created:{m.group(1)}" if m else "/admin?msg=pack_invalid", status_code=303)


@router.get("/pack/{code}", response_class=HTMLResponse)
def pack_detail(request: Request, code: str, msg: str = "", err: str = ""):
    p = db.one("SELECT * FROM packs WHERE code=?", code)
    if not p:
        raise HTTPException(404)
    pay = db.one("SELECT * FROM payments WHERE kind='pack' AND ref=? AND status='captured'", code)
    return page(request, "admin_pack.html", p=p, pay=pay, msg=msg, err=err,
                uses=db.all_("SELECT * FROM pack_uses WHERE code=? ORDER BY created DESC", code),
                refunds=db.all_("SELECT * FROM refunds WHERE kind='pack' AND ref=? ORDER BY created", code),
                log=db.all_("SELECT * FROM admin_log WHERE kind='pack' AND ref=? ORDER BY created DESC", code),
                email_link=pack_mailto(p), name_shown=customer_name(p["email"]))


@router.post("/pack/{code}/action")
def pack_action(code: str, action: str = Form(""), confirm: str = Form(""), amount: str = Form(""),
                pages: str = Form(""), note: str = Form(""), notify: str = Form("")):
    p = db.one("SELECT * FROM packs WHERE code=?", code)
    if not p:
        raise HTTPException(404)
    url = f"/admin/pack/{code}"
    note = note.strip()[:300]

    if action == "set_pages":
        if not pages.strip().isdigit() or int(pages) > 10000:
            return back(url, err="Enter the number of pages left, from 0 to 10000.")
        n = int(pages)
        db.run("UPDATE packs SET pages_left=?, pages_total=MAX(pages_total, ?) WHERE code=?", n, n, code)
        admin_log("pack", code, f"pages left changed from {p['pages_left']} to {n}", note)
        return back(url, f"Pages left set to {n}.")
    if action in ("deactivate", "reactivate"):
        new = "inactive" if action == "deactivate" else "active"
        db.run("UPDATE packs SET status=? WHERE code=?", new, code)
        admin_log("pack", code, f"{action}d", note)
        return back(url, f"Pack {new}.")
    if action == "delete":
        if not confirm:
            return back(url, err="Tick the box to confirm deleting the pack.")
        db.run("UPDATE packs SET status='deleted', pages_left=0 WHERE code=?", code)
        admin_log("pack", code, "deleted", note)
        return back(url, "Pack deleted. It can no longer be used.")
    if action == "note":
        db.run("UPDATE packs SET note=? WHERE code=?", note, code)
        admin_log("pack", code, "note saved")
        return back(url, "Note saved.")
    if action == "resend":
        if not p.get("email"):
            return back(url, err="This pack has no email address any more (its details were deleted).")
        mailer.send(p["email"], "Your Nova's Training page pack code", emails.pack(code, p["pages_left"]))
        admin_log("pack", code, "code emailed to customer")
        return back(url, "Pack code emailed to the customer.")
    if action == "refund":
        if not confirm:
            return back(url, err="Tick the box to confirm the refund.")
        pay = db.one("SELECT * FROM payments WHERE kind='pack' AND ref=? AND status='captured'", code)
        if not pay:
            return back(url, err="This pack wasn't bought through PayPal, so there's no payment to refund. "
                                 "You can change its pages or delete it instead.")
        amt = cents(amount)
        if amt == -1:
            return back(url, err="Enter the amount in dollars, like 20.00, or leave it blank for a full refund.")
        remove = pages.strip()
        if remove and not remove.isdigit():
            return back(url, err="Pages to remove must be a number, or blank.")
        problem, done = refund_paypal(pay, amt, note)
        if problem:
            return back(url, err=problem)
        full = (pay.get("refunded_cents") or 0) + done >= pay["amount_cents"]
        take = p["pages_left"] if full and not remove else min(int(remove or 0), p["pages_left"])
        db.run("UPDATE packs SET pages_left = pages_left - ?, status = ? WHERE code=?",
               take, "refunded" if full else p["status"], code)
        admin_log("pack", code, f"{'full' if full else 'partial'} PayPal refund {dollars(done)}, "
                                f"{take} page(s) removed", note)
        if notify:
            mailer.send(p["email"], "Refund for your Nova's Training page pack",
                        f"We've refunded {dollars(done)} to your PayPal account for pack {code}."
                        + (f"\n\n{note}" if note else "") + emails.SIGN)
        return back(url, f"Refunded {dollars(done)} through PayPal; {take} page(s) removed from the pack.")
    return back(url, err="Unknown action.")


# ------------------------------------------------------------------ discount codes
@router.get("/discounts", response_class=HTMLResponse)
def discounts_page(request: Request, msg: str = "", err: str = ""):
    f = _filters(request, ("state", "search"))
    rows = db.all_("SELECT * FROM discounts ORDER BY active DESC, created DESC")
    st, q = f["state"], f["search"].strip().upper()
    def keep(d):
        if q and q not in d["code"] and q not in (d["note"] or "").upper():
            return False
        why = discounts.problem(d)
        return {"": True, "usable": not why, "inactive": not d["active"],
                "expired": "expired" in why, "used_up": "used up" in why}.get(st, True)
    return page(request, "admin_discounts.html", codes=[d for d in rows if keep(d)], f=f, msg=msg, err=err,
                suggested=discounts.new_code(), describe=discounts.describe, problem=discounts.problem)


@router.post("/discounts/bulk")
async def discounts_bulk(request: Request):
    form = await request.form()
    action, codes = form.get("bulk_action", ""), form.getlist("codes")
    if action not in ("deactivate", "reactivate", "delete") or not codes:
        return back("/admin/discounts", err="Tick at least one code and choose an action.")
    done, skipped = 0, []
    for code in codes:
        if not discounts.get(code):
            continue
        problem = _err_of(discount_action(code, action=action))
        (skipped.append(f"{code} ({problem})") if problem else None)
        done += 0 if problem else 1
    return back("/admin/discounts", f"{action.capitalize()}: done for {done} code(s).",
                ("Skipped " + "; ".join(skipped)) if skipped else "")


@router.post("/discounts/create")
def discount_create(code: str = Form(""), kind: str = Form("percent"), value: str = Form(""),
                    max_uses: str = Form(""), expires: str = Form(""), note: str = Form("")):
    code = discounts.clean(code) or discounts.new_code()
    if not discounts.CODE_RE.match(code):
        return back("/admin/discounts", err="Codes use letters, numbers and dashes, 3 to 30 characters.")
    if discounts.get(code):
        return back("/admin/discounts", err=f"{code} already exists.")
    if kind == "percent":
        if not value.strip().isdigit() or not 1 <= int(value) <= 100:
            return back("/admin/discounts", err="Enter a percent from 1 to 100.")
        val = int(value)
    else:
        val = cents(value)
        if val is None or val <= 0:
            return back("/admin/discounts", err="Enter the dollar amount off, like 5.00.")
        kind = "amount"
    uses = int(max_uses) if max_uses.strip().isdigit() and int(max_uses) > 0 else None
    exp = None
    if expires.strip():
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            exp = datetime.strptime(expires.strip(), "%Y-%m-%d").replace(
                hour=23, minute=59, tzinfo=ZoneInfo("America/New_York")).timestamp()
        except ValueError:
            return back("/admin/discounts", err="Enter the end date as year-month-day, like 2027-01-31.")
        if exp < time.time():
            return back("/admin/discounts", err="That end date has already passed. Pick a later date.")
    db.run("INSERT INTO discounts(code, kind, value, max_uses, uses, expires, active, note, created) "
           "VALUES(?,?,?,?,0,?,1,?,?)", code, kind, val, uses, exp, note.strip()[:300], time.time())
    admin_log("discount", code, "created", discounts.describe(discounts.get(code)))
    return back("/admin/discounts", f"Discount code {code} created.")


@router.post("/discounts/{code}/action")
def discount_action(code: str, action: str = Form("")):
    d = discounts.get(code)
    if not d:
        raise HTTPException(404)
    if action in ("deactivate", "reactivate"):
        db.run("UPDATE discounts SET active=? WHERE code=?", 0 if action == "deactivate" else 1, d["code"])
        admin_log("discount", d["code"], f"{action}d")
        return back("/admin/discounts", f"{d['code']} {action}d.")
    if action == "delete":
        if d["uses"]:
            return back("/admin/discounts", err="This code has been used, so it's kept for your records. "
                                                "Deactivate it instead.")
        db.run("DELETE FROM discounts WHERE code=?", d["code"])
        db.run("UPDATE orders SET discount_code=NULL WHERE discount_code=? AND status != 'paid'", d["code"])
        admin_log("discount", d["code"], "deleted")
        return back("/admin/discounts", f"{d['code']} deleted.")
    return back("/admin/discounts", err="Unknown action.")


# ------------------------------------------------------------------ mailed-copy messages
def feedback_query(f: dict) -> tuple[str, list]:
    sql, args = "SELECT * FROM interest WHERE kind='mail_feedback'", []
    if f.get("show") == "unread":
        sql += " AND COALESCE(read,0)=0"
    elif f.get("show") == "read":
        sql += " AND COALESCE(read,0)=1"
    if f.get("search", "").strip():
        sql += " AND (message LIKE ? OR email LIKE ?)"; args += [f"%{f['search'].strip()}%"] * 2
    if _day(f.get("date_from", "")):
        sql += " AND created >= ?"; args.append(_day(f["date_from"]))
    if _day(f.get("date_to", ""), end=True):
        sql += " AND created <= ?"; args.append(_day(f["date_to"], end=True))
    return sql + " ORDER BY created DESC", args


FEEDBACK_FILTERS = ("show", "search", "date_from", "date_to")


@router.get("/feedback", response_class=HTMLResponse)
def feedback_page(request: Request, msg: str = "", err: str = ""):
    f = _filters(request, FEEDBACK_FILTERS)
    sql, args = feedback_query(f)
    return page(request, "admin_feedback.html", rows=db.all_(sql + " LIMIT 500", *args), f=f, qs=_qs(f), msg=msg,
                err=err, reply=lambda x: mailto(x["email"], "Mailed tactile copies from Nova's Training",
                                                f"Hi,\n\nThanks for asking about mailed tactile copies.\n\n\n\nNem\n"
                                                f"Nova's Training\n\n----- You wrote -----\n{x['message'] or ''}"))


@router.get("/feedback.csv")
def feedback_csv(request: Request):
    import csv, io
    from fastapi.responses import Response
    sql, args = feedback_query(_filters(request, FEEDBACK_FILTERS))
    out = io.StringIO()
    w = SafeCSV(out)
    w.writerow(["date", "email", "message", "read"])
    for x in db.all_(sql, *args):
        w.writerow([time.strftime("%Y-%m-%d %H:%M", time.localtime(x["created"])), x["email"] or "", x["message"] or "",
                    "yes" if x.get("read") else "no"])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="mailed-copy-messages.csv"'})


@router.post("/feedback/bulk")
async def feedback_bulk(request: Request):
    form = await request.form()
    action, f = form.get("bulk_action", ""), {k: form.get(k, "") for k in FEEDBACK_FILTERS}
    url = "/admin/feedback" + (f"?{_qs(f)}" if _qs(f) else "")
    if action not in ("read", "unread", "delete"):
        return back(url, err="Choose mark read, mark unread or delete.")
    if action == "delete" and not form.get("confirm"):
        return back(url, err="Tick \"Yes, delete for good\" first, then press Delete selected.")
    if form.get("all_listed"):
        sql, args = feedback_query(f)
        ids = [x["id"] for x in db.all_(sql + " LIMIT 500", *args)]
    else:
        ids = [int(i) for i in form.getlist("ids") if str(i).isdigit()]
    if not ids:
        return back(url, err="Select at least one message, or tick \"every message listed\".")
    if action == "delete":
        db.conn().executemany("DELETE FROM interest WHERE id=? AND kind='mail_feedback'", [(i,) for i in ids])
        admin_log("feedback", "", f"deleted {len(ids)} mailed-copy message(s)")
        return back(url, f"Deleted {len(ids)} message(s).")
    db.conn().executemany("UPDATE interest SET read=? WHERE id=? AND kind='mail_feedback'",
                          [(1 if action == "read" else 0, i) for i in ids])
    return back(url, f"Marked {len(ids)} message(s) {action}.")


@router.post("/feedback/{fid}/delete")
async def feedback_delete(request: Request, fid: int):
    form = await request.form()
    f = {k: form.get(k, "") for k in FEEDBACK_FILTERS}
    url = "/admin/feedback" + (f"?{_qs(f)}" if _qs(f) else "")
    db.run("DELETE FROM interest WHERE id=? AND kind='mail_feedback'", fid)
    admin_log("feedback", str(fid), "deleted a mailed-copy message")
    return back(url, "Message deleted.")


@router.post("/feedback/delete-all")
def feedback_delete_all(confirm: str = Form("")):
    if not confirm:
        return back("/admin/feedback", err="Tick \"Yes, delete every message for good\" first.")
    n = db.one("SELECT COUNT(*) n FROM interest WHERE kind='mail_feedback'")["n"]
    db.run("DELETE FROM interest WHERE kind='mail_feedback'")
    admin_log("feedback", "", f"deleted all {n} mailed-copy message(s)")
    return back("/admin/feedback", f"Deleted all {n} message(s).")


@router.post("/feedback/{fid}/read")
def feedback_read(fid: int, unread: str = Form("")):
    db.run("UPDATE interest SET read=? WHERE id=? AND kind='mail_feedback'", 0 if unread else 1, fid)
    return back("/admin/feedback", "Marked unread." if unread else "Marked read.")


@router.post("/feedback/read-all")
def feedback_read_all():
    db.run("UPDATE interest SET read=1 WHERE kind='mail_feedback'")
    return back("/admin/feedback", "All marked read.")


# ------------------------------------------------------------------ house rules (what Claude learns from orders)
@router.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request, draft: str = "", source: str = "", msg: str = "", err: str = ""):
    return page(request, "admin_rules.html", rules=db.all_("SELECT * FROM house_rules ORDER BY active DESC, id"),
                draft=draft[:db.MAX_RULE_LEN], source=source[:20], msg=msg, err=err,
                max_rules=db.MAX_RULES, max_len=db.MAX_RULE_LEN,
                active=db.one("SELECT COUNT(*) n FROM house_rules WHERE active=1")["n"])


@router.post("/rules")
def rules_action(action: str = Form(""), rid: str = Form(""), text: str = Form(""), source: str = Form(""),
                 confirm: str = Form("")):
    text = " ".join(text.split())[:db.MAX_RULE_LEN]
    url = "/admin/rules"
    if action == "add":
        if len(text) < 8:
            return back(url, err="Write the rule first (a sentence Claude should follow on every page).")
        if db.one("SELECT COUNT(*) n FROM house_rules WHERE active=1")["n"] >= db.MAX_RULES:
            return back(url, err=f"You have {db.MAX_RULES} active rules, the most allowed. Turn one off or combine some first.")
        db.run("INSERT INTO house_rules(created, updated, text, active, source_oid) VALUES(?,?,?,1,?)",
               time.time(), time.time(), text, (source or "")[:20] or None)
        admin_log("rules", "", f"house rule added: {text[:80]}")
        return back(url, "Rule added. Claude follows it from the next page on.")
    r = db.one("SELECT * FROM house_rules WHERE id=?", int(rid) if rid.isdigit() else -1)
    if not r:
        return back(url, err="That rule no longer exists.")
    if action == "save":
        if len(text) < 8:
            return back(url, err="A rule can't be empty. To remove it, use Delete.")
        db.run("UPDATE house_rules SET text=?, updated=? WHERE id=?", text, time.time(), r["id"])
        admin_log("rules", str(r["id"]), f"house rule edited: {text[:80]}")
        return back(url, "Rule saved.")
    if action in ("on", "off"):
        if action == "on" and db.one("SELECT COUNT(*) n FROM house_rules WHERE active=1")["n"] >= db.MAX_RULES:
            return back(url, err=f"You already have {db.MAX_RULES} active rules.")
        db.run("UPDATE house_rules SET active=?, updated=? WHERE id=?", 1 if action == "on" else 0, time.time(), r["id"])
        admin_log("rules", str(r["id"]), f"house rule turned {action}")
        return back(url, "Rule turned " + action + ".")
    if action == "delete":
        if not confirm:
            return back(url, err="Tick the box next to Delete to confirm.")
        db.run("DELETE FROM house_rules WHERE id=?", r["id"])
        admin_log("rules", str(r["id"]), "house rule deleted")
        return back(url, "Rule deleted.")
    return back(url, err="Choose what to do with the rule.")


# ------------------------------------------------------------------ Gemini key
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"


def gemini_check(key: str) -> str:
    """'' if Google accepts the key, else a plain explanation."""
    import httpx
    try:
        r = httpx.get(GEMINI_MODELS_URL, headers={"x-goog-api-key": key}, timeout=20)
    except Exception:
        return "Couldn't reach Google just now. Try again in a minute."
    if r.status_code == 200:
        return ""
    try:
        detail = r.json().get("error", {}).get("message", "")[:200]
    except Exception:
        detail = ""
    if r.status_code in (400, 401, 403):
        return ("Google didn't accept that key" + (f": {detail}" if detail else ".") +
                " Copy it again from the API Keys page in Google AI Studio.")
    return f"Google answered with an error ({r.status_code}). Try again in a minute."


@router.get("/gemini", response_class=HTMLResponse)
def gemini_page(request: Request, msg: str = "", err: str = ""):
    k = settings.get("gemini_key") or ""
    return page(request, "admin_gemini.html", msg=msg, err=err, configured=bool(k), tail=k[-4:])


@router.post("/gemini")
async def gemini_save(request: Request):
    form = await request.form()
    action = form.get("action", "")
    if action == "save":
        key = (form.get("key") or "").strip()
        if not key or len(key) < 20 or any(c.isspace() for c in key):
            return back("/admin/gemini", err="That doesn't look like a whole key. Copy it again from Google AI Studio.")
        problem = gemini_check(key)
        if problem:
            return back("/admin/gemini", err=problem)
        settings.set("gemini_key", key)
        admin_log("settings", "", "Gemini key saved")
        return back("/admin/gemini", "Google accepted the key, and it's saved.")
    if action == "test":
        key = settings.get("gemini_key")
        if not key:
            return back("/admin/gemini", err="No key is saved yet.")
        problem = gemini_check(key)
        return back("/admin/gemini", err=problem) if problem else back("/admin/gemini", "The saved key works.")
    if action == "remove":
        settings.set("gemini_key", None)
        admin_log("settings", "", "Gemini key removed")
        return back("/admin/gemini", "Key removed.")
    return back("/admin/gemini", err="Choose what to do.")


# ------------------------------------------------------------------ PayPal keys
@router.get("/paypal", response_class=HTMLResponse)
def paypal_page(request: Request, msg: str = "", err: str = ""):
    live = settings.get("paypal_live") or {}
    return page(request, "admin_paypal.html", msg=msg, err=err, mode=paypal.mode(),
                live_saved=bool(live.get("client_id")), live_tail=(live.get("client_id") or "")[-4:])


@router.post("/paypal")
async def paypal_save(request: Request):
    form = await request.form()
    action = form.get("action", "")
    if action == "save":
        cid, sec = (form.get("client_id") or "").strip(), (form.get("secret") or "").strip()
        if len(cid) < 20 or len(sec) < 20 or any(c.isspace() for c in cid + sec):
            return back("/admin/paypal", err="Paste both the Client ID and the Secret from your PayPal live app.")
        problem = paypal.check(cid, sec, "live")
        if problem:
            return back("/admin/paypal", err=problem)
        settings.set("paypal_live", {"client_id": cid, "secret": sec})
        admin_log("settings", "", "PayPal live keys saved")
        return back("/admin/paypal", "PayPal accepted the live keys, and they're saved. Payments are still in "
                                     "test mode until you switch to live below.")
    if action == "live":
        if not form.get("confirm"):
            return back("/admin/paypal", err="Tick the box to confirm switching to real payments.")
        live = settings.get("paypal_live") or {}
        if not live.get("client_id"):
            return back("/admin/paypal", err="Save the live keys first.")
        settings.set("paypal_mode", "live")
        paypal.forget_token()
        admin_log("settings", "", "PayPal switched to live")
        return back("/admin/paypal", "PayPal is now live. Customers pay with real money.")
    if action == "sandbox":
        settings.set("paypal_mode", "sandbox")
        paypal.forget_token()
        admin_log("settings", "", "PayPal switched back to sandbox")
        return back("/admin/paypal", "PayPal is back on test payments (sandbox).")
    return back("/admin/paypal", err="Choose what to do.")


@router.post("/settings/test-inbox")
def test_inbox_off(confirm: str = Form("")):
    if not confirm:
        return back("/admin#launch", err="Tick the box to confirm.")
    settings.set("test_inbox_off", True)
    admin_log("settings", "", "test inbox turned off")
    return back("/admin#launch", "Emails to the test address are sent normally now.")


# ------------------------------------------------------------------ phone alerts (Pushover)
@router.get("/alerts", response_class=HTMLResponse)
def alerts_page(request: Request, msg: str = "", err: str = ""):
    from app import notify
    events = [{"key": k, "name": v[0], "sound": notify.sound_for(k), "on": notify.enabled(k)}
              for k, v in notify.EVENTS.items()]
    return page(request, "admin_alerts.html", msg=msg, err=err, events=events, sounds=notify.SOUNDS,
                configured=notify.configured(), test_orders=bool(settings.get("alert_test_orders")))


@router.post("/alerts")
async def alerts_save(request: Request):
    from app import notify
    form = await request.form()
    action = form.get("action", "")
    if action == "keys":
        user, token = (form.get("user") or "").strip(), (form.get("token") or "").strip()
        ok = lambda v: len(v) == 30 and v.isalnum()
        if not (ok(user) and ok(token)):
            return back("/admin/alerts", err="Pushover keys are 30 letters and numbers each. Copy them again from "
                                             "pushover.net (your User Key, and the API Token of the app you made).")
        settings.set("pushover_user", user)
        settings.set("pushover_token", token)
        admin_log("settings", "", "Pushover keys saved")
        return back("/admin/alerts", "Keys saved. Send a test alert below to check your phone.")
    if action == "remove_keys":
        settings.set("pushover_user", None)
        settings.set("pushover_token", None)
        admin_log("settings", "", "Pushover keys removed")
        return back("/admin/alerts", "Keys removed. No more phone alerts will be sent.")
    if action == "settings":
        for k in notify.EVENTS:
            snd = form.get(f"sound_{k}")
            if snd in notify.SOUNDS:
                settings.set(f"alert_sound_{k}", snd)
            settings.set(f"alert_on_{k}", form.get(f"on_{k}") == "1")
        settings.set("alert_test_orders", form.get("test_orders") == "1")
        admin_log("settings", "", "phone alert settings changed")
        return back("/admin/alerts", "Alert settings saved.")
    if action.startswith("test_"):
        ev = action[5:]
        if ev not in notify.EVENTS:
            return back("/admin/alerts", err="Choose which alert to test.")
        if not notify.configured():
            return back("/admin/alerts", err="Save your Pushover keys first.")
        samples = {"new": "Test: new order 1a2b3c: 2 pages.", "paid": "Test: order 1a2b3c paid: $10.00 by PayPal.",
                   "failed": "Test: order 1a2b3c failed to convert."}
        notify.send(ev, samples[ev], title="Test: " + notify.EVENTS[ev][0], force=True)
        return back("/admin/alerts", f"Test alert sent with the {notify.sound_for(ev)} sound. It should reach "
                                     "your phone within a few seconds.")
    return back("/admin/alerts", err="Choose what to do.")
