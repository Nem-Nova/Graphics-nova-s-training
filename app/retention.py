"""Keep personal data only as long as it is needed, then delete it (runs hourly in the background).

What is kept, and for how long (also stated on the privacy page, /privacy):
  - Uploaded pages, AI readings, proofs and tactile files: 30 days for orders that were never paid,
    90 days after payment for paid orders (so customers can download again), then deleted.
  - Customer email, name, notes and change requests on an order: deleted with the files for unpaid orders;
    for paid orders kept 1 year (receipts and questions), then deleted. Order numbers and amounts stay (bookkeeping).
  - Visitor network addresses (used only for the daily free-proof limit): 3 days.
  - Emails waiting to be sent are deleted 30 days after they go out.
  - PayPal's payment details (payer name, address): reduced to the amount and status after 30 days.
  - Mailed-copies requests (email and message): 1 year.
  - Page pack emails: kept while the pack has pages left, deleted 1 year after it is used up.
"""
from __future__ import annotations
import logging, os, shutil, threading, time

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
UNPAID = ("proof", "not_workable", "failed", "cancelled")
SCRUB = dict(email="", name="", purpose="", feedback="", ip=None, description=None, status_reason=None,
             notes=None, error=None, report=None, skipped=None)


def _delete_files(oid: str):
    d = jobs.order_dir(oid)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def forget_order(oid: str, status: str | None = None):
    """Delete an order's files and personal details now (customer request or retention schedule)."""
    _delete_files(oid)
    sets = ", ".join(f"{k}=?" for k in SCRUB) + ", files_deleted=?, updated=?" + (", status=?" if status else "")
    vals = list(SCRUB.values()) + [time.time(), time.time()] + ([status] if status else [])
    db.run(f"UPDATE orders SET {sets} WHERE id=?", *vals, oid)
    db.run("UPDATE outbox SET body='(deleted)', reply_to=NULL, to_addr=NULL WHERE body LIKE ?", f"%/o/{oid}?%")


def run_once(now: float | None = None) -> dict:
    now = now or time.time()
    done = {"unpaid": 0, "paid_files": 0, "paid_contact": 0}
    for o in db.all_(f"SELECT id FROM orders WHERE status IN ({','.join('?' * len(UNPAID))}) "
                     "AND COALESCE(files_deleted,0)=0 AND created < ?", *UNPAID, now - UNPAID_FILES_DAYS * DAY):
        forget_order(o["id"])
        done["unpaid"] += 1
    for o in db.all_("SELECT id FROM orders WHERE status IN ('paid','refunded') AND COALESCE(files_deleted,0)=0 AND paid_at < ?",
                     now - PAID_FILES_DAYS * DAY):
        _delete_files(o["id"])
        db.run("UPDATE orders SET files_deleted=? WHERE id=?", now, o["id"])
        done["paid_files"] += 1
    for o in db.all_("SELECT id FROM orders WHERE status IN ('paid','refunded') AND email != '' AND paid_at < ?",
                     now - PAID_CONTACT_DAYS * DAY):
        forget_order(o["id"])
        done["paid_contact"] += 1
    db.run("UPDATE orders SET ip=NULL WHERE ip IS NOT NULL AND created < ?", now - IP_DAYS * DAY)
    db.run("DELETE FROM outbox WHERE sent IS NOT NULL AND sent < ?", now - OUTBOX_DAYS * DAY)
    db.run("UPDATE payments SET raw=NULL WHERE raw IS NOT NULL AND created < ?", now - PAYMENT_RAW_DAYS * DAY)
    db.run("UPDATE interest SET email=NULL, message=NULL WHERE created < ?", now - INTEREST_DAYS * DAY)
    db.run("UPDATE packs SET email='', note=NULL WHERE email != '' AND (pages_left <= 0 OR status != 'active') "
           "AND created < ?", now - PACK_DAYS * DAY)
    return done


def _loop():
    while True:
        try:
            r = run_once()
            if any(r.values()):
                logging.info("retention: %s", r)
        except Exception:
            logging.exception("retention run failed")
        time.sleep(3600)


def start():
    threading.Thread(target=_loop, name="retention", daemon=True).start()
