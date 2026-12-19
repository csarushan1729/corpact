"""Production entry point: `uvicorn corpact.asgi:app --host 0.0.0.0 --port $PORT`.

The database path comes from CORPACT_DB (default ./corpact.db). If the file is new or
empty, the demo book is seeded automatically, so a host with an ephemeral disk
(e.g. Render's free tier) simply starts again from day one after a restart.
"""
import os

from .api import create_app

app = create_app(os.environ.get("CORPACT_DB", "corpact.db"), mode=os.environ.get("CORPACT_MODE", "demo"))
