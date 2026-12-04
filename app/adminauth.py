"""Admin password, login sessions and the emailed password reset.

- The password is stored as a scrypt hash in DATA_DIR/admin_auth.json once set through the reset page.
  Until then the ADMIN_PASSWORD setting from /etc/nova-graphics.env is used.
- Logging in sets a signed, HttpOnly, SameSite=Strict cookie. "Keep me signed in" (the default) lasts 30 days
  and renews itself while the admin keeps using it; a shared-computer login lasts 12 hours and ends when the
  browser closes. Changing the password, or "Sign out everywhere", ends every session on every device.
- "Forgot password" emails a one-time link to NOTIFY_EMAIL only (no address can be typed in), valid 60 minutes.
"""
from __future__ import annotations
import hashlib, hmac, json, os, secrets, time

from app import config

SESSION_COOKIE = "nova_admin"
SESSION_HOURS = 12            # shared-computer login
REMEMBER_DAYS = 30           # "keep me signed in on this device"
RENEW_WHEN_DAYS_LEFT = 27    # renew a remembered login at most about once every 3 days of use
RESET_MINUTES = 60
MIN_LENGTH = 12


def _path(name):
    return os.path.join(config.DATA_DIR, name)


def _read(name, default):
    try:
        return json.load(open(_path(name)))
    except (OSError, ValueError):
        return default


def _write(name, data):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    tmp = _path(name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, _path(name))


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()


def password_ok(password: str) -> bool:
    if not password:
        return False
    stored = _read("admin_auth.json", {})
    if stored.get("hash"):
        return hmac.compare_digest(stored["hash"], _hash(password, bytes.fromhex(stored["salt"])))
    return bool(config.ADMIN_PASSWORD) and hmac.compare_digest(password, config.ADMIN_PASSWORD)


def set_password(password: str):
    salt = secrets.token_bytes(16)
    _write("admin_auth.json", {"hash": _hash(password, salt), "salt": salt.hex(), "changed": time.time()})
    _write("admin_session_key.json", {"key": secrets.token_hex(32)})      # ends all existing sessions
    _write("admin_reset.json", {})


def password_problem(new: str, again: str) -> str:
    if new != again:
        return "The two passwords don't match."
    if len(new) < MIN_LENGTH:
        return f"Use at least {MIN_LENGTH} characters. A few unrelated words works well."
    return ""


def _session_key() -> bytes:
    k = _read("admin_session_key.json", {}).get("key")
    if not k:
        k = secrets.token_hex(32)
        _write("admin_session_key.json", {"key": k})
    return bytes.fromhex(k)


def new_session(remember: bool = True) -> str:
    kind = "r" if remember else "s"
    exp = str(int(time.time() + (REMEMBER_DAYS * 86400 if remember else SESSION_HOURS * 3600)))
    sig = hmac.new(_session_key(), f"admin|{kind}|{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{kind}.{sig}"


def session_info(value: str) -> dict | None:
    """{'remember': bool, 'expires': ts} for a valid login cookie, else None."""
    try:
        exp, kind, sig = (value or "").split(".", 2)
        if int(exp) < time.time() or kind not in ("r", "s"):
            return None
    except ValueError:
        return None
    want = hmac.new(_session_key(), f"admin|{kind}|{exp}".encode(), hashlib.sha256).hexdigest()
    return {"remember": kind == "r", "expires": int(exp)} if hmac.compare_digest(want, sig) else None


def session_ok(value: str) -> bool:
    return session_info(value) is not None


def needs_renewal(value: str) -> bool:
    i = session_info(value)
    return bool(i and i["remember"] and i["expires"] - time.time() < RENEW_WHEN_DAYS_LEFT * 86400)


def sign_out_everywhere():
    _write("admin_session_key.json", {"key": secrets.token_hex(32)})


def new_reset_token() -> str:
    token = secrets.token_urlsafe(32)
    _write("admin_reset.json", {"hash": hashlib.sha256(token.encode()).hexdigest(),
                                "expires": time.time() + RESET_MINUTES * 60})
    return token


def reset_token_ok(token: str) -> bool:
    r = _read("admin_reset.json", {})
    return bool(token and r.get("hash") and r.get("expires", 0) > time.time()
                and hmac.compare_digest(r["hash"], hashlib.sha256(token.encode()).hexdigest()))
