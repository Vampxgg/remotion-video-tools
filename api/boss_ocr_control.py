"""Standalone local console. Never mount on the public gateway."""

from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from services.boss_ocr.control import Control
from services.boss_ocr.schema import Halt

ASSETS = Path(__file__).resolve().parents[1] / "static" / "boss_ocr_control"
HOSTS = {"127.0.0.1:2937", "localhost:2937"}


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal[
        "inspect",
        "open",
        "login",
        "resume",
        "minimized",
        "place",
        "verify",
        "archive",
        "rebuild",
        "finish",
        "start",
        "stop",
        "restart",
        "review",
        "launch",
    ]
    revision: str = Field(max_length=64)
    confirm: bool = False
    hwnd: int | None = Field(default=None, gt=0)


def create_app(manager: Control | None = None) -> FastAPI:
    control = manager or Control()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.headers.get("host")
        origin = request.headers.get("origin")
        if (
            host not in HOSTS
            or (origin and origin != "http://" + host)
            or request.headers.get("sec-fetch-site") == "cross-site"
            or (
                request.method != "GET"
                and (not origin or request.headers.get("x-ocr-control") != "1")
            )
        ):
            return JSONResponse({"detail": "仅允许本地管理页操作"}, status_code=403)
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            }
        )
        return response

    @app.get("/")
    def index():
        return FileResponse(ASSETS / "index.html")

    @app.get("/app.js")
    def js():
        return FileResponse(ASSETS / "app.js", media_type="text/javascript")

    @app.get("/style.css")
    def css():
        return FileResponse(ASSETS / "style.css", media_type="text/css")

    @app.get("/api/status")
    def status():
        return control.status()

    @app.post("/api/action")
    def execute(command: Action):
        try:
            return control.run(**command.model_dump())
        except Halt as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    return app
