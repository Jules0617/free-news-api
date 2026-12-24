"""Vercel entrypoint: run the FreeNews API as a Python Vercel Function (ASGI).

Vercel's Python runtime loads the top-level ``app`` name from this file and routes every
request to the FastAPI application, so ``/v1/trending``, ``/v2/top-headlines``, ``/health``
... all work exactly like ``uvicorn freenews.api:app`` — no adapter code.

Difference from the Docker/Render deploy: a Vercel Function is a short-lived instance, so
the in-memory index starts empty on every cold start. Two things fix that:

* ``FREENEWS_SNAPSHOT=/tmp/...`` — /tmp is the only writable directory in a function, so a
  warm instance keeps its index between invocations (same trick as render.yaml).
* the lifespan wrapper below blocks until the feed poller has completed its first pass,
  instead of answering the first request with 0 stories.

Local check:  ``vercel dev``  or  ``uvicorn main:app``
"""

import asyncio
from contextlib import asynccontextmanager

import os

# Only /tmp is writable inside a Vercel Function.
os.environ.setdefault("FREENEWS_SNAPSHOT", "/tmp/freenews-snapshot.json")

from freenews.api import create_app  # noqa: E402
from freenews.config import Settings  # noqa: E402
from freenews.core import NewsHub  # noqa: E402

# One hub per instance: created at import time (cold start), then refreshed by the
# background poller every FREENEWS_REFRESH_MINUTES while the instance stays warm.
hub = NewsHub(Settings.from_env())

app = create_app(hub=hub)
app.state.hub = hub  # already set by the lifespan, but a runtime may skip it

_inner_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _vercel_lifespan(fastapi_app):
    async with _inner_lifespan(fastapi_app):
        # Wait for the poller's first pass so the very first request is not empty.
        # Generous ceiling: maxDuration in vercel.json is 60s.
        for _ in range(80):
            if hub.last_refresh:
                break
            await asyncio.sleep(0.5)
        yield


app.router.lifespan_context = _vercel_lifespan
