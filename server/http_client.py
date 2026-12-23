"""Process-wide shared `httpx.AsyncClient` used by the travel/agent routers (opened/closed by the app lifespan)."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx

_shared_client: httpx.AsyncClient | None = None


def open_shared_client() -> httpx.AsyncClient:
    """Create the shared connection pool (called once from the FastAPI lifespan)."""
    global _shared_client
    _shared_client = httpx.AsyncClient(
        timeout=8,
        trust_env=False,
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
    )
    return _shared_client


async def close_shared_client() -> None:
    global _shared_client
    client, _shared_client = _shared_client, None
    if client is not None:
        await client.aclose()


@asynccontextmanager
async def get_http_client():
    """Yield the shared client, or a short-lived one when the app lifespan is not running (tests/CLI)."""
    if _shared_client is not None:
        yield _shared_client
        return
    async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
        yield client
