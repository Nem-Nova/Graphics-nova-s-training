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


def mark_used(oid: str):
    """Freeze the discount on the order and count one use (call when the order is paid)."""
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    if not o or not o.get("discount_code"):
        return
    off = order_discount(dict(o, status="proof"))
    db.run("UPDATE orders SET discount_cents=? WHERE id=?", off, oid)
    db.run("UPDATE discounts SET uses = COALESCE(uses,0) + 1 WHERE code=?", o["discount_code"])
