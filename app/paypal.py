"""PayPal Orders v2 (redirect flow: create -> customer approves on PayPal -> capture)."""
import time, httpx
from app import config

_token = {"value": None, "exp": 0}


def base():
    return "https://api-m.paypal.com" if config.PAYPAL_ENV == "live" else "https://api-m.sandbox.paypal.com"


def _client():
    return httpx.Client(timeout=30)


def token():
    if _token["value"] and time.time() < _token["exp"] - 60:
        return _token["value"]
    with _client() as c:
        r = c.post(base() + "/v1/oauth2/token", data={"grant_type": "client_credentials"},
                   auth=(config.PAYPAL_CLIENT_ID, config.PAYPAL_SECRET))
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
