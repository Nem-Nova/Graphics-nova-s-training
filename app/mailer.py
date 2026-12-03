"""E-mail. Messages to info@novastraining.com go through the WordPress relay on novastraining.com
(the same mail system that delivers its contact forms). SMTP is used if configured. Never raises."""
import os, secrets, smtplib, logging, threading, time
from email.message import EmailMessage
import httpx
from app import config

log = logging.getLogger("mailer")
_state = {"paired": None, "detail": "not checked yet"}
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NovaGraphics/1.0; +https://graphics.novastraining.com)",
           "Accept": "application/json"}


def _key_path():
    return os.path.join(config.DATA_DIR, "wp_relay.key")


def _key():
    p = _key_path()
    if not os.path.exists(p):
        os.makedirs(config.DATA_DIR, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48))
    return open(p).read().strip()


def pair_relay():
    """Register this server's key with the WordPress relay once. Safe to call repeatedly."""
    if not config.WP_RELAY_URL:
        _state.update(paired=False, detail="relay disabled")
        return False
    try:
        with httpx.Client(timeout=20, headers=HEADERS, follow_redirects=True) as c:
            g = c.get(f"{config.WP_RELAY_URL}/status")
            try:
                st = g.json()
            except ValueError:
                _state.update(paired=False, detail=f"status reply {g.status_code} {g.headers.get('content-type','')}: "
                                                   f"{' '.join(g.text.split())[:150]}")
                return False
            if st.get("paired"):
                _state.update(paired=True, detail="paired")
                return True
            r = c.post(f"{config.WP_RELAY_URL}/pair", json={"key": _key()})
            ok = r.status_code == 200 and r.json().get("paired")
            _state.update(paired=bool(ok), detail="paired just now" if ok else f"pairing failed: {r.status_code} {r.text[:200]}")
            return bool(ok)
    except Exception as e:
        _state.update(paired=False, detail=f"relay not reachable: {e}")
        return False


def start_pairing():
    def loop():
        while not pair_relay():
            time.sleep(300)
    threading.Thread(target=loop, daemon=True).start()


def relay_status():
    return dict(_state)


def _send_relay(subject, body, reply_to):
    try:
        r = httpx.post(f"{config.WP_RELAY_URL}/notify", timeout=30, headers={**HEADERS, "X-Nova-Key": _key()},
                       json={"subject": subject, "body": body, "reply_to": reply_to})
        if r.status_code == 200 and r.json().get("sent"):
            return True
        log.warning("relay send failed: %s %s", r.status_code, r.text[:300])
    except Exception as e:
        log.warning("relay send failed: %s", e)
    return False


def send(to: str, subject: str, body: str, reply_to: str = "") -> bool:
    if not to:
        return False
    if to.strip().lower() == config.INFO_EMAIL.lower() and config.WP_RELAY_URL:
        if _send_relay(subject, body, reply_to):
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
