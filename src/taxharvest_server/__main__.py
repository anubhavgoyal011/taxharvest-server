"""Local dev server: `python -m taxharvest_server` (binds to 127.0.0.1 only)."""

import os

import uvicorn

from .api.app import create_app

if __name__ == "__main__":
    uvicorn.run(
        create_app(),
        host=os.environ.get("TH_HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8080")),
        access_log=True,  # path + status only; bodies are never logged
        server_header=False,
    )
