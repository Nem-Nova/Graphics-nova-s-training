"""Phone alerts through Pushover (pushover.net): a different sound for each kind of event.

new     - someone uploaded an order, asked for changes, or sent a mailed-copy message (a normal boop)
paid    - an order or page pack was paid for (a happy sound)
failed  - an order failed to convert (an angry sound)

The admin sets the Pushover keys and sounds on /admin/alerts. Sending happens on a background thread,
so a slow or broken Pushover never delays a customer.
"""
import logging, threading
import httpx
from app import config, settings

log = logging.getLogger("nova.notify")
API = "https://api.pushover.net/1/messages.json"
EVENTS = {"new": ("New upload or message", "pushover"), "paid": ("Payment received", "cashregister"),
          "failed": ("Order failed", "siren")}
SOUNDS = ["pushover", "bike", "bugle", "cashregister", "classical", "cosmic", "falling", "gamelan", "incoming",
          "intermission", "magic", "mechanical", "pianobar", "siren", "spacealarm", "tugboat", "alien", "climb",
          "persistent", "echo", "updown", "vibrate", "none"]
_post = None      # tests replace this


def configured() -> bool:
    return bool(settings.get("pushover_user") and settings.get("pushover_token"))


def sound_for(event: str) -> str:
    return settings.get(f"alert_sound_{event}") or EVENTS[event][1]


def enabled(event: str) -> bool:
    v = settings.get(f"alert_on_{event}")
    return True if v is None else bool(v)


def send(event: str, message: str, title: str = "", url: str = "", test_order: bool = False, force: bool = False):
    """Queue one alert. test_order: skipped unless the admin wants alerts for test orders."""
    if event not in EVENTS or not configured():
        return False
    if not force and (not enabled(event) or (test_order and not settings.get("alert_test_orders"))):
        return False
    data = {"token": settings.get("pushover_token"), "user": settings.get("pushover_user"),
            "message": message[:1000], "title": (title or EVENTS[event][0])[:250], "sound": sound_for(event),
            "priority": 1 if event == "failed" else 0}
    if url:
        data.update(url=url[:500], url_title="Open in admin")

    def go():
        try:
            (_post or (lambda d: httpx.post(API, data=d, timeout=15)))(data)
        except Exception:
            log.warning("Pushover alert failed", exc_info=True)
    if _post:                       # tests: send right away
        go()
    else:
        threading.Thread(target=go, daemon=True).start()
    return True


def order_url(oid: str) -> str:
    return f"{config.PUBLIC_URL}/admin/order/{oid}"
