"""Keep personal data only as long as it is needed, then delete it (runs hourly in the background).

What is kept, and for how long (also stated on the privacy page, /privacy):
  - Uploaded pages, AI readings, proofs and tactile files: 30 days for orders that were never paid (a proof then
    shows as "expired" and can no longer be paid for),
    90 days after payment for paid orders (so customers can download again), then deleted.
  - Customer email, name, notes and change requests on an order: deleted with the files for unpaid orders;
    for paid orders kept 1 year (receipts and questions), then deleted. Order numbers and amounts stay (bookkeeping).
  - Visitor network addresses (used only for the daily free-proof limit): 3 days in the database.
  - Saved AI readings (plan_cache, used so a re-run doesn't pay twice): deleted with the order's files, and never
    kept more than 90 days.
  - Free-text notes in the admin log and refund records: 1 year.
  - Emails waiting to be sent are deleted 30 days after they go out.
  - PayPal's payment details (payer name, address): reduced to the amount and status after 30 days.
  - Mailed-copies requests (email and message): 1 year.
  - Page pack emails: kept while the pack has pages left, deleted 1 year after it is used up.
"""
from __future__ import annotations
import json, logging, os, shutil, threading, time

from app import config, db, jobs

DAY = 86400
UNPAID_FILES_DAYS = 30
PAID_FILES_DAYS = 90
PAID_CONTACT_DAYS = 365
IP_DAYS = 3
OUTBOX_DAYS = 30
PAYMENT_RAW_DAYS = 30
INTEREST_DAYS = 365
PACK_DAYS = 365
UNPAID = ("proof", "not_workable", "failed", "cancelled", "queued", "processing", "revising")
PENDING_PACK_DAYS = 30
UNSENT_EMAIL_DAYS = 90
SCRUB = dict(email="", name="", purpose="", feedback="", ip=None, description=None, status_reason=None,
             notes=None, error=None, report=None, skipped=None, subjects="", admin_note=None,
             admin_instruction=None)
PLAN_CACHE_DAYS = PAID_FILES_DAYS     # saved AI readings never outlive the files they were made from


def _forget_plans(oid: str):
    """Delete the saved AI readings made for this order (they hold text transcribed from the upload)."""
    keys = os.path.join(jobs.order_dir(oid), "plan_keys.txt")
    try:
        names = set(open(keys).read().split())
    except OSError:
        return
    cache = os.path.join(config.DATA_DIR, "plan_cache")
    for k in names:
        if k.replace("-", "").isalnum():
            try:
                os.remove(os.path.join(cache, k + ".json"))
            except OSError:
                pass


def _delete_files(oid: str):
    _forget_plans(oid)
    d = jobs.order_dir(oid)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def forget_order(oid: str, status: str | None = None):
    """Delete an order's files and personal details now (customer request or retention schedule)."""
    _delete_files(oid)
    sets = ", ".join(f"{k}=?" for k in SCRUB) + ", files_deleted=?, updated=?" + (", status=?" if status else "")
    vals = list(SCRUB.values()) + [time.time(), time.time()] + ([status] if status else [])
    db.run(f"UPDATE orders SET {sets} WHERE id=?", *vals, oid)
    for pat in (f"%/o/{oid}?%", f"%/admin/order/{oid}%"):
        db.run("UPDATE outbox SET body='(deleted)', reply_to=NULL, to_addr=NULL WHERE body LIKE ?", pat)
    db.run("DELETE FROM order_messages WHERE oid=?", oid)


