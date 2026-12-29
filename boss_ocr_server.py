"""Run with .venv-ocr/Scripts/python boss_ocr_server.py. One process, one Space."""

import asyncio
import os
from contextlib import asynccontextmanager, nullcontext

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError

from api import boss_zhipin, jobs_region
from services.boss_backend import local_backend
from services.boss_ocr.client import BossOcrClient
from services.boss_ocr.managed import ENV, watch_stop
from services.boss_ocr.session import ROOT, Session, exclusive
from utils.responses import validation_exception_handler
from utils.security import require_api_key
from utils.settings import settings


async def bind_client(request: Request):
    token = local_backend.set(request.app.state.client)
    try:
        yield
    finally:
        local_backend.reset(token)


def create_app(client_factory=BossOcrClient, *, root=ROOT):
    @asynccontextmanager
    async def lifespan(app):
        with exclusive(root) if client_factory is BossOcrClient else nullcontext():
            app.state.client = (
                client_factory(Session(root))
                if client_factory is BossOcrClient
                else client_factory()
            )
            watchers = []
            if client_factory is BossOcrClient:
                watchers.append(asyncio.create_task(app.state.client.watch_handoffs()))
            if getattr(app.state, "control_id", None):
                watchers.append(
                    asyncio.create_task(
                        watch_stop(
                            app.state.client,
                            app.state.server,
                            root,
                            app.state.control_id,
                        )
                    )
                )
            try:
                yield
            finally:
                for watcher in watchers:
                    watcher.cancel()
                await asyncio.gather(*watchers, return_exceptions=True)
                await app.state.client.shutdown()

    app = FastAPI(
        title="BOSS OCR",
        version="2.0",
        lifespan=lifespan,
        dependencies=[Depends(bind_client)],
    )
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    # The gateway has already checked the external key. Validate the internal
    # key here, with the existing, route-specific fallbacks when unconfigured.
    region_key = require_api_key(
        "BOSS_SERVICE_API_KEY"
        if settings.BOSS_SERVICE_API_KEY
        else "REGION_JOBS_API_KEY"
    )
    app.dependency_overrides[jobs_region._region_auth] = region_key
    app.dependency_overrides[jobs_region._require_source_health_key] = region_key
    if settings.BOSS_SERVICE_API_KEY:
        app.dependency_overrides[boss_zhipin.require_api_key] = region_key
    app.include_router(jobs_region.router, prefix="/api")
    app.include_router(boss_zhipin.router, prefix="/api")

    @app.get("/health")
    async def health():
        client = app.state.client
        workers = client.worker_status()
        return {
            "status": "ok",
            "service": "boss_ocr",
            "version": 2,
            "instance_id": client.instance,
            "control_id": getattr(app.state, "control_id", None),
            "detail_interval_seconds": client.collector.interval,
            "workers": workers,
            "drained": client.operation is None,
            "ready": any(w["can_accept"] for w in workers.values()),
        }

    return app


app = create_app()


def serve(app: FastAPI, port: int = 2936) -> None:
    import uvicorn

    app.state.control_id = os.environ.pop(ENV, None)
    app.state.server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, workers=1)
    )
    app.state.server.run()


if __name__ == "__main__":
    serve(app)
