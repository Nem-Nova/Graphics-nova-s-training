import sqlite3, os, json, time, threading
from app import config

_local = threading.local()
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders(
  id TEXT PRIMARY KEY, token TEXT NOT NULL, email TEXT NOT NULL, name TEXT,
  created REAL, updated REAL, status TEXT, code TEXT, math_code TEXT, purpose TEXT,
  source_pages INTEGER DEFAULT 0, workable_pages INTEGER DEFAULT 0, tactile_pages INTEGER DEFAULT 0,
  price_cents INTEGER DEFAULT 0, paid_via TEXT, paid_at REAL, paypal_order_id TEXT, pack_code TEXT,
  revisions INTEGER DEFAULT 0, feedback TEXT, description TEXT, status_reason TEXT, notes TEXT, error TEXT,
  report TEXT);
CREATE TABLE IF NOT EXISTS packs(
  code TEXT PRIMARY KEY, email TEXT, pages_total INTEGER, pages_left INTEGER, created REAL,
  source TEXT, paypal_order_id TEXT, status TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS pack_uses(code TEXT, order_id TEXT, pages INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS payments(
  paypal_order_id TEXT PRIMARY KEY, kind TEXT, ref TEXT, amount_cents INTEGER, status TEXT,
  created REAL, captured REAL, raw TEXT);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, subject TEXT, body TEXT, reply_to TEXT, sent REAL);
CREATE TABLE IF NOT EXISTS interest(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, created REAL, email TEXT, message TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS refunds(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, kind TEXT, ref TEXT, method TEXT, amount_cents INTEGER,
  pages INTEGER, paypal_refund_id TEXT, status TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS discounts(
  code TEXT PRIMARY KEY, kind TEXT, value INTEGER, max_uses INTEGER, uses INTEGER DEFAULT 0, expires REAL,
  active INTEGER DEFAULT 1, note TEXT, created REAL);
CREATE TABLE IF NOT EXISTS house_rules(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, updated REAL, text TEXT, active INTEGER DEFAULT 1,
  source_oid TEXT, uses INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS ai_calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, oid TEXT, calls INTEGER, input INTEGER, output INTEGER,
  cache_write INTEGER, cache_read INTEGER, cached INTEGER);
CREATE TABLE IF NOT EXISTS order_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, oid TEXT, created REAL, role TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS order_messages_oid ON order_messages(oid);
CREATE TABLE IF NOT EXISTS sent_notices(
  kind TEXT, ref TEXT, key TEXT, sent REAL, PRIMARY KEY(kind, ref, key));
CREATE TABLE IF NOT EXISTS admin_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, kind TEXT, ref TEXT, action TEXT, detail TEXT);
"""


def conn():
    c = getattr(_local, "c", None)
    if c is None:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        c = sqlite3.connect(os.path.join(config.DATA_DIR, "graphics.db"), timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA secure_delete=ON")       # deleted personal data is overwritten, not left in free pages
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        cols = [r[1] for r in c.execute("PRAGMA table_info(interest)")]
        if "visitor" not in cols:
            c.execute("ALTER TABLE interest ADD COLUMN visitor TEXT")
        ocols = [r[1] for r in c.execute("PRAGMA table_info(orders)")]
        for col in ("ai_in", "ai_out", "ai_cw", "ai_cr", "partial_ok", "test"):
            if col not in ocols:
                c.execute(f"ALTER TABLE orders ADD COLUMN {col} INTEGER DEFAULT 0")
        if "files_deleted" not in ocols:
            c.execute("ALTER TABLE orders ADD COLUMN files_deleted REAL DEFAULT 0")
        if "ip" not in ocols:
            c.execute("ALTER TABLE orders ADD COLUMN ip TEXT")
        if "skipped" not in ocols:
            c.execute("ALTER TABLE orders ADD COLUMN skipped TEXT")
        for col, typ in (("admin_instruction", "TEXT"), ("admin_mode", "TEXT"), ("admin_notify", "INTEGER DEFAULT 0"),
                         ("status_before", "TEXT"), ("no_reminders", "INTEGER DEFAULT 0"), ("admin_note", "TEXT"), ("refunded_cents", "INTEGER DEFAULT 0"), ("discount_code", "TEXT"),
                         ("discount_cents", "INTEGER DEFAULT 0"), ("ai_usd", "REAL"), ("paper", "TEXT DEFAULT 'letter'"),
                      ("mode", "TEXT DEFAULT 'professional'"), ("subjects", "TEXT DEFAULT ''"),
                      ("ai_retries", "INTEGER DEFAULT 0"), ("ai_wait_until", "REAL"), ("starts", "INTEGER DEFAULT 0")):
            if col not in ocols:
                c.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
        pcols = [r[1] for r in c.execute("PRAGMA table_info(payments)")]
        for col, typ in (("capture_id", "TEXT"), ("refunded_cents", "INTEGER DEFAULT 0")):
            if col not in pcols:
                c.execute(f"ALTER TABLE payments ADD COLUMN {col} {typ}")
        if "no_reminders" not in [r[1] for r in c.execute("PRAGMA table_info(packs)")]:
            c.execute("ALTER TABLE packs ADD COLUMN no_reminders INTEGER DEFAULT 0")
        if "read" not in cols:
            c.execute("ALTER TABLE interest ADD COLUMN read INTEGER DEFAULT 0")
        if "to_addr" not in [r[1] for r in c.execute("PRAGMA table_info(outbox)")]:
            c.execute("ALTER TABLE outbox ADD COLUMN to_addr TEXT")
        for sql in ("CREATE INDEX IF NOT EXISTS orders_status ON orders(status)",
                    "CREATE INDEX IF NOT EXISTS orders_created ON orders(created)",
                    "CREATE INDEX IF NOT EXISTS orders_email ON orders(email)",
                    "CREATE INDEX IF NOT EXISTS payments_ref ON payments(kind, ref)",
                    "CREATE INDEX IF NOT EXISTS refunds_ref ON refunds(kind, ref)",
                    "CREATE INDEX IF NOT EXISTS admin_log_ref ON admin_log(kind, ref)",
                    "CREATE UNIQUE INDEX IF NOT EXISTS pack_uses_order ON pack_uses(order_id)"):
            try:
                c.execute(sql)
            except sqlite3.Error:          # e.g. old duplicate rows block the unique index; the code checks anyway
                pass
        _local.c = c
    return c


def one(sql, *a):
    r = conn().execute(sql, a).fetchone()
    return dict(r) if r else None


def all_(sql, *a):
    return [dict(r) for r in conn().execute(sql, a).fetchall()]


def run(sql, *a):
    return conn().execute(sql, a)


def update_order(oid, **kw):
    kw["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in kw)
    run(f"UPDATE orders SET {cols} WHERE id=?", *kw.values(), oid)


def update_order_if(oid, statuses, **kw) -> bool:
    """Update an order only while its status is one of `statuses`. True if it changed.
    Used wherever two requests (or a request and the converter) could race."""
    if isinstance(statuses, str):
        statuses = (statuses,)
    kw["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in kw)
    marks = ",".join("?" * len(statuses))
    cur = run(f"UPDATE orders SET {cols} WHERE id=? AND status IN ({marks})", *kw.values(), oid, *statuses)
    return cur.rowcount == 1


def add_message(oid: str, role: str, text: str):
    """One line of an order's conversation: role is customer, admin or claude."""
    if text and text.strip():
        run("INSERT INTO order_messages(oid, created, role, text) VALUES(?,?,?,?)", oid, time.time(), role,
            text.strip()[:8000])


def messages(oid: str, limit: int | None = None) -> list:
    rows = all_("SELECT * FROM order_messages WHERE oid=? ORDER BY id", oid)
    return rows[-limit:] if limit else rows


MAX_RULES, MAX_RULE_LEN = 40, 400


def active_rules() -> list[str]:
    """The admin's approved house rules, sent to Claude with every page."""
    return [r["text"] for r in all_("SELECT text FROM house_rules WHERE active=1 ORDER BY id")][:MAX_RULES]
