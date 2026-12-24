"""Discount codes: a percent or a dollar amount off an order, with optional use limit and end date.
A code is counted as used when the order is paid. A code that takes the whole price makes the order free."""
from __future__ import annotations
import re, secrets, time

from app import db

CODE_RE = re.compile(r"^[A-Z0-9-]{3,30}$")


def clean(code: str) -> str:
    return (code or "").strip().upper()


def new_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "SAVE-" + "".join(secrets.choice(alphabet) for _ in range(6))


def get(code: str):
    return db.one("SELECT * FROM discounts WHERE code=?", clean(code)) if code else None


def problem(d) -> str:
    """Why a code can't be used now ('' if it can)."""
    if not d or not d["active"]:
        return "That discount code isn't valid."
    if d["expires"] and d["expires"] < time.time():
        return "That discount code has expired."
    if d["max_uses"] and (d["uses"] or 0) >= d["max_uses"]:
        return "That discount code has been used up."
    return ""


def amount_off(d, base_cents: int) -> int:
    if not d:
        return 0
    if d["kind"] == "percent":
        return min(base_cents, round(base_cents * max(0, min(100, d["value"])) / 100))
    return min(base_cents, max(0, d["value"]))


def order_discount(o) -> int:
    """Cents off this order right now (0 if it has no usable code). Paid orders keep what they got."""
    if o.get("status") in ("paid", "refunded"):
        return o.get("discount_cents") or 0
    d = get(o.get("discount_code") or "")
    if not d or problem(d):
        return 0
    return amount_off(d, o.get("price_cents") or 0)


def final_cents(o) -> int:
    return max(0, (o.get("price_cents") or 0) - order_discount(o))


def describe(d) -> str:
    if not d:
        return ""
    return f"{d['value']}% off" if d["kind"] == "percent" else f"${d['value']/100:,.2f} off"


def take_use(code: str) -> bool:
    """Count one use of a code, only if it still has uses left. True if counted."""
    cur = db.run("UPDATE discounts SET uses = COALESCE(uses,0) + 1 WHERE code=? AND active=1 "
                 "AND (expires IS NULL OR expires=0 OR expires>=?) "
                 "AND (max_uses IS NULL OR max_uses=0 OR COALESCE(uses,0) < max_uses)", clean(code), time.time())
    return cur.rowcount == 1


def give_back(code: str):
    db.run("UPDATE discounts SET uses = MAX(0, COALESCE(uses,0) - 1) WHERE code=?", clean(code))


def mark_used(oid: str, off: int | None = None, count: bool = True):
    """Freeze the discount on a paid order and count one use. `off` is the cents actually taken off at checkout
    (a PayPal payment is fixed when the customer leaves for PayPal, so a later change to the code can't alter it)."""
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o or not o.get("discount_code"):
        return
    if off is None:
        off = order_discount(dict(o, status="proof"))
    db.run("UPDATE orders SET discount_cents=? WHERE id=?", off, oid)
    if off > 0 and count:
        db.run("UPDATE discounts SET uses = COALESCE(uses,0) + 1 WHERE code=?", o["discount_code"])
