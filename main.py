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
import os
from contextlib import asynccontextmanager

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


# --------------------------------------------------------------------------- edge cache
# A news index only changes every FREENEWS_REFRESH_MINUTES, so the same JSON is served to
# every visitor thousands of times. Vercel's CDN stores a function response when it carries
# s-maxage, which turns a ~150 ms function call (or a 7 s cold start) into a ~20 ms HIT
# anywhere in the world. stale-while-revalidate keeps serving the previous copy while the
# function regenerates it, so nobody ever waits for a refresh.
_SHORT = "public, max-age=0, s-maxage=45, stale-while-revalidate=300, stale-if-error=900"
_LONG = "public, max-age=0, s-maxage=120, stale-while-revalidate=600, stale-if-error=900"


def edge_cache_policy(path: str) -> str | None:
    if path == "/" or path.startswith("/v1/feed"):
        return _LONG  # the page shell and the RSS feed: nobody mind 2 minutes
    if path.startswith(("/v1/", "/v2/", "/health")):
        return _SHORT
    return None  # /docs, /openapi.json, unknown paths: keep them dynamic


@app.middleware("http")
async def edge_cache(request, call_next):
    response = await call_next(request)
    if request.method not in ("GET", "HEAD") or response.status_code != 200:
        return response
    if response.headers.get("set-cookie"):
        return response
    # With API keys configured the answer is per caller: do not put it in a shared cache.
    policy = None if hub.settings.api_keys else edge_cache_policy(request.url.path)
    if policy:
        response.headers["Cache-Control"] = policy
    elif hub.settings.api_keys:
        response.headers["Cache-Control"] = "private, no-store"
    return response

