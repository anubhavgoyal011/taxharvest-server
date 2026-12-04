"""Sign in with Google (OAuth 2.0 authorization code + PKCE, server side).

Flow (no Google JavaScript on our pages):
  1. The app makes a random one-time `handoff` id and opens a popup to
     GET /v1/auth/google/start?origin=<app origin>&handoff=<id>.
  2. We set a short-lived, HMAC-signed cookie (state, PKCE verifier, nonce, origin,
     handoff) on the API origin and redirect to Google.
  3. Google redirects to /v1/auth/google/callback. We check the cookie and state,
     exchange the code server-to-server (with the client secret), check the ID
     token's audience, issuer, expiry, nonce and verified email, create the user
     and record "handoff -> user" for 5 minutes.
  4. The app polls POST /v1/auth/claim {handoff}; the first claim creates the
     session and returns the token. Polling (not window.opener) is used because
     Google's sign-in pages set Cross-Origin-Opener-Policy, which can cut the
     popup off from the opener.

The ID token comes straight from Google's token endpoint over TLS, so TLS
authenticates the issuer (OpenID Connect Core 3.1.3.7) and no JWT signature
library is needed. Claims are still validated.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from typing import Awaitable, Callable

import httpx

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
STATE_COOKIE = "th_oauth"
STATE_TTL_S = 600


class AuthError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@dataclass(frozen=True)
class OAuthState:
    state: str
    verifier: str
    nonce: str
    origin: str
    handoff: str
    issued: int


def new_state(origin: str, handoff: str) -> OAuthState:
    return OAuthState(
        secrets.token_urlsafe(24), secrets.token_urlsafe(48), secrets.token_urlsafe(24), origin, handoff, int(time.time())
    )


def sign_state(st: OAuthState, secret: str) -> str:
    body = _b64(json.dumps(st.__dict__, separators=(",", ":")).encode())
    mac = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{mac}"


def read_state(cookie: str | None, secret: str) -> OAuthState:
    if not cookie or "." not in cookie:
        raise AuthError("STATE_MISSING", "Sign-in expired. Please try again.")
    body, mac = cookie.rsplit(".", 1)
    expected = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(mac, expected):
        raise AuthError("STATE_INVALID", "Sign-in couldn't be verified. Please try again.")
    st = OAuthState(**json.loads(_unb64(body)))
    if time.time() - st.issued > STATE_TTL_S:
        raise AuthError("STATE_EXPIRED", "Sign-in expired. Please try again.")
    return st


def auth_url(st: OAuthState, client_id: str, redirect_uri: str) -> str:
    challenge = _b64(hashlib.sha256(st.verifier.encode()).digest())
    q = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email",  # nothing more: we only need a stable id and an email
        "state": st.state,
        "nonce": st.nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
        "access_type": "online",
    }
    return f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(q)}"


TokenExchange = Callable[[str, str, str, str, str], Awaitable[dict]]


async def google_exchange(code: str, verifier: str, client_id: str, client_secret: str, redirect_uri: str) -> dict:
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "code_verifier": verifier,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    if r.status_code != 200:
        raise AuthError("EXCHANGE_FAILED", "Google sign-in failed. Please try again.")
    return r.json()


@dataclass(frozen=True)
class GoogleIdentity:
    sub: str
    email: str


def identity_from_tokens(tokens: dict, client_id: str, nonce: str) -> GoogleIdentity:
    try:
        claims = json.loads(_unb64(tokens["id_token"].split(".")[1]))
    except (KeyError, IndexError, ValueError):
        raise AuthError("BAD_TOKEN", "Google sign-in returned an unexpected response.") from None
    aud = claims.get("aud")
    if (aud if isinstance(aud, str) else None) != client_id:
        raise AuthError("BAD_AUDIENCE", "Google sign-in was for a different app.")
    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise AuthError("BAD_ISSUER", "Google sign-in returned an unexpected issuer.")
    if int(claims.get("exp", 0)) <= time.time():
        raise AuthError("EXPIRED", "Google sign-in expired. Please try again.")
    if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
        raise AuthError("BAD_NONCE", "Sign-in couldn't be verified. Please try again.")
    if not claims.get("email") or claims.get("email_verified") is not True:
        raise AuthError("EMAIL_UNVERIFIED", "Your Google account email isn't verified.")
    return GoogleIdentity(str(claims["sub"]), str(claims["email"]).lower())


def popup_page(origin: str, message: dict, text: str, csp_nonce: str) -> str:
    """Tiny page shown in the popup. It nudges the opener (if still connected) with a
    token-free message pinned to `origin`, then closes. The app's polling does the rest."""
    payload = json.dumps(message).replace("<", "\\u003c")
    target = json.dumps(origin)
    safe = text.replace("&", "&amp;").replace("<", "&lt;")
    return (
        "<!doctype html><meta charset=utf-8><title>TaxHarvest sign-in</title>"
        f"<p style=\"font-family:system-ui\">{safe}</p>"
        f"<script nonce=\"{csp_nonce}\">"
        f"try {{ if (window.opener) window.opener.postMessage({payload}, {target}); }} catch (e) {{}}"
        "setTimeout(function () { window.close(); }, 600);"
        "</script>"
    )
