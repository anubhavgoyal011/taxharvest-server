"""FastAPI app: stateless planning API.

Security posture
  * Request bodies are never logged or stored (the access log records path + status only).
  * Strict schemas, a body-size cap and an engine timeout.
  * CORS allow-list; responses are `Cache-Control: no-store`.
  * /plans/full requires an entitlement (dev stand-in until login + payments land).
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from collections import defaultdict, deque

import secrets
import uuid
from datetime import datetime, timezone, timedelta

import anyio
from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ..engine import ENGINE_VERSION, PlanError, build_plan, default_rules, load_rules, mask_teaser
from . import auth, payments
from .db import Repo, User, make_engine
from .schemas import ClaimRequest, PlanRequest, RedeemRequest, VerifyPaymentRequest
from .settings import Settings

log = logging.getLogger("taxharvest")


def problem(status: int, code: str, title: str, detail: str | None = None, errors: list | None = None) -> JSONResponse:
    body: dict = {"type": f"https://taxharvest.app/errors/{code.lower()}", "title": title, "status": status, "code": code}
    if detail:
        body["detail"] = detail
    if errors:
        body["errors"] = errors
    return JSONResponse(body, status_code=status, media_type="application/problem+json")


class BodyLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, max_bytes: int):
        super().__init__(app)
        self.max_bytes = max_bytes

    async def dispatch(self, request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            declared = request.headers.get("content-length")
            if declared is None or not declared.isdigit():
                return problem(411, "LENGTH_REQUIRED", "Content-Length required")
            if int(declared) > self.max_bytes:
                return problem(413, "BODY_TOO_LARGE", "Request body too large")
        return await call_next(request)


class AccessLogMiddleware(BaseHTTPMiddleware):
    """Method, path (never the query string: OAuth codes live there) and status."""

    async def dispatch(self, request: Request, call_next):
        resp = await call_next(request)
        log.info("%s %s %s", request.method, request.url.path, resp.status_code)
        return resp


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cross-Origin-Resource-Policy"] = "same-site"
        return resp


class RateLimiter:
    """Per-instance sliding window. The edge (Cloudflare) does the real limiting."""

    def __init__(self, per_hour: int):
        self.per_hour = per_hour
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= self.per_hour:
            return False
        q.append(now)
        return True


IST = timezone(timedelta(hours=5, minutes=30))


def create_app(
    settings: Settings | None = None,
    token_exchange: auth.TokenExchange | None = None,
    create_order: payments.CreateOrder | None = None,
) -> FastAPI:
    settings = settings or Settings()
    settings.check()
    rules = load_rules(settings.rules_file) if settings.rules_file else default_rules()
    limiter = RateLimiter(settings.teaser_per_hour_per_ip)
    redeem_limiter = RateLimiter(settings.redeem_per_hour_per_ip)
    claim_limiter = RateLimiter(600)  # the app polls every ~1.5 s while the popup is open
    repo = Repo(make_engine(settings.database_url)) if settings.database_url else None
    if repo is None:
        log.warning("DATABASE_URL not set: accounts are off (sign-in and full plans return 503)")
    exchange = token_exchange or auth.google_exchange
    rzp_create = create_order or (
        payments.make_create_order(settings.razorpay_key_id, settings.razorpay_key_secret) if settings.payments_configured else None
    )
    base_paise, gst_paise, total_paise = payments.price(settings.price_paise, settings.gst_bps)
    season = "FY" + rules.fy_start.strftime("%Y") + "-" + rules.fy_end.strftime("%y")
    season_ends = datetime.combine(rules.fy_end, datetime.max.time(), IST).astimezone(timezone.utc)

    app = FastAPI(
        title="TaxHarvest API",
        version=ENGINE_VERSION,
        docs_url="/docs" if settings.is_dev else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.is_dev else None,
    )
    app.state.repo = repo
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_credentials=False,  # auth is a bearer token, not a cookie
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Requested-With", "Authorization"],
        max_age=600,
    )

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        # Echo only locations and messages, never the submitted values.
        errs = [{"loc": [str(x) for x in e.get("loc", [])], "msg": e.get("msg", "")} for e in exc.errors()[:20]]
        return problem(422, "INVALID_PAYLOAD", "Payload failed validation", errors=errs)

    @app.exception_handler(PlanError)
    async def _plan_error(_: Request, exc: PlanError):
        status = 409 if exc.code == "RULES_VERSION_MISMATCH" else 422
        return problem(status, exc.code, "Can't build a plan", exc.detail)

    @app.exception_handler(_Problem)
    async def _problem(_: Request, exc: "_Problem"):
        return problem(exc.status, exc.code, exc.title)

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception):
        log.error("unhandled error: %s", type(exc).__name__)  # no message: it may contain input
        return problem(500, "INTERNAL", "Something went wrong")

    async def _run(req: PlanRequest):
        engine_input = req.to_engine(rules.mf_redeem, rules.mf_rebuy_stamp)
        try:
            with anyio.fail_after(settings.engine_timeout_s):
                return await anyio.to_thread.run_sync(build_plan, engine_input, rules, abandon_on_cancel=True)
        except TimeoutError:
            return None

    # ---- accounts ----------------------------------------------------------

    def bearer(authorization: str | None) -> str | None:
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
            return token or None
        return None

    def need_repo() -> Repo:
        if repo is None:
            raise _Problem(503, "ACCOUNTS_NOT_CONFIGURED", "Accounts aren't set up on this server yet")
        return repo

    def current_user(authorization: str | None = Header(default=None)) -> User:
        need_repo()
        token = bearer(authorization)
        user = repo.user_for_token(token) if token else None
        if user is None:
            raise _Problem(401, "SIGN_IN_REQUIRED", "Sign in to continue")
        return user

    def me_view(user: User) -> dict:
        sub = repo.subscription(user.id, season)
        return {
            "email": user.email,
            "season": season,
            "price": {"base_paise": base_paise, "gst_paise": gst_paise, "total_paise": total_paise, "payments": rzp_create is not None},
            "subscription": None
            if sub is None
            else {"status": sub.status if sub.active() else "expired", "source": sub.source, "expires_at": sub.expires_at.isoformat()},
        }

    def require_subscription(user: User = Depends(current_user)) -> User:
        sub = repo.subscription(user.id, season)
        if sub is None or not sub.active():
            raise _Problem(402, "ENTITLEMENT_REQUIRED", "Unlock the full plan to continue")
        return user

    def _popup(origin: str, message: dict, text: str, status: int = 200) -> HTMLResponse:
        nonce = secrets.token_urlsafe(16)
        resp = HTMLResponse(auth.popup_page(origin, message, text, nonce), status_code=status)
        resp.headers["Content-Security-Policy"] = f"default-src 'none'; script-src 'nonce-{nonce}'; base-uri 'none'; frame-ancestors 'none'"
        resp.delete_cookie(auth.STATE_COOKIE, path="/v1/auth/google")
        return resp

    @app.get("/v1/auth/google/start")
    async def google_start(
        origin: str = Query(..., max_length=200),
        handoff: str = Query(..., pattern=r"^[A-Za-z0-9_-]{43}$"),
    ):
        if origin not in settings.allowed_origins:
            raise _Problem(400, "ORIGIN_NOT_ALLOWED", "Unknown app origin")
        if not settings.google_configured:
            raise _Problem(503, "AUTH_NOT_CONFIGURED", "Google sign-in isn't set up on this server yet")
        need_repo()
        st = auth.new_state(origin, handoff)
        resp = RedirectResponse(auth.auth_url(st, settings.google_client_id, settings.oauth_redirect_uri), status_code=302)
        resp.set_cookie(
            auth.STATE_COOKIE,
            auth.sign_state(st, settings.session_secret),
            max_age=auth.STATE_TTL_S,
            path="/v1/auth/google",
            httponly=True,
            secure=not settings.is_dev,
            samesite="lax",  # sent on Google's top-level redirect back to us
        )
        return resp

    @app.get("/v1/auth/google/callback")
    async def google_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None):
        try:
            st = auth.read_state(request.cookies.get(auth.STATE_COOKIE), settings.session_secret)
        except auth.AuthError as e:
            # No trusted origin to post to: show a plain message.
            return HTMLResponse(f"<!doctype html><p>{e.message}</p>", status_code=400)
        try:
            if error or not code:
                raise auth.AuthError("CANCELLED", "Sign-in was cancelled.")
            if not state or not secrets.compare_digest(state, st.state):
                raise auth.AuthError("STATE_MISMATCH", "Sign-in couldn't be verified. Please try again.")
            tokens = await exchange(code, st.verifier, settings.google_client_id, settings.google_client_secret, settings.oauth_redirect_uri)
            ident = auth.identity_from_tokens(tokens, settings.google_client_id, st.nonce)
        except auth.AuthError as e:
            return _popup(st.origin, {"type": "th-auth-error", "code": e.code, "message": e.message}, e.message, status=400)
        user = await anyio.to_thread.run_sync(repo.upsert_google_user, ident.sub, ident.email)
        await anyio.to_thread.run_sync(repo.put_handoff, st.handoff, user.id)
        return _popup(st.origin, {"type": "th-auth-ready"}, "Signed in. You can close this window.")

    @app.post("/v1/auth/claim")
    def claim(req: ClaimRequest, request: Request):
        ip = request.client.host if request.client else "unknown"
        if not claim_limiter.allow(ip):
            raise _Problem(429, "RATE_LIMITED", "Too many tries. Try again later.")
        user = need_repo().claim_handoff(req.handoff)
        if user is None:
            return JSONResponse({"status": "pending"}, status_code=202)
        token, expires = repo.create_session(user.id, settings.session_days)
        return {"status": "ok", "token": token, "expires_at": expires.isoformat(), **me_view(user)}

    @app.get("/v1/me")
    def me(user: User = Depends(current_user)):
        return me_view(user)

    @app.post("/v1/auth/logout")
    def logout(authorization: str | None = Header(default=None)):
        token = bearer(authorization)
        if token and repo is not None:
            repo.revoke_session(token)
        return {"ok": True}

    @app.post("/v1/subscriptions/redeem")
    def redeem(req: RedeemRequest, request: Request, user: User = Depends(current_user)):
        ip = request.client.host if request.client else "unknown"
        if not redeem_limiter.allow(ip):
            raise _Problem(429, "RATE_LIMITED", "Too many tries. Try again later.")
        code = settings.dev_entitlement_token
        if not code or len(code) < 12 or not hmac.compare_digest(code, req.code):
            raise _Problem(403, "BAD_CODE", "That access code isn't valid")
        repo.grant_subscription(user.id, season, "code", season_ends)
        return me_view(user)

    # ---- payments ----------------------------------------------------------

    def grant_paid(rzp_order_id: str, payment_id: str) -> bool:
        order = need_repo().mark_paid(rzp_order_id, payment_id)
        if order is None:
            return False
        repo.grant_subscription(order.user_id, order.season, "razorpay", season_ends)
        return True

    @app.post("/v1/checkout/orders")
    async def checkout_order(user: User = Depends(current_user)):
        if rzp_create is None:
            raise _Problem(503, "PAYMENTS_NOT_CONFIGURED", "Payments aren't set up on this server yet")
        sub = repo.subscription(user.id, season)
        if sub is not None and sub.active():
            raise _Problem(409, "ALREADY_SUBSCRIBED", "Your season pass is already active")
        order = await anyio.to_thread.run_sync(repo.open_order, user.id, season, total_paise)
        if order is None:
            our_id = str(uuid.uuid4())
            try:
                rzp = await rzp_create(total_paise, our_id, {"season": season, "order": our_id})
            except payments.PaymentError:
                raise _Problem(502, "PAYMENT_PROVIDER_ERROR", "Couldn't start the payment. Please try again.") from None
            order = await anyio.to_thread.run_sync(repo.add_order, our_id, user.id, season, rzp["id"], base_paise, gst_paise, total_paise)
        return {
            "order_id": order.id,
            "checkout_url": f"{settings.public_url.rstrip('/')}/v1/checkout/pay/{order.id}",
            "amount_paise": total_paise,
            "base_paise": base_paise,
            "gst_paise": gst_paise,
        }

    @app.get("/v1/checkout/pay/{order_id}")
    def checkout_pay(order_id: str, origin: str | None = Query(default=None, max_length=200)):
        try:
            uuid.UUID(order_id)
        except ValueError:
            raise _Problem(404, "ORDER_NOT_FOUND", "Unknown order") from None
        order = need_repo().get_order(order_id)
        if order is None or rzp_create is None:
            raise _Problem(404, "ORDER_NOT_FOUND", "Unknown order")
        if order.status == "paid":
            return HTMLResponse("<!doctype html><p style='font-family:system-ui'>This order is already paid. You can close this window.</p>")
        app_origin = origin if origin in settings.allowed_origins else settings.allowed_origins[0]
        nonce = secrets.token_urlsafe(16)
        page = payments.checkout_page(
            key_id=settings.razorpay_key_id or "rzp_test_dummy",
            rzp_order_id=order.razorpay_order_id,
            amount_paise=order.total_paise,
            label=f"{rules.fy_label} season pass (incl. GST)",
            verify_url=f"{settings.public_url.rstrip('/')}/v1/checkout/verify",
            origin=app_origin,
            nonce=nonce,
        )
        resp = HTMLResponse(page)
        resp.headers["Content-Security-Policy"] = payments.CHECKOUT_CSP.format(nonce=nonce)
        return resp

    @app.post("/v1/checkout/verify")
    def checkout_verify(req: VerifyPaymentRequest):
        # No bearer token here: the popup runs on the API origin. Razorpay's signature
        # proves the payment belongs to this order, and the order belongs to a user.
        if not settings.razorpay_key_secret or not payments.checkout_signature_ok(
            req.razorpay_order_id, req.razorpay_payment_id, req.razorpay_signature, settings.razorpay_key_secret
        ):
            raise _Problem(400, "BAD_SIGNATURE", "Payment couldn't be verified")
        if not grant_paid(req.razorpay_order_id, req.razorpay_payment_id):
            raise _Problem(404, "ORDER_NOT_FOUND", "Unknown order")
        return {"ok": True}

    @app.post("/v1/webhooks/razorpay")
    async def razorpay_webhook(request: Request):
        raw = await request.body()
        secret = settings.razorpay_webhook_secret
        if not secret or not payments.webhook_signature_ok(raw, request.headers.get("x-razorpay-signature"), secret):
            raise _Problem(400, "BAD_SIGNATURE", "Invalid webhook signature")
        event_id = request.headers.get("x-razorpay-event-id", "")
        try:
            event = json.loads(raw)
        except ValueError:
            raise _Problem(400, "BAD_JSON", "Invalid JSON") from None
        if event_id and not await anyio.to_thread.run_sync(need_repo().first_time_event, event_id[:64]):
            return {"ok": True, "duplicate": True}
        if event.get("event") in ("payment.captured", "order.paid"):
            pay = ((event.get("payload") or {}).get("payment") or {}).get("entity") or {}
            rzp_order_id, payment_id = pay.get("order_id"), pay.get("id")
            order = repo.order_by_razorpay_id(rzp_order_id) if rzp_order_id else None
            if order and pay.get("amount") == order.total_paise and pay.get("currency") == "INR" and payment_id:
                await anyio.to_thread.run_sync(grant_paid, rzp_order_id, payment_id)
            else:
                log.warning("webhook: unmatched order or amount")
        return {"ok": True}

    # ---- planning ----------------------------------------------------------

    @app.get("/v1/healthz")
    async def healthz():
        return {
            "ok": True,
            "rules_version": rules.rules_version,
            "engine_version": ENGINE_VERSION,
            "auth": settings.google_configured and repo is not None,
            "payments": rzp_create is not None and repo is not None,
        }

    @app.post("/v1/plans/teaser")
    async def teaser(req: PlanRequest, request: Request):
        ip = request.client.host if request.client else "unknown"
        if not limiter.allow(ip):
            return problem(429, "RATE_LIMITED", "Too many requests. Try again later.")
        plan = await _run(req)
        if plan is None:
            return problem(503, "ENGINE_TIMEOUT", "Portfolio too large to plan right now")
        return mask_teaser(plan, rules)

    @app.post("/v1/plans/full")
    async def full(req: PlanRequest, _: User = Depends(require_subscription)):
        if any(p.pan_hash is None for p in req.pans):
            return problem(422, "PAN_HASH_REQUIRED", "pan_hash is required for every PAN")
        plan = await _run(req)
        if plan is None:
            return problem(503, "ENGINE_TIMEOUT", "Portfolio too large to plan right now")
        return plan

    if settings.is_dev and settings.static_dir:
        # Dev only: serve the built web app (tax_harvester/_site) on the same origin,
        # so the browser needs no CORS and the preview works through one port.
        from starlette.staticfiles import StaticFiles

        app.mount("/", StaticFiles(directory=settings.static_dir, html=True), name="site")

    return app


class _Problem(Exception):
    def __init__(self, status: int, code: str, title: str):
        super().__init__(title)
        self.status, self.code, self.title = status, code, title
