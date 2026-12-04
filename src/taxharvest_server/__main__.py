"""Local dev server: `python -m taxharvest_server` (binds to 127.0.0.1 only)."""

import os

import logging

import uvicorn

from .api.app import create_app

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    uvicorn.run(
        create_app(),
        host=os.environ.get("TH_HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8080")),
        access_log=False,  # our middleware logs method + path + status (no query strings, no bodies)
        server_header=False,
        # Behind a hosting proxy (Render, Cloud Run): trust X-Forwarded-For so the
        # per-IP rate limit sees the real client.
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("TH_FORWARDED_ALLOW_IPS", "*"),
    )
