"""E-mail.

Messages to info@novastraining.com are queued in the outbox. A snippet on novastraining.com
(deploy/wp-notify-snippet.php) checks the outbox every few minutes and sends them with WordPress's
own mail, the same system that delivers its contact forms. (WordPress.com blocks requests coming
from servers, so WordPress pulls instead of us pushing.) SMTP is used for other addresses if configured.
"""
import hashlib, hmac, os, smtplib, logging, time
from email.message import EmailMessage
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


def send(to: str, subject: str, body: str, reply_to: str = "") -> bool:
    if not to:
        return False
    if to.strip().lower() == config.INFO_EMAIL.lower():
        db.run("INSERT INTO outbox(created, subject, body, reply_to) VALUES(?,?,?,?)",
               time.time(), subject[:200], body[:8000], reply_to[:200])
        return True
    if not config.SMTP_HOST:
        return False
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = config.MAIL_FROM, to, subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    try:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
            s.starttls()
            if config.SMTP_USER:
                s.login(config.SMTP_USER, config.SMTP_PASSWORD)
            s.send_message(msg)
        return True
    except Exception as e:                       # never break an order over e-mail
        log.warning("mail to %s failed: %s", to, e)
        return False
