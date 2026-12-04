# taxharvest-server

Stateless optimizer API for TaxHarvest India. The browser app (public repo
`tax_harvester`) reads the user's files locally and sends only an anonymous payload
(opaque position ids, lot dates, units, costs, prices, exit-load rules). This
service plans the sales and enforces the paywall. It stores nothing.

> Proprietary licence (see LICENSE). The repo is public for learning; a real paid launch
> would keep the optimizer private.

## Deploy (Render, free)

`render.yaml` is a Render Blueprint: Render → New → Blueprint → this repo. It builds the
Dockerfile, runs in Singapore, health-checks `/v1/healthz`, allows CORS from GitHub Pages
and generates `TH_DEV_ENTITLEMENT_TOKEN` (the shared unlock code until payments exist;
read it in the service's Environment tab). The free plan sleeps when idle.

## Layout

| Path | What |
|---|---|
| `rules/fy2026-27.json` | Tax-year rules: rates, ₹1.25L, cutoffs, holidays, friction defaults. Bump `rules_version` on any change |
| `src/taxharvest_server/engine/` | Pure planning engine: `rules`, `tax` (set-off), `curve` (FIFO sale curve), `optimizer` (loss pass, ₹1.25L reset, suppression), `states` (lot states), `plan` (output), `teaser` (masking) |
| `src/taxharvest_server/api/` | FastAPI app: strict schemas (no free text), body limit, CORS allow-list, rate limit, problem+json errors |
| `tests/` | Rules/tax, engine scenarios, API + privacy-by-schema, 5,000-lot performance |

## Run locally

```bash
pip install --require-hashes -r requirements.txt
PYTHONPATH=src python -m unittest discover -s tests -t .
TH_DEV_ENTITLEMENT_TOKEN=dev-secret PYTHONPATH=src python -m taxharvest_server   # http://127.0.0.1:8080/docs
```

## API (v1)

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/v1/healthz` | – | rules + engine version, whether Google sign-in is configured |
| POST | `/v1/plans/teaser` | – (rate-limited) | Rounded totals, one sample action, counts only |
| GET | `/v1/auth/google/start?origin=&handoff=` | – | Opens in a popup; redirects to Google (PKCE, state, nonce) |
| GET | `/v1/auth/google/callback` | state cookie | Verifies Google's answer, records handoff → user for 5 min |
| POST | `/v1/auth/claim` | handoff id | One-time: creates the session, returns a bearer token |
| GET | `/v1/me` | bearer | Email + this season's subscription |
| POST | `/v1/auth/logout` | bearer | Revokes the session |
| POST | `/v1/subscriptions/redeem` | bearer | Access code → active season subscription (until payments) |
| POST | `/v1/plans/full` | bearer + active subscription | Full plan. `pan_hash` required per PAN |

## Accounts and data stored

Postgres in production (SQLite locally). Tables: `users` (Google account id, email),
`sessions` (SHA-256 of the token only), `auth_handoffs` (5-minute sign-in handoffs, user id
only), `subscriptions` (season, status, source, expiry). No portfolio data. Auth is a bearer
token because the app (github.io) and API (onrender.com) are different sites, where
third-party cookies are unreliable; with a shared custom domain, switch to an HttpOnly cookie.

### Setup: Google sign-in
1. Google Cloud Console (personal account) → new project → **APIs & Services → OAuth consent
   screen**: External, app name, your email; scopes `openid`, `email`; add yourself as a test user.
2. **Credentials → Create credentials → OAuth client ID → Web application**. Authorized
   redirect URI: `https://taxharvest-api.onrender.com/v1/auth/google/callback`
   (and `http://localhost:8765/v1/auth/google/callback` for local dev).
3. Put the client ID and secret in Render as `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`.

### Setup: database
Create a free Postgres (e.g. Neon) and set its connection string as `DATABASE_URL` in Render.
Tables are created on startup.

## Environment

| Var | Default | |
|---|---|---|
| `TH_ENV` | `dev` | `prod` hides `/docs` and disables the dev entitlement |
| `TH_ALLOWED_ORIGINS` | GitHub Pages + localhost:8000 | Comma-separated CORS allow-list |
| `TH_RULES_FILE` | `rules/fy2026-27.json` | |
| `TH_MAX_BODY_BYTES` | 1000000 | |
| `TH_ENGINE_TIMEOUT_S` | 2.0 | |
| `TH_TEASER_PER_HOUR` | 20 | Per instance, per IP |
| `TH_DEV_ENTITLEMENT_TOKEN` | – | Access code redeemable for a season subscription (min 12 chars) until payments land |
| `DATABASE_URL` | `sqlite:///./taxharvest-dev.db` | Postgres required outside dev |
| `TH_PUBLIC_URL` | `http://localhost:8765` | Base URL of this API (OAuth redirect) |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | – | OAuth web client |
| `TH_SESSION_SECRET` | dev value | Signs the OAuth state cookie; ≥32 chars outside dev |
| `TH_SESSION_DAYS` | 7 | Session lifetime |
| `TH_STATIC_DIR` | – | Dev only: serve the built web app (`tax_harvester/_site`) at `/` |

## Notes

* The engine computes in binary floats and rounds to paise at the API boundary.
  Golden tests (±₹1) are the guard; moving to `Decimal` is a backlog item.
* Never log request bodies. The unhandled-error handler logs only the exception type.
