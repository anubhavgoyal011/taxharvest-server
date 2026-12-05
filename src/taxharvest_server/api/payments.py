"""Razorpay payments (test mode first): orders, signature checks and the checkout page.

Flow
  1. The signed-in app calls POST /v1/checkout/orders. We price on the server
     (₹999 + 18% GST), create a Razorpay order and return a checkout URL on the API
     origin.
  2. The app opens that URL in a popup. Razorpay's checkout script runs only there,
     never on the page that holds the portfolio.
  3. On success the popup posts Razorpay's (order_id, payment_id, signature) to
     /v1/checkout/verify; we check HMAC-SHA256(order_id|payment_id, key_secret) and
     grant the season subscription. The webhook (payment.captured / order.paid,
     signed with the webhook secret) is the source of truth and does the same
     idempotently if the popup is closed early.
  4. The app polls GET /v1/me until the subscription is active.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Awaitable, Callable

import httpx

RAZORPAY_ORDERS_URL = "https://api.razorpay.com/v1/orders"

CreateOrder = Callable[[int, str, dict], Awaitable[dict]]


class PaymentError(Exception):
    pass


def price(base_paise: int, gst_bps: int) -> tuple[int, int, int]:
    gst = (base_paise * gst_bps + 5_000) // 10_000  # round half up to the paisa
    return base_paise, gst, base_paise + gst


def make_create_order(key_id: str, key_secret: str) -> CreateOrder:
    async def create_order(amount_paise: int, receipt: str, notes: dict) -> dict:
        auth = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(
                RAZORPAY_ORDERS_URL,
                headers={"Authorization": f"Basic {auth}"},
                json={"amount": amount_paise, "currency": "INR", "receipt": receipt, "notes": notes},
            )
        if r.status_code not in (200, 201):
            raise PaymentError(f"Razorpay order failed ({r.status_code})")
        return r.json()

    return create_order


def checkout_signature_ok(order_id: str, payment_id: str, signature: str, key_secret: str) -> bool:
    expected = hmac.new(key_secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def webhook_signature_ok(raw_body: bytes, signature: str | None, webhook_secret: str) -> bool:
    if not signature:
        return False
    expected = hmac.new(webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def checkout_page(*, key_id: str, rzp_order_id: str, amount_paise: int, label: str, verify_url: str, origin: str, nonce: str) -> str:
    """Popup page on the API origin that runs Razorpay Checkout."""
    cfg = json.dumps(
        {
            "key": key_id,
            "order_id": rzp_order_id,
            "amount": amount_paise,
            "currency": "INR",
            "name": "TaxHarvest India",
            "description": label,
            "theme": {"color": "#1d4ed8"},
        }
    ).replace("<", "\\u003c")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>TaxHarvest · Payment</title>
<style nonce="{nonce}">body{{font-family:system-ui,sans-serif;margin:40px;color:#1f2937}}button{{font:inherit;padding:10px 16px;border-radius:8px;border:0;background:#1d4ed8;color:#fff}}</style>
<script nonce="{nonce}" src="https://checkout.razorpay.com/v1/checkout.js"></script>
</head><body>
<h2>TaxHarvest India</h2><p id="msg">Opening secure payment…</p><button id="retry" hidden>Pay now</button>
<script nonce="{nonce}">
(function () {{
  var cfg = {cfg};
  var msg = document.getElementById("msg"), retry = document.getElementById("retry");
  function say(t) {{ msg.textContent = t; }}
  function nudge(type) {{ try {{ if (window.opener) window.opener.postMessage({{ type: type }}, {json.dumps(origin)}); }} catch (e) {{}} }}
  cfg.handler = function (r) {{
    say("Confirming your payment…");
    fetch({json.dumps(verify_url)}, {{ method: "POST", headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{ razorpay_order_id: r.razorpay_order_id, razorpay_payment_id: r.razorpay_payment_id, razorpay_signature: r.razorpay_signature }}) }})
      .then(function (res) {{ if (!res.ok) throw new Error(); say("Payment received. Your season pass is active. You can close this window."); nudge("th-paid"); setTimeout(function () {{ window.close(); }}, 1500); }})
      .catch(function () {{ say("Payment received. We're confirming it; your pass will turn on within a minute. You can close this window."); nudge("th-paid"); }});
  }};
  cfg.modal = {{ ondismiss: function () {{ say("Payment not completed. You weren't charged."); retry.hidden = false; }} }};
  function open() {{ retry.hidden = true; new Razorpay(cfg).open(); }}
  retry.addEventListener("click", open);
  if (window.Razorpay) open(); else say("Couldn't load the payment window. Check your connection and reload.");
}})();
</script></body></html>"""


CHECKOUT_CSP = (
    "default-src 'none'; "
    "script-src 'nonce-{nonce}' https://checkout.razorpay.com; "
    "style-src 'nonce-{nonce}' 'unsafe-inline' https://*.razorpay.com; "
    "img-src 'self' data: https:; "
    "connect-src 'self' https://*.razorpay.com; "
    "frame-src https://*.razorpay.com; "
    "font-src https:; base-uri 'none'; frame-ancestors 'none'; form-action https://*.razorpay.com"
)
