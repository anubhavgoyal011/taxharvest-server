"""FastAPI app: stateless planning API.

Security posture
  * Request bodies are never logged or stored (the access log records path + status only).
  * Strict schemas, a body-size cap and an engine timeout.
  * CORS allow-list; responses are `Cache-Control: no-store`.
  * /plans/full requires an entitlement (dev stand-in until login + payments land).
"""

from __future__ import annotations

import hmac
import logging
import time
from collections import defaultdict, deque

import anyio
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ..engine import ENGINE_VERSION, PlanError, build_plan, default_rules, load_rules, mask_teaser
from .schemas import PlanRequest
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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    rules = load_rules(settings.rules_file) if settings.rules_file else default_rules()
    limiter = RateLimiter(settings.teaser_per_hour_per_ip)

    app = FastAPI(
        title="TaxHarvest API",
        version=ENGINE_VERSION,
        docs_url="/docs" if settings.is_dev else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.is_dev else None,
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Requested-With", "X-Dev-Entitlement"],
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

    def require_entitlement(x_dev_entitlement: str | None = Header(default=None)) -> None:
        token = settings.dev_entitlement_token
        if token and len(token) >= 12 and x_dev_entitlement and hmac.compare_digest(token, x_dev_entitlement):
            return
        raise _Entitlement()

    @app.exception_handler(_Entitlement)
    async def _no_entitlement(_: Request, __: Exception):
        return problem(402, "ENTITLEMENT_REQUIRED", "Unlock the full plan to continue")

    @app.get("/v1/healthz")
    async def healthz():
        return {"ok": True, "rules_version": rules.rules_version, "engine_version": ENGINE_VERSION}

    @app.post("/v1/plans/teaser")
    async def teaser(req: PlanRequest, request: Request):
        ip = request.client.host if request.client else "unknown"
        if not limiter.allow(ip):
            return problem(429, "RATE_LIMITED", "Too many requests. Try again later.")
        plan = await _run(req)
        if plan is None:
            return problem(503, "ENGINE_TIMEOUT", "Portfolio too large to plan right now")
        return mask_teaser(plan, rules)

    @app.post("/v1/plans/full", dependencies=[Depends(require_entitlement)])
    async def full(req: PlanRequest):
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


class _Entitlement(Exception):
    pass