def run_once(now: float | None = None) -> dict:
    now = now or time.time()
    done = {"expired": 0, "unpaid": 0, "paid_files": 0, "paid_contact": 0, "stray_folders": 0}
    # unpaid orders (including ones stuck mid-conversion): delete everything; a proof becomes "expired" so its
    # old link can't be paid for
    for o in db.all_(f"SELECT id, status FROM orders WHERE status IN ({','.join('?' * len(UNPAID))}) "
                     "AND COALESCE(files_deleted,0)=0 AND COALESCE(status_before,'') != 'paid' AND created < ?", *UNPAID, now - UNPAID_FILES_DAYS * DAY):
        expire = o["status"] in ("proof", "queued", "processing", "revising")
        forget_order(o["id"], status="expired" if expire else None)
        done["expired" if expire else "unpaid"] += 1
    paid_when = "COALESCE(paid_at, updated, created)"        # orders set to paid by hand may have no payment date
    for o in db.all_(f"SELECT id FROM orders WHERE status IN ('paid','refunded') AND COALESCE(files_deleted,0)=0 "
                     f"AND {paid_when} < ?", now - PAID_FILES_DAYS * DAY):
        _delete_files(o["id"])
        db.run("UPDATE orders SET files_deleted=? WHERE id=?", now, o["id"])
        done["paid_files"] += 1
    for o in db.all_(f"SELECT id FROM orders WHERE status IN ('paid','refunded') AND email != '' AND {paid_when} < ?",
                     now - PAID_CONTACT_DAYS * DAY):
        forget_order(o["id"])
        done["paid_contact"] += 1
    # folders with no order behind them (an upload that failed halfway), left alone for a day
    root = os.path.dirname(jobs.order_dir("x"))
    if os.path.isdir(root):
        known = {r["id"] for r in db.all_("SELECT id FROM orders")}
        for name in os.listdir(root):
            path = os.path.join(root, name)
            if name not in known and os.path.isdir(path) and os.path.getmtime(path) < now - DAY:
                shutil.rmtree(path, ignore_errors=True)
                done["stray_folders"] += 1
    # uploads held for a form that was never finished
    drafts = os.path.join(config.DATA_DIR, "drafts")
    if os.path.isdir(drafts):
        for name in os.listdir(drafts):
            path = os.path.join(drafts, name)
            if os.path.isdir(path) and os.path.getmtime(path) < now - DAY:
                shutil.rmtree(path, ignore_errors=True)
                done["stray_folders"] += 1
    db.run("UPDATE orders SET ip=NULL WHERE ip IS NOT NULL AND created < ?", now - IP_DAYS * DAY)
    db.run("UPDATE interest SET visitor=NULL WHERE visitor IS NOT NULL AND created < ?", now - IP_DAYS * DAY)
    db.run("UPDATE admin_log SET detail='' WHERE detail != '' AND created < ?", now - PAID_CONTACT_DAYS * DAY)
    db.run("UPDATE refunds SET note=NULL WHERE note IS NOT NULL AND created < ?", now - PAID_CONTACT_DAYS * DAY)
    cache = os.path.join(config.DATA_DIR, "plan_cache")
    if os.path.isdir(cache):
        for name in os.listdir(cache):
            path = os.path.join(cache, name)
            try:
                if os.path.getmtime(path) < now - PLAN_CACHE_DAYS * DAY:
                    os.remove(path)
            except OSError:
                pass
    db.run("DELETE FROM outbox WHERE sent IS NOT NULL AND sent < ?", now - OUTBOX_DAYS * DAY)
    db.run("DELETE FROM outbox WHERE sent IS NULL AND created < ?", now - UNSENT_EMAIL_DAYS * DAY)
    db.run("UPDATE payments SET raw=NULL WHERE raw IS NOT NULL AND created < ?", now - PAYMENT_RAW_DAYS * DAY)
    db.run("UPDATE interest SET email=NULL, message=NULL WHERE created < ?", now - INTEREST_DAYS * DAY)
    db.run("UPDATE packs SET email='', note=NULL WHERE email != '' AND (pages_left <= 0 OR status != 'active') "
           "AND created < ?", now - PACK_DAYS * DAY)
    db.run("UPDATE packs SET email='', status='expired' WHERE status='pending' AND created < ?",
           now - PENDING_PACK_DAYS * DAY)
    _write_status(now, done)
    return done


def _write_status(now, done):
    """Remember the last run, so the health check can show the clean-up is running."""
    try:
        prev = json.load(open(os.path.join(config.DATA_DIR, "retention.json")))
    except (OSError, ValueError):
        prev = {}
    totals = {k: prev.get("totals", {}).get(k, 0) + v for k, v in done.items()}
    with open(os.path.join(config.DATA_DIR, "retention.json"), "w") as f:
        json.dump({"last_run": now, "last": done, "totals": totals}, f)


def status() -> dict:
    try:
        return json.load(open(os.path.join(config.DATA_DIR, "retention.json")))
    except (OSError, ValueError):
        return {}


def _loop():
    from app import reminders
    while True:
        try:
            sent = reminders.run_once()             # before the clean-up, so warnings go out first
            if any(sent.values()):
                logging.info("reminders: %s", sent)
        except Exception:
            logging.exception("reminder run failed")
        try:
            from app.main import sweep_paypal
            n = sweep_paypal()
            if n:
                logging.info("captured %s abandoned PayPal payment(s)", n)
        except Exception:
            logging.exception("PayPal sweep failed")
        try:
            r = run_once()
            if any(r.values()):
                logging.info("retention: %s", r)
        except Exception:
            logging.exception("retention run failed")
        time.sleep(3600)


def start():
    threading.Thread(target=_loop, name="retention", daemon=True).start()
