"""Entry point for the托管平台 side of the house.

Orkestr runs ``uvicorn app.main:app`` straight from the Dockerfile. The
Pterodactyl Python egg instead runs ``python /home/container/<PY_FILE>``, so
this shim exists only to hand the same app a port and start it. Nothing here is
specific to WispByte; BREEZEBLUE_SEED_ACCOUNTS stays unset on those boxes, so
they never pick up the BreezeBlue accounts and only ever serve the platforms
they were given.
"""
from __future__ import annotations

import os

import uvicorn

from app.main import app

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("SERVER_PORT", "8001")))
