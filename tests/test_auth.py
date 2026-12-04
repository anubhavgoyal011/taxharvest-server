import base64
import json
import secrets
import os
import time
import unittest
from urllib.parse import parse_qs, urlparse

from tests.helpers import PAN_HASH, lot, pan, payload, stock

os.environ["TH_ENV"] = "dev"

from fastapi.testclient import TestClient  # noqa: E402

from taxharvest_server.api import auth  # noqa: E402
from taxharvest_server.api.app import create_app  # noqa: E402
from taxharvest_server.api.db import sessions  # noqa: E402
from taxharvest_server.api.settings import Settings  # noqa: E402

ORIGIN = "https://anubhavgoyal011.github.io"
CLIENT_ID = "test-client.apps.googleusercontent.com"
CODE = "season-access-code-123"


def b64(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def id_token(**claims) -> str:
    base = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1234567890", "email": "Investor@Example.com",
            "email_verified": True, "exp": int(time.time()) + 600}
    base.update(claims)
    return f"{b64({'alg': 'RS256'})}.{b64(base)}.sig"


def settings(**kw):
    base = dict(database_url="sqlite://", google_client_id=CLIENT_ID, google_client_secret="secret",
                public_url="https://api.test", dev_entitlement_token=CODE)
    base.update(kw)
    return Settings(**base)


