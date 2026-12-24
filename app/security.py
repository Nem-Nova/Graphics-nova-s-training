"""Web-facing protections: browser security headers, cross-site form blocking, login and guessing limits,
and keeping private order links out of the logs."""
from __future__ import annotations
import logging, re, threading, time
from collections import defaultdict, deque
from urllib.parse import urlsplit

from app import config

PAYPAL_HOSTS = "https://www.paypal.com https://www.sandbox.paypal.com"
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; img-src 'self' data: https://novastraining.com; "
       "connect-src 'self'; frame-src 'none'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; "
       f"form-action 'self' {PAYPAL_HOSTS}; upgrade-insecure-requests")
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",              # order links carry their key; never send them to other sites
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
PRIVATE = re.compile(r"^/(o|admin|packs/(return|balance)|relay)(/|$)")


class _Window:
    """Counts events per key over a sliding time window (in memory; resets on restart, which is fine)."""
    def __init__(self):
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def add(self, key: str, window: float) -> int:
        now = time.time()
        with self.lock:
            q = self.hits[key]
            q.append(now)
            while q and q[0] < now - window:
                q.popleft()
            if len(self.hits) > 50000:              # never grow without bound
                self.hits.clear()
            return len(q)

    def count(self, key: str, window: float) -> int:
        now = time.time()
        with self.lock:
            q = self.hits.get(key)
            if not q:
                return 0
            while q and q[0] < now - window:
                q.popleft()
            return len(q)


limits = _Window()
ADMIN_FAILS, ADMIN_WINDOW = 8, 900        # 8 wrong admin passwords per address per 15 minutes
GUESS_MAX, GUESS_WINDOW = 15, 3600        # 15 pack-code or order-link misses per address per hour
ORDERS_MAX, ORDERS_WINDOW = 12, 600       # 12 uploads per address per 10 minutes (on top of the page limits)


def too_many(kind: str, ip: str, max_n: int, window: float) -> bool:
    return limits.count(f"{kind}:{ip}", window) >= max_n


def record(kind: str, ip: str, window: float) -> int:
    return limits.add(f"{kind}:{ip}", window)


def same_site(origin_or_referer: str) -> bool:
    try:
        u = urlsplit(origin_or_referer)
    except ValueError:
        return False
    mine = urlsplit(config.PUBLIC_URL)
    if (u.scheme, u.hostname) == (mine.scheme, mine.hostname):
        return True
    local = ("testserver", "localhost", "127.0.0.1")
    return mine.hostname in local and u.hostname in local      # only when the site itself runs locally (tests, dev)


def cross_site_post(method: str, path: str, headers) -> bool:
    """A form posted from another website (or by a page tricking the admin's browser). The email relay is
    server-to-server with its own key, so it is exempt. Browsers always send Origin on cross-site POSTs."""
    if method not in ("POST", "PUT", "PATCH", "DELETE") or path.startswith("/relay/"):
        return False
    src = headers.get("origin") or headers.get("referer") or ""
    if not src or src == "null":
        # no Origin and no Referer: not a normal browser form post; only allowed for non-admin endpoints
        return path.startswith("/admin")
    return not same_site(src)


class _NoSecrets(logging.Filter):
    """Access log lines keep the path but drop the query string, which holds order keys (?t=...) and codes."""
    rx = re.compile(r'(\"[A-Z]+ [^ ?"]*)\?[^ "]*')

    def filter(self, record):
        try:
            if record.args and isinstance(record.args, tuple):
                record.args = tuple(re.sub(r"\?.*$", "", a) if isinstance(a, str) and "?" in a else a
                                    for a in record.args)
            record.msg = self.rx.sub(r"\1", str(record.msg))
        except Exception:
            pass
        return True


def quiet_logs():
    logging.getLogger("uvicorn.access").addFilter(_NoSecrets())
