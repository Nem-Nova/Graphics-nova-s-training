"""PayPal Orders v2 (redirect flow: create -> customer approves on PayPal -> capture)."""
import time, httpx
from app import config

_token = {"value": None, "exp": 0}


def creds() -> tuple[str, str, str]:
    """(mode, client id, secret). Live keys saved on the admin PayPal page win over the server's env file."""
    from app import settings
    live = settings.get("paypal_live") or {}
    if settings.get("paypal_mode") == "live" and live.get("client_id") and live.get("secret"):
        return "live", live["client_id"], live["secret"]
    return config.PAYPAL_ENV, config.PAYPAL_CLIENT_ID, config.PAYPAL_SECRET


def mode() -> str:
    return creds()[0]


def base(env: str | None = None):
    return "https://api-m.paypal.com" if (env or mode()) == "live" else "https://api-m.sandbox.paypal.com"


def check(client_id: str, secret: str, env: str) -> str:
    """'' if PayPal accepts these app credentials, else a plain explanation."""
    try:
        with _client() as c:
            r = c.post(base(env) + "/v1/oauth2/token", data={"grant_type": "client_credentials"},
                       auth=(client_id, secret))
    except Exception:
        return "Couldn't reach PayPal just now. Try again in a minute."
    if r.status_code == 200:
        return ""
    if r.status_code == 401:
        return ("PayPal didn't accept that Client ID and Secret" +
                (" for live payments. Make sure you copied them from the Live tab, not Sandbox." if env == "live" else "."))
    return f"PayPal answered with an error ({r.status_code}). Try again in a minute."


def forget_token():
    _token.update(value=None, exp=0)


def _client():
    return httpx.Client(timeout=30)


def token():
    if _token["value"] and time.time() < _token["exp"] - 60:
        return _token["value"]
    with _client() as c:
        r = c.post(base() + "/v1/oauth2/token", data={"grant_type": "client_credentials"},
                   auth=creds()[1:])
        r.raise_for_status()
        j = r.json()
    _token.update(value=j["access_token"], exp=time.time() + j.get("expires_in", 3000))
    return _token["value"]


def create_order(amount_cents: int, description: str, custom_id: str, return_url: str, cancel_url: str):
    """Returns (paypal_order_id, approve_url)."""
    body = {
        "intent": "CAPTURE",
        "purchase_units": [{
            "amount": {"currency_code": "USD", "value": f"{amount_cents/100:.2f}"},
            "description": description[:127], "custom_id": custom_id[:127]}],
        "payment_source": {"paypal": {"experience_context": {
            "brand_name": "Nova's Training", "user_action": "PAY_NOW",
            "shipping_preference": "NO_SHIPPING",
            "return_url": return_url, "cancel_url": cancel_url}}},
    }
    with _client() as c:
        r = c.post(base() + "/v2/checkout/orders", json=body,
                   headers={"Authorization": f"Bearer {token()}", "Prefer": "return=representation"})
        r.raise_for_status()
        j = r.json()
    link = next(l["href"] for l in j["links"] if l["rel"] in ("payer-action", "approve"))
    return j["id"], link


def capture(paypal_order_id: str):
    """Capture an approved order. Returns (completed: bool, amount_cents, custom_id, raw)."""
    with _client() as c:
        r = c.post(base() + f"/v2/checkout/orders/{paypal_order_id}/capture", json={},
                   headers={"Authorization": f"Bearer {token()}", "Prefer": "return=representation"})
        if r.status_code == 422 and "ORDER_ALREADY_CAPTURED" in r.text:
            r = c.get(base() + f"/v2/checkout/orders/{paypal_order_id}",
                      headers={"Authorization": f"Bearer {token()}"})
        r.raise_for_status()
        j = r.json()
    pu = j["purchase_units"][0]
    caps = pu.get("payments", {}).get("captures", [])
    done = j.get("status") == "COMPLETED" and any(cp.get("status") == "COMPLETED" for cp in caps)
    amount = round(float(caps[0]["amount"]["value"]) * 100) if caps else 0
    custom = caps[0].get("custom_id") if caps else pu.get("custom_id")
    return done, amount, custom or pu.get("custom_id"), j


def order_status(paypal_order_id: str) -> str:
    """CREATED, APPROVED, COMPLETED, VOIDED... as PayPal reports it."""
    with _client() as c:
        r = c.get(base() + f"/v2/checkout/orders/{paypal_order_id}", headers={"Authorization": f"Bearer {token()}"})
        r.raise_for_status()
        return r.json().get("status", "")


def capture_id(raw: dict) -> str:
    """The capture's ID inside a captured order (needed later for refunds)."""
    try:
        return raw["purchase_units"][0]["payments"]["captures"][0]["id"]
    except (KeyError, IndexError, TypeError):
        return ""


def capture_id_for(paypal_order_id: str) -> str:
    """Look the capture ID up from PayPal (for payments made before it was stored)."""
    with _client() as c:
        r = c.get(base() + f"/v2/checkout/orders/{paypal_order_id}", headers={"Authorization": f"Bearer {token()}"})
        r.raise_for_status()
        return capture_id(r.json())


def refund(cap_id: str, amount_cents: int | None, note: str = "", request_id: str = ""):
    """Refund a captured payment: the whole remaining amount when amount_cents is None, else that amount.
    Returns (ok, refund_id, status, message)."""
    body = {}
    if amount_cents is not None:
        body["amount"] = {"value": f"{amount_cents/100:.2f}", "currency_code": "USD"}
    if note:
        body["note_to_payer"] = note[:255]
    headers = {"Authorization": f"Bearer {token()}", "Prefer": "return=representation"}
    if request_id:
        headers["PayPal-Request-Id"] = request_id        # safe to retry: PayPal won't refund twice
    with _client() as c:
        r = c.post(base() + f"/v2/payments/captures/{cap_id}/refund", json=body, headers=headers)
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code in (200, 201) and j.get("status") in ("COMPLETED", "PENDING"):
        return True, j.get("id", ""), j["status"], ""
    detail = (j.get("details") or [{}])[0].get("description") or j.get("message") or r.text[:200]
    return False, "", j.get("name", f"HTTP {r.status_code}"), detail
