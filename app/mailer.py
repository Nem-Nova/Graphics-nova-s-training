"""E-mail.

All email (to customers, to info@novastraining.com and owner alerts) is queued in the outbox. A snippet on novastraining.com
(deploy/wp-notify-snippet.php) checks the outbox every few minutes and sends them with WordPress's
own mail, the same system that delivers its contact forms. (WordPress.com blocks requests coming
from servers, so WordPress pulls instead of us pushing.) Customer emails go the same way.
"""
import hashlib, hmac, os, logging, time
from app import config, db

log = logging.getLogger("mailer")


def _path(name):
    return os.path.join(config.DATA_DIR, name)


def relay_window_open():
    """WordPress may pair only within 3 days of this feature first starting."""
    p = _path("wp_relay.started")
    if not os.path.exists(p):
        os.makedirs(config.DATA_DIR, exist_ok=True)
        with open(p, "w") as f:
            f.write(str(time.time()))
    return time.time() - float(open(p).read().strip() or 0) < 3 * 86400


def relay_paired():
    return os.path.exists(_path("wp_relay.keyhash"))


def relay_pair(key: str) -> str:
    if relay_paired():
        return "already_paired"
    if not relay_window_open():
        return "window_closed"
    if len(key or "") < 40:
        return "bad_key"
    fd = os.open(_path("wp_relay.keyhash"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(hashlib.sha256(key.encode()).hexdigest())
    return "ok"


def relay_key_ok(key: str) -> bool:
    if not key or not relay_paired():
        return False
    want = open(_path("wp_relay.keyhash")).read().strip()
    return hmac.compare_digest(want, hashlib.sha256(key.encode()).hexdigest())


def relay_seen():
    with open(_path("wp_relay.lastpoll"), "w") as f:
        f.write(str(time.time()))


def relay_status():
    last = 0.0
    try:
        last = float(open(_path("wp_relay.lastpoll")).read())
    except (OSError, ValueError):
        pass
    working = relay_paired() and time.time() - last < 30 * 60
    pending = db.one("SELECT COUNT(*) AS n FROM outbox WHERE sent IS NULL")["n"]
    if working:
        detail = "WordPress is picking up messages"
    elif relay_paired():
        detail = "paired, but WordPress hasn't checked in during the last 30 minutes"
    else:
        detail = "waiting for WordPress to connect"
    return {"paired": working, "detail": detail, "pending": pending}


def start_pairing():
    relay_window_open()      # starts the 3-day pairing window clock


EMAIL_OK = __import__("re").compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def send(to: str, subject: str, body: str, reply_to: str = "") -> bool:
    """Queue an email. WordPress picks it up within about 5 minutes and sends it from info@novastraining.com."""
    to = (to or "").strip()
    if not EMAIL_OK.match(to):
        return False
    if test_inbox() and to.lower() == test_inbox():
        return False                          # owner test address: no real mail
    to_addr = None if to.lower() == config.INFO_EMAIL.lower() else to
    db.run("INSERT INTO outbox(created, to_addr, subject, body, reply_to) VALUES(?,?,?,?,?)",
           time.time(), to_addr, subject[:200], body[:8000], (reply_to or "")[:200])
    return True


def test_inbox() -> str:
    """The test address whose emails are not sent, unless turned off on the admin page."""
    from app import settings
    return "" if settings.get("test_inbox_off") else config.TEST_EMAIL
