"""Admin dashboard: overview, orders, packs, discount codes and mailed-copy messages.
Every change made here is written to admin_log and shown on the order or pack page."""
from __future__ import annotations
import json, os, re, time
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from app import config, db, discounts, emails, jobs, mailer, paypal, retention
from app.pricing import dollars
from app.main import (EMAIL_RE, STATUS_TEXT, admin, admin_log, new_pack_code, page)

router = APIRouter(prefix="/admin", dependencies=[Depends(admin)])

ADMIN_FILE = re.compile(r"^(scene|raw)-\d+\.json$|^tactile(-viewplus|-lines)?\.pdf$|^tactile-index\.zip$"
                        r"|^tactile\.brf$|^src-\d+\.png$")
SETTABLE = ("queued", "proof", "paid", "cancelled", "refunded", "not_workable", "failed")
COST_URL, USAGE_URL = "https://platform.claude.com/cost", "https://platform.claude.com/usage"


# ------------------------------------------------------------------ helpers
def mailto(email: str, subject: str, body: str = "") -> str:
    return f"mailto:{quote(email or '', safe='@')}?subject={quote(subject)}&body={quote(body)}"


def order_link(o) -> str:
    return f"{config.PUBLIC_URL}/o/{o['id']}?t={o['token']}"


def order_mailto(o) -> str:
    hi = f"Hi {o['name']}," if o.get("name") else "Hi,"
    return mailto(o["email"], f"Your tactile graphics order {o['id']}",
                  f"{hi}\n\n\n\nYour order page: {order_link(o)}\n\nNem\nNova's Training")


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
    sep = "&" if "?" in url else "?"
    q = (f"msg={quote(msg[:300])}" if msg else "") + (f"&err={quote(err[:300])}" if err else "")
    return RedirectResponse(f"{url}{sep}{q.lstrip('&')}" if q else url, status_code=303)


def ai_cost(o) -> float:
    return ((o.get("ai_in") or 0) * config.AI_PRICE_IN + (o.get("ai_out") or 0) * config.AI_PRICE_OUT) / 1e6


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
    db.run("INSERT INTO refunds(created, kind, ref, method, amount_cents, pages, paypal_refund_id, status, note) "
           "VALUES(?,?,?,?,?,?,?,?,?)", time.time(), pay["kind"], pay["ref"], "paypal", amt if ok else 0, None, rid,
           status, (note or detail or "")[:500])
    if not ok:
        return f"PayPal refused the refund: {status}. {detail}".strip(), 0
    db.run("UPDATE payments SET refunded_cents = COALESCE(refunded_cents,0) + ? WHERE paypal_order_id=?",
           amt, pay["paypal_order_id"])
    return "", amt


# ------------------------------------------------------------------ overview
@router.get("", response_class=HTMLResponse)
def overview(request: Request, msg: str = "", err: str = ""):
    since = time.time() - 30 * 86400
    counts = {r["status"]: r["n"] for r in db.all_("SELECT status, COUNT(*) AS n FROM orders GROUP BY status")}
    attention = db.all_("SELECT * FROM orders WHERE status IN ('failed') "
                        "OR (status='proof' AND skipped IS NOT NULL AND skipped NOT IN ('', '[]') AND partial_ok=0) "
                        "OR (status IN ('queued','processing','revising') AND updated < ?) "
                        "ORDER BY created DESC LIMIT 50", time.time() - 20 * 60)
    money = db.one("SELECT COALESCE(SUM(amount_cents),0) AS paid, COALESCE(SUM(refunded_cents),0) AS refunded "
                   "FROM payments WHERE status='captured'")
    money30 = db.one("SELECT COALESCE(SUM(amount_cents),0) AS paid, COALESCE(SUM(refunded_cents),0) AS refunded "
                     "FROM payments WHERE status='captured' AND captured > ?", since)
    t = db.one("SELECT COALESCE(SUM(ai_in),0) AS i, COALESCE(SUM(ai_out),0) AS o, "
               "COALESCE(SUM(CASE WHEN ai_in>0 THEN source_pages END),0) AS p, "
               "COALESCE(SUM(CASE WHEN created > ? THEN ai_in END),0) AS i30, "
               "COALESCE(SUM(CASE WHEN created > ? THEN ai_out END),0) AS o30 FROM orders", since, since)
    est = lambda i, o: (i * config.AI_PRICE_IN + o * config.AI_PRICE_OUT) / 1e6
    ai = {"total": est(t["i"], t["o"]), "last30": est(t["i30"], t["o30"]),
          "per_page": est(t["i"], t["o"]) / t["p"] if t["p"] else 0}
    mail = {"chosen": db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_selected'")["n"],
            "chosen30": db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_selected' AND created>?", since)["n"],
            "people": db.one("SELECT COUNT(DISTINCT visitor) AS n FROM interest WHERE kind='mail_selected' "
                             "AND visitor IS NOT NULL")["n"],
            "messages": db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_feedback'")["n"],
            "unread": db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_feedback' AND COALESCE(read,0)=0")["n"]}
    return page(request, "admin.html", msg=msg, err=err, counts=counts, attention=attention, money=money,
                money30=money30, ai=ai, mail=mail, relay=mailer.relay_status(), cost_url=COST_URL, usage_url=USAGE_URL,
                recent=db.all_("SELECT * FROM orders ORDER BY created DESC LIMIT 10"),
                log=db.all_("SELECT * FROM admin_log ORDER BY created DESC LIMIT 15"),
                packs_active=db.one("SELECT COUNT(*) AS n FROM packs WHERE status='active'")["n"],
                codes_active=db.one("SELECT COUNT(*) AS n FROM discounts WHERE active=1")["n"])


# ------------------------------------------------------------------ orders
@router.get("/orders", response_class=HTMLResponse)
def orders_page(request: Request, status: str = "", q: str = ""):
    sql, args = "SELECT * FROM orders WHERE 1=1", []
    if status:
        sql += " AND status=?"; args.append(status)
    if q.strip():
        like = f"%{q.strip()}%"
        sql += " AND (id LIKE ? OR email LIKE ? OR name LIKE ? OR pack_code LIKE ? OR discount_code LIKE ?)"
        args += [like] * 5
    orders = db.all_(sql + " ORDER BY created DESC LIMIT 500", *args)
    return page(request, "admin_orders.html", orders=orders, sel_status=status, q=q, statuses=sorted(STATUS_TEXT),
                final=discounts.final_cents)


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
                status_text=STATUS_TEXT.get(o["status"], o["status"]), link=order_link(o), email_link=order_mailto(o),
                final=discounts.final_cents(o), off=discounts.order_discount(o), paid_money=paid_total(o),
                statuses=SETTABLE, has_files="tactile.pdf" in files)


