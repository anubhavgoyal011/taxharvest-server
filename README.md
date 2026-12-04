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
| GET | `/v1/healthz` | – | rules + engine version |
| POST | `/v1/plans/teaser` | – (rate-limited) | Rounded totals, one sample action, counts only |
| POST | `/v1/plans/full` | entitlement | Full plan. `pan_hash` required per PAN |

Entitlements are a dev stand-in (`X-Dev-Entitlement` header, dev env only) until
login (email OTP) and Razorpay land in phase 3.

## Environment

| Var | Default | |
|---|---|---|
| `TH_ENV` | `dev` | `prod` hides `/docs` and disables the dev entitlement |
| `TH_ALLOWED_ORIGINS` | GitHub Pages + localhost:8000 | Comma-separated CORS allow-list |
| `TH_RULES_FILE` | `rules/fy2026-27.json` | |
| `TH_MAX_BODY_BYTES` | 1000000 | |
| `TH_ENGINE_TIMEOUT_S` | 2.0 | |
| `TH_TEASER_PER_HOUR` | 20 | Per instance, per IP |
| `TH_DEV_ENTITLEMENT_TOKEN` | – | Shared unlock code for `/v1/plans/full` (min 12 chars) until payments land |
| `TH_STATIC_DIR` | – | Dev only: serve the built web app (`tax_harvester/_site`) at `/` |

## Notes

* The engine computes in binary floats and rounds to paise at the API boundary.
  Golden tests (±₹1) are the guard; moving to `Decimal` is a backlog item.
* Never log request bodies. The unhandled-error handler logs only the exception type.
