"""GOAT Trade AI - FastAPI application and background workers."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import ai, auth, config, market, research, trading
from .config import settings
from .db import SessionLocal, init_db
from .services import events

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("goat")


def _with_db(fn):
    def run():
        db = SessionLocal()
        try:
            return fn(db)
        finally:
            db.close()
    return run


async def _loop(name: str, interval: float, fn, initial_delay: float = 0.0) -> None:
    await asyncio.sleep(initial_delay)
    while True:
        t0 = time.time()
        try:
            await asyncio.to_thread(fn)
        except Exception:
            log.exception("background task %s failed", name)
        await asyncio.sleep(max(interval - (time.time() - t0), 0.2))


def _tick() -> None:
    from .marketdata.base import DataUnavailable
    from .marketdata.real import get_provider

    p = get_provider()
    if hasattr(p, "tick"):
        p.tick()
    quotes = {}
    if not getattr(p, "simulated", False):
        # Real feeds: only broadcast what the WebSocket stream already delivered - never poll REST every
        # second (that would exhaust the broker's API rate limit).
        events.publish(None, "quotes", {q.symbol: q.to_dict() for q in p.cached_quotes()})
        return
    for s in p.symbols()[:40]:
        try:
            quotes[s] = p.get_quote(s).to_dict()
        except DataUnavailable:
            continue
    events.publish(None, "quotes", quotes)


def _manage(db) -> None:
    from .execution.engine import manage_paper_positions

    manage_paper_positions(db)


def _expire(db) -> None:
    from .approvals.service import expire_stale

    for p in expire_stale(db):
        events.publish(p.user_id, "proposal", {"id": p.id, "status": "expired"})


def _reconcile(db) -> None:
    from .execution.engine import reconcile

    reconcile(db)


def _scan(db) -> None:
    from .signals.scanner import run_scan

    run_scan(db)


def _calendar(db) -> None:
    from .news.service import sync_finnhub_calendar

    if settings.finnhub_api_key:
        sync_finnhub_calendar(db)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    events.bind_loop(asyncio.get_running_loop())
    tasks = [
        asyncio.create_task(_loop("tick", 1.0, _tick)),
        asyncio.create_task(_loop("positions", 2.0, _with_db(_manage))),
        asyncio.create_task(_loop("expiry", 5.0, _with_db(_expire))),
        asyncio.create_task(_loop("reconcile", 15.0, _with_db(_reconcile))),
        asyncio.create_task(_loop("calendar", 3600.0, _with_db(_calendar))),
    ]
    if settings.scanner_enabled:
        tasks.append(asyncio.create_task(_loop("scanner", settings.scanner_interval_s, _with_db(_scan), initial_delay=5)))
    from .marketdata.real import get_provider, refresh_provider

    if settings.env != "test":  # tests install their own provider
        _with_db(refresh_provider)()
    prov = get_provider()
    log.info("GOAT Trade AI started - data provider: %s", prov.name)
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="GOAT Trade AI", version="1.0.0", lifespan=lifespan,
              docs_url="/api/docs" if settings.env != "production" else None, openapi_url="/api/openapi.json")
for r in (auth.router, trading.router, market.router, config.router, research.router, ai.router):
    app.include_router(r)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.exception("unhandled error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal error - no order was placed by this request"})


@app.get("/api/health")
def health():
    return {"ok": True}
