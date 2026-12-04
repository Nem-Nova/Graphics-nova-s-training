"""Helpful automatic emails about a customer's own order or pack (runs with the hourly clean-up).

- Unpaid proof: a reminder 7, 14 and 21 days after it was made, and a last one 3 days before it expires (day 27).
- Paid order: a "how did it print?" check-in 2 days after payment, and a warning 7 days before the files are
  deleted (day 83 of 90).
- Page pack: a note when it gets down to 2 pages or fewer, and another when it's used up.

Each email is sent once (table sent_notices), only between 9 AM and 6 PM Eastern, never to deleted contacts, and
every one carries a link to turn these emails off for that order or pack. If the server was down for a while, only
the latest reminder due is sent, not a pile of them.
"""
from __future__ import annotations
import json, time
from datetime import datetime
from zoneinfo import ZoneInfo

from app import config, db, emails, mailer, retention

DAY = 86400
EASTERN = ZoneInfo("America/New_York")
PROOF_STEPS = [(7, "proof_w1"), (14, "proof_w2"), (21, "proof_w3"),
               (retention.UNPAID_FILES_DAYS - 3, "proof_last")]
CHECKIN_DAYS = 2
FILES_WARN_DAYS = retention.PAID_FILES_DAYS - 7
PACK_LOW = 2


def _sent(kind: str, ref: str) -> set:
    return {r["key"] for r in db.all_("SELECT key FROM sent_notices WHERE kind=? AND ref=?", kind, ref)}


def _mark(kind: str, ref: str, *keys):
    for k in keys:
        db.run("INSERT OR IGNORE INTO sent_notices(kind, ref, key, sent) VALUES(?,?,?,?)", kind, ref, k, time.time())


def _date(ts: float) -> str:
    d = datetime.fromtimestamp(ts, EASTERN)
    return d.strftime("%A, %B ") + str(d.day)


def order_link(o) -> str:
    return f"{config.PUBLIC_URL}/o/{o['id']}?t={o['token']}"


def order_stop(o) -> str:
    return f"{config.PUBLIC_URL}/o/{o['id']}/reminders?t={o['token']}"


def pack_stop(code) -> str:
    return f"{config.PUBLIC_URL}/packs/reminders?code={code}"


def daytime(now: float) -> bool:
    return 9 <= datetime.fromtimestamp(now, EASTERN).hour < 18


def run_once(now: float | None = None, force_daytime: bool = False) -> dict:
    now = now or time.time()
    done = {"proof": 0, "checkin": 0, "files": 0, "pack": 0}
    if not (force_daytime or daytime(now)):
        return done
    # unpaid proofs
    for o in db.all_("SELECT * FROM orders WHERE status='proof' AND email != '' AND COALESCE(no_reminders,0)=0 "
                     "AND COALESCE(test,0)=0 AND created < ?", now - PROOF_STEPS[0][0] * DAY):
        age = (now - o["created"]) / DAY
        due = [key for days, key in PROOF_STEPS if age >= days]
        sent = _sent("order", o["id"])
        if not due or due[-1] in sent:
            continue
        key = due[-1]
        skipped = json.loads(o.get("skipped") or "[]")
        expires = _date(o["created"] + retention.UNPAID_FILES_DAYS * DAY)
        last = key == "proof_last"
        mailer.send(o["email"], ("Your tactile graphics proof expires in 3 days" if last
                                 else "Your tactile graphics proof is waiting"),
                    emails.proof_reminder(order_link(o), o, expires, last=last,
                                          waiting_decision=bool(skipped) and not o.get("partial_ok"),
                                          stop_link=order_stop(o)))
        _mark("order", o["id"], *due)                      # earlier ones it missed are skipped, not sent late
        _log(o["id"], f"automatic email: {'last proof reminder' if last else 'proof reminder'}")
        done["proof"] += 1
    # paid orders: check-in, then files-expiring warning
    paid_when = "COALESCE(paid_at, updated, created)"
    for o in db.all_(f"SELECT *, {paid_when} AS pw FROM orders WHERE status='paid' AND email != '' "
                     "AND COALESCE(no_reminders,0)=0 AND COALESCE(test,0)=0 AND COALESCE(files_deleted,0)=0 "
                     f"AND {paid_when} < ?", now - CHECKIN_DAYS * DAY):
        sent = _sent("order", o["id"])
        age = (now - o["pw"]) / DAY
        if age >= FILES_WARN_DAYS:
            if "files_warn" not in sent:
                mailer.send(o["email"], "Your tactile graphics files will be deleted in 7 days",
                            emails.files_expiring(order_link(o), _date(o["pw"] + retention.PAID_FILES_DAYS * DAY),
                                                  stop_link=order_stop(o)))
                _mark("order", o["id"], "files_warn", "checkin")
                _log(o["id"], "automatic email: files will be deleted in 7 days")
                done["files"] += 1
        elif "checkin" not in sent and age < 14:
            mailer.send(o["email"], "How did your tactile graphics turn out?",
                        emails.check_in(order_link(o), stop_link=order_stop(o)))
            _mark("order", o["id"], "checkin")
            _log(o["id"], "automatic email: how did it print?")
            done["checkin"] += 1
    # page packs running low or used up (a pack topped up again gets its notes re-armed)
    db.run("DELETE FROM sent_notices WHERE kind='pack' AND ref IN (SELECT code FROM packs WHERE pages_left > ?)",
           PACK_LOW)
    for p in db.all_("SELECT * FROM packs WHERE status='active' AND email != '' AND COALESCE(no_reminders,0)=0 "
                     "AND pages_left <= ?", PACK_LOW):
        key = "pack_empty" if p["pages_left"] <= 0 else "pack_low"
        sent = _sent("pack", p["code"])
        if key in sent:
            continue
        mailer.send(p["email"], f"Your page pack is {'used up' if key == 'pack_empty' else 'running low'}",
                    emails.pack_low(p["code"], p["pages_left"], stop_link=pack_stop(p["code"])))
        _mark("pack", p["code"], key, *(["pack_low"] if key == "pack_empty" else []))
        db.run("INSERT INTO admin_log(created, kind, ref, action, detail) VALUES(?,?,?,?,?)", time.time(), "pack",
               p["code"], f"automatic email: pack {'used up' if key == 'pack_empty' else 'running low'}", "")
        done["pack"] += 1
    return done


def _log(oid: str, action: str):
    db.run("INSERT INTO admin_log(created, kind, ref, action, detail) VALUES(?,?,?,?,?)",
           time.time(), "order", oid, action, "")