@router.post("/order/{oid}/action")
def order_action(oid: str, action: str = Form(""), confirm: str = Form(""), amount: str = Form(""),
                 note: str = Form(""), status: str = Form(""), notify: str = Form(""), pages: str = Form("")):
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o:
        raise HTTPException(404)
    url = f"/admin/order/{oid}"
    note = note.strip()[:500]
    now = time.time()

    if action == "note":
        db.update_order(oid, admin_note=note)
        admin_log("order", oid, "note saved")
        return back(url, "Note saved.")

    if action == "retry":
        if o["status"] not in ("failed", "not_workable", "proof", "cancelled"):
            return back(url, err="Only failed, unconvertible, proof or cancelled orders can be converted again.")
        db.update_order(oid, status="queued", error=None)
        jobs.enqueue(oid)
        admin_log("order", oid, "sent back for conversion")
        return back(url, "Sent back for conversion. Refresh in a minute or two.")

    if action == "resend":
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
            n = o["workable_pages"] if not pages.strip() else (int(pages) if pages.strip().isdigit() else -1)
            if n <= 0 or n > o["workable_pages"]:
                return back(url, err=f"Enter how many pages to give back, from 1 to {o['workable_pages']}.")
            db.run("UPDATE packs SET pages_left = pages_left + ?, pages_total = MAX(pages_total, pages_left + ?) "
                   "WHERE code=?", n, n, o["pack_code"])
            db.run("INSERT INTO refunds(created, kind, ref, method, amount_cents, pages, status, note) "
                   "VALUES(?,?,?,?,?,?,?,?)", now, "order", oid, "pack pages", 0, n, "COMPLETED", note)
            full = n >= o["workable_pages"]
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
    return order_action(oid, action="retry", confirm="", amount="", note="", status="", notify="", pages="")


# ------------------------------------------------------------------ packs
@router.get("/packs", response_class=HTMLResponse)
def packs_page(request: Request, q: str = "", show: str = "active", msg: str = "", err: str = ""):
    sql, args = "SELECT * FROM packs WHERE 1=1", []
    if show != "all":
        sql += " AND status='active'"
    if q.strip():
        sql += " AND (code LIKE ? OR email LIKE ? OR note LIKE ?)"
        args += [f"%{q.strip()}%"] * 3
    packs = db.all_(sql + " ORDER BY created DESC LIMIT 500", *args)
    return page(request, "admin_packs.html", packs=packs, q=q, show=show, msg=msg, err=err,
                mailto_for=lambda p: mailto(p["email"], f"Your Nova's Training page pack {p['code']}",
                                            f"Hi,\n\n\n\nYour pack code: {p['code']}\nBalance: "
                                            f"{config.PUBLIC_URL}/packs/balance\n\nNem\nNova's Training"))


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
                email_link=mailto(p["email"], f"Your Nova's Training page pack {code}",
                                  f"Hi,\n\n\n\nYour pack code: {code}\nBalance: {config.PUBLIC_URL}/packs/balance"
                                  "\n\nNem\nNova's Training"))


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
    rows = db.all_("SELECT * FROM discounts ORDER BY active DESC, created DESC")
    return page(request, "admin_discounts.html", codes=rows, msg=msg, err=err, suggested=discounts.new_code(),
                describe=discounts.describe, problem=discounts.problem)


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
@router.get("/feedback", response_class=HTMLResponse)
def feedback_page(request: Request, msg: str = ""):
    rows = db.all_("SELECT * FROM interest WHERE kind='mail_feedback' ORDER BY created DESC LIMIT 500")
    return page(request, "admin_feedback.html", rows=rows, msg=msg,
                reply=lambda f: mailto(f["email"], "Mailed tactile copies from Nova's Training",
                                       f"Hi,\n\nThanks for asking about mailed tactile copies.\n\n\n\nNem\nNova's Training"
                                       f"\n\n----- You wrote -----\n{f['message'] or ''}"))


@router.post("/feedback/{fid}/read")
def feedback_read(fid: int, unread: str = Form("")):
    db.run("UPDATE interest SET read=? WHERE id=? AND kind='mail_feedback'", 0 if unread else 1, fid)
    return back("/admin/feedback", "Marked unread." if unread else "Marked read.")


@router.post("/feedback/read-all")
def feedback_read_all():
    db.run("UPDATE interest SET read=1 WHERE kind='mail_feedback'")
    return back("/admin/feedback", "All marked read.")
