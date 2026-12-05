import hashlib
import hmac
import json
import os
import secrets
import unittest
from urllib.parse import parse_qs, urlparse

from tests.test_auth import CLIENT_ID, ORIGIN, id_token, settings

os.environ["TH_ENV"] = "dev"

from fastapi.testclient import TestClient  # noqa: E402

from taxharvest_server.api import payments  # noqa: E402
from taxharvest_server.api.app import create_app  # noqa: E402

KEY_SECRET = "rzp_test_secret_value"
WEBHOOK_SECRET = "whsec_test_value"


def sign(order_id, payment_id):
    return hmac.new(KEY_SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


class PaymentsTest(unittest.TestCase):
    def setUp(self):
        self.created = []

        async def fake_exchange(code, verifier, client_id, secret, redirect_uri):
            return {"id_token": id_token(nonce=self.nonce)}

        async def fake_create_order(amount, receipt, notes):
            oid = f"order_Test{len(self.created) + 1:06d}"
            self.created.append((amount, receipt, notes, oid))
            return {"id": oid, "amount": amount, "currency": "INR"}

        s = settings(razorpay_key_id="rzp_test_key", razorpay_key_secret=KEY_SECRET, razorpay_webhook_secret=WEBHOOK_SECRET)
        self.client = TestClient(create_app(s, token_exchange=fake_exchange, create_order=fake_create_order), base_url="https://api.test")
        handoff = secrets.token_urlsafe(32)
        r = self.client.get("/v1/auth/google/start", params={"origin": ORIGIN, "handoff": handoff}, follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        self.nonce = q["nonce"][0]
        self.client.get("/v1/auth/google/callback", params={"code": "c", "state": q["state"][0]})
        token = self.client.post("/v1/auth/claim", json={"handoff": handoff}).json()["token"]
        self.h = {"Authorization": f"Bearer {token}"}

    def me(self):
        return self.client.get("/v1/me", headers=self.h).json()

    def order(self):
        r = self.client.post("/v1/checkout/orders", headers=self.h, content=b"")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_price_is_server_side_with_gst(self):
        self.assertEqual(payments.price(99900, 1800), (99900, 17982, 117882))
        o = self.order()
        self.assertEqual((o["amount_paise"], o["gst_paise"]), (117882, 17982))
        self.assertEqual(self.created[0][0], 117882)
        self.assertEqual(self.me()["price"]["total_paise"], 117882)

    def test_order_is_reused_while_unpaid(self):
        a, b = self.order(), self.order()
        self.assertEqual(a["order_id"], b["order_id"])
        self.assertEqual(len(self.created), 1)

    def test_orders_need_sign_in(self):
        self.assertEqual(self.client.post("/v1/checkout/orders", content=b"").status_code, 401)

    def test_checkout_page_runs_razorpay_only_there(self):
        o = self.order()
        r = self.client.get(urlparse(o["checkout_url"]).path, params={"origin": ORIGIN})
        self.assertEqual(r.status_code, 200)
        self.assertIn("checkout.razorpay.com/v1/checkout.js", r.text)
        self.assertIn('"order_id": "order_Test000001"', r.text)
        self.assertIn("script-src 'nonce-", r.headers["content-security-policy"])
        self.assertNotIn(KEY_SECRET, r.text)

    def test_verify_grants_pass(self):
        o = self.order()
        rzp = self.created[0][3]
        bad = self.client.post("/v1/checkout/verify", json={"razorpay_order_id": rzp, "razorpay_payment_id": "pay_Abc123456", "razorpay_signature": "0" * 64})
        self.assertEqual(bad.status_code, 400)
        self.assertIsNone(self.me()["subscription"])
        ok = self.client.post("/v1/checkout/verify", json={"razorpay_order_id": rzp, "razorpay_payment_id": "pay_Abc123456", "razorpay_signature": sign(rzp, "pay_Abc123456")})
        self.assertEqual(ok.status_code, 200, ok.text)
        sub = self.me()["subscription"]
        self.assertEqual((sub["status"], sub["source"]), ("active", "razorpay"))
        # Paid: no new order, checkout page says already paid.
        self.assertEqual(self.client.post("/v1/checkout/orders", headers=self.h, content=b"").status_code, 409)
        self.assertIn("already paid", self.client.get(urlparse(o["checkout_url"]).path).text)

    def webhook(self, body: dict, event_id="evt_1", secret=WEBHOOK_SECRET):
        raw = json.dumps(body).encode()
        sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post("/v1/webhooks/razorpay", content=raw, headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": event_id})

    def captured(self, rzp, amount=117882):
        return {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_Web123456", "order_id": rzp, "amount": amount, "currency": "INR"}}}}

    def test_webhook_grants_pass_once(self):
        self.order()
        rzp = self.created[0][3]
        self.assertEqual(self.webhook(self.captured(rzp)).status_code, 200)
        self.assertEqual(self.me()["subscription"]["source"], "razorpay")
        self.assertTrue(self.webhook(self.captured(rzp)).json()["duplicate"])

    def test_webhook_rejects_bad_signature_and_wrong_amount(self):
        self.order()
        rzp = self.created[0][3]
        self.assertEqual(self.webhook(self.captured(rzp), secret="nope").status_code, 400)
        self.webhook(self.captured(rzp, amount=100), event_id="evt_2")
        self.assertIsNone(self.me()["subscription"])

    def test_payments_not_configured(self):
        c = TestClient(create_app(settings()))
        self.assertFalse(c.get("/v1/healthz").json()["payments"])


if __name__ == "__main__":
    unittest.main()