class AuthFlowTest(unittest.TestCase):
    def setUp(self):
        self.claims = {}
        self.exchanged = []

        async def fake_exchange(code, verifier, client_id, secret, redirect_uri):
            self.exchanged.append((code, verifier, redirect_uri))
            return {"id_token": id_token(nonce=self.nonce, **self.claims)}

        self.app = create_app(settings(), token_exchange=fake_exchange)
        self.client = TestClient(self.app, base_url="https://api.test")

    def start(self):
        self.handoff = secrets.token_urlsafe(32)
        r = self.client.get("/v1/auth/google/start", params={"origin": ORIGIN, "handoff": self.handoff}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        q = parse_qs(urlparse(r.headers["location"]).query)
        self.assertEqual(q["scope"], ["openid email"])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertEqual(q["redirect_uri"], ["https://api.test/v1/auth/google/callback"])
        self.nonce = q["nonce"][0]
        return q["state"][0]

    def login(self):
        state = self.start()
        r = self.client.get("/v1/auth/google/callback", params={"code": "c0de", "state": state})
        self.assertEqual(r.status_code, 200, r.text)
        msg = self.client.post("/v1/auth/claim", json={"handoff": self.handoff}).json()
        return r, msg

    def test_full_login_flow(self):
        r, msg = self.login()
        self.assertEqual(msg["status"], "ok")
        self.assertEqual(msg["email"], "investor@example.com")
        self.assertIn(f'"{ORIGIN}"', r.text)  # nudge pinned to the app origin
        self.assertNotIn(msg["token"], r.text)  # the popup page never carries the token
        self.assertIn("script-src 'nonce-", r.headers["content-security-policy"])
        self.assertEqual(self.exchanged[0][0], "c0de")
        me = self.client.get("/v1/me", headers={"Authorization": f"Bearer {msg['token']}"})
        self.assertEqual(me.json()["email"], "investor@example.com")
        self.assertIsNone(me.json()["subscription"])

    def test_tokens_are_stored_hashed(self):
        _, msg = self.login()
        with self.app.state.repo.engine.connect() as c:
            rows = c.execute(sessions.select()).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotIn(msg["token"].encode(), bytes(rows[0].token_hash))

    def test_same_google_account_is_one_user(self):
        _, a = self.login()
        _, b = self.login()
        ida = self.client.get("/v1/me", headers={"Authorization": f"Bearer {a['token']}"}).json()
        idb = self.client.get("/v1/me", headers={"Authorization": f"Bearer {b['token']}"}).json()
        self.assertEqual(ida["email"], idb["email"])

    def test_handoff_claims_once_and_pending_before(self):
        state = self.start()
        self.assertEqual(self.client.post("/v1/auth/claim", json={"handoff": self.handoff}).status_code, 202)
        self.client.get("/v1/auth/google/callback", params={"code": "c0de", "state": state})
        self.assertEqual(self.client.post("/v1/auth/claim", json={"handoff": self.handoff}).json()["status"], "ok")
        self.assertEqual(self.client.post("/v1/auth/claim", json={"handoff": self.handoff}).status_code, 202)

    def test_unknown_origin_rejected(self):
        r = self.client.get("/v1/auth/google/start", params={"origin": "https://evil.example", "handoff": "a" * 43}, follow_redirects=False)
        self.assertEqual(r.status_code, 400)

    def test_state_mismatch_rejected(self):
        self.start()
        r = self.client.get("/v1/auth/google/callback", params={"code": "c0de", "state": "forged"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("th-auth-error", r.text)
        self.assertEqual(self.exchanged, [])

    def test_callback_without_cookie_rejected(self):
        r = TestClient(self.app, base_url="https://api.test").get("/v1/auth/google/callback", params={"code": "x", "state": "y"})
        self.assertEqual(r.status_code, 400)
        self.assertNotIn("postMessage", r.text)

    def test_wrong_audience_rejected(self):
        self.claims = {"aud": "someone-else"}
        state = self.start()
        r = self.client.get("/v1/auth/google/callback", params={"code": "c0de", "state": state})
        self.assertIn("BAD_AUDIENCE", r.text)

    def test_unverified_email_rejected(self):
        self.claims = {"email_verified": False}
        state = self.start()
        r = self.client.get("/v1/auth/google/callback", params={"code": "c0de", "state": state})
        self.assertIn("EMAIL_UNVERIFIED", r.text)

    def test_tampered_state_cookie_rejected(self):
        self.start()
        self.client.cookies.set(auth.STATE_COOKIE, "abc.def", path="/v1/auth/google")
        r = self.client.get("/v1/auth/google/callback", params={"code": "c0de", "state": "x"})
        self.assertEqual(r.status_code, 400)

    def test_logout_revokes(self):
        _, msg = self.login()
        h = {"Authorization": f"Bearer {msg['token']}"}
        self.client.post("/v1/auth/logout", headers=h, content=b"", )
        self.assertEqual(self.client.get("/v1/me", headers=h).status_code, 401)


class SubscriptionTest(unittest.TestCase):
    def setUp(self):
        async def fake_exchange(code, verifier, client_id, secret, redirect_uri):
            return {"id_token": id_token(nonce=self.nonce)}

        self.client = TestClient(create_app(settings(), token_exchange=fake_exchange), base_url="https://api.test")
        handoff = secrets.token_urlsafe(32)
        r = self.client.get("/v1/auth/google/start", params={"origin": ORIGIN, "handoff": handoff}, follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        self.nonce = q["nonce"][0]
        self.client.get("/v1/auth/google/callback", params={"code": "c", "state": q["state"][0]})
        token = self.client.post("/v1/auth/claim", json={"handoff": handoff}).json()["token"]
        self.h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def full(self, headers):
        body = payload(pan(st=200_000, positions=[stock("p1", 800, lot("2026-09-01", 100, 1000))], pan_hash=PAN_HASH))
        return self.client.post("/v1/plans/full", content=json.dumps(body), headers=headers)

    def test_full_needs_sign_in(self):
        r = self.full({"Content-Type": "application/json"})
        self.assertEqual((r.status_code, r.json()["code"]), (401, "SIGN_IN_REQUIRED"))

    def test_full_needs_subscription(self):
        r = self.full(self.h)
        self.assertEqual((r.status_code, r.json()["code"]), (402, "ENTITLEMENT_REQUIRED"))

    def test_redeem_then_full(self):
        bad = self.client.post("/v1/subscriptions/redeem", content=json.dumps({"code": "wrong-code-0000"}), headers=self.h)
        self.assertEqual(bad.status_code, 403)
        ok = self.client.post("/v1/subscriptions/redeem", content=json.dumps({"code": CODE}), headers=self.h)
        self.assertEqual(ok.status_code, 200, ok.text)
        sub = ok.json()["subscription"]
        self.assertEqual((sub["status"], sub["source"]), ("active", "code"))
        self.assertTrue(sub["expires_at"].startswith("2027-03-31"))
        self.assertEqual(self.full(self.h).status_code, 200)

    def test_redeem_is_rate_limited(self):
        codes = [self.client.post("/v1/subscriptions/redeem", content=json.dumps({"code": "wrong-code-0000"}), headers=self.h).status_code for _ in range(11)]
        self.assertEqual(codes[-1], 429)


class ProdConfigTest(unittest.TestCase):
    def test_prod_without_database_keeps_teaser_but_turns_accounts_off(self):
        c = TestClient(create_app(Settings(env="prod", database_url=None)))
        self.assertFalse(c.get("/v1/healthz").json()["auth"])
        self.assertEqual(c.get("/v1/me", headers={"Authorization": "Bearer x"}).json()["code"], "ACCOUNTS_NOT_CONFIGURED")
        body = payload(pan(st=200_000, positions=[stock("p1", 800, lot("2026-09-01", 100, 1000))]))
        self.assertEqual(c.post("/v1/plans/teaser", json=body).status_code, 200)

    def test_prod_refuses_weak_config(self):
        with self.assertRaises(RuntimeError):
            create_app(Settings(env="prod", database_url="sqlite://"))
        with self.assertRaises(RuntimeError):
            create_app(Settings(env="prod", database_url="postgresql://x/y", session_secret="short"))

    def test_auth_not_configured(self):
        c = TestClient(create_app(Settings(database_url="sqlite://")))
        r = c.get("/v1/auth/google/start", params={"origin": ORIGIN, "handoff": "a" * 43}, follow_redirects=False)
        self.assertEqual(r.status_code, 503)


if __name__ == "__main__":
    unittest.main()
