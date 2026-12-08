import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import __version__, observability
from app.config import settings
from app.db import get_db, init_db
from app.evaluator import default_notifier, evaluation_loop
from app.routers import alerts, chaos, health, metrics, sites, uptime

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    init_db()
    task: asyncio.Task | None = None
    if os.getenv("EVALUATOR_ENABLED", "true").lower() != "false":
        task = asyncio.create_task(evaluation_loop())
    yield
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    # Alerts raised just before shutdown (e.g. "resolved") still get a few
    # seconds to reach the webhook instead of dying with the process.
    await asyncio.to_thread(default_notifier.close, 5.0)


def create_app() -> FastAPI:
    app = FastAPI(
        title="Network Pulse API",
        version=__version__,
        description="Ingests cell-site health metrics and reports which sites are unhealthy.",
        lifespan=lifespan,
    )
    # Only needed when the dashboard is served from a different origin
    # (the Vite proxy and the nginx container both make it same-origin).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_methods=["GET", "PUT", "POST", "DELETE"],
        allow_headers=["Content-Type"],
    )
    # Site lists are repetitive JSON: gzip shrinks them by an order of magnitude.
    # Only when the client sends Accept-Encoding: gzip, and only above 1 KB (tiny
    # health checks aren't worth the CPU). Level 5 rather than the default 9:
    # nearly the same size for noticeably less CPU per request.
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        """Liveness probe: the process is up and serving requests."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    def readyz(db: Session = Depends(get_db)) -> dict[str, str]:
        """Readiness probe: the database is reachable."""
        try:
            db.execute(text("SELECT 1"))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"database unavailable: {exc}") from exc
        return {"status": "ready"}

    app.include_router(health.router)
    app.include_router(sites.router)
    app.include_router(metrics.router)
    app.include_router(alerts.router)
    app.include_router(chaos.router)
    app.include_router(uptime.router)
    observability.install(app)
    return app


app = create_app()
