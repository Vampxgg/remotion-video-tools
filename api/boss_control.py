"""Local browser API. No collector imports or initialization in this process."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import mimetypes
from pathlib import Path
import secrets
import time

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from typing import Literal
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from asyncpg import PostgresError

from services.boss_control.files import ROOT, RUNTIME, ACTIVE, atomic_json, read_json, configuration_drift
from services.boss_control.manager import Manager, apply_bindings
from services.boss_control.instance import InstanceLock
from services.boss_control.repository import Repository, operation_public
from services.boss_control.worker_commands import preview
from services.boss_control.types import BindingRequest, ActionRequest, ApplyRequest, CheckRequest, ControlError, EditRequest, Node

PREFIX = "/api/control/v1"
FRONTEND = ROOT / "frontend/boss-control"


class SwitchRequest(ActionRequest):
    action: Literal["switch"] = "switch"
    proxy_id: str
    expected_version: str


class Login(BaseModel):
    token: str


def create_app(repository: Repository | None = None, *, start_background: bool = True) -> FastAPI:
    # Windows registry associations can otherwise label ES modules text/plain.
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    repo = repository or Repository()
    manager = Manager(repo)
    sessions: dict[str, tuple[str, float]] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        RUNTIME.mkdir(parents=True, exist_ok=True)
        patrol = None
        instance = InstanceLock(RUNTIME / "control.lock")
        if start_background:
            instance.acquire()
            try:
                await asyncio.wait_for(manager.bootstrap(), timeout=20)
            except Exception:
                pass  # The local recovery UI must remain available without PostgreSQL.
            patrol = asyncio.create_task(manager.patrol())
        yield
        manager.stopping = True
        if patrol:
            patrol.cancel()
        for task in list(manager.tasks):
            task.cancel()
        await asyncio.gather(*manager.tasks, *([patrol] if patrol else []), return_exceptions=True)
        instance.release()

    app = FastAPI(title="BOSS 代理控制台", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.manager = manager

    @app.exception_handler(ControlError)
    async def control_error(request: Request, exc: ControlError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(SQLAlchemyError)
    @app.exception_handler(PostgresError)
    async def database_error(request: Request, exc: SQLAlchemyError | PostgresError):
        return JSONResponse({"detail": "PostgreSQL 暂不可用或迁移未完成，管理写操作已暂停"}, status_code=503)

    @app.exception_handler(ConnectionError)
    @app.exception_handler(TimeoutError)
    async def connection_error(request: Request, exc: Exception):
        # asyncpg can raise native socket errors before SQLAlchemy wraps them.
        return JSONResponse({"detail": "数据库或本机服务连接暂不可用，管理操作未能完成，请检查服务状态"}, status_code=503)

    @app.middleware("http")
    async def local_session(request: Request, call_next):
        host = request.headers.get("host", "")
        if request.client and request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            return JSONResponse({"detail": "仅允许本机访问"}, status_code=403)
        if host not in {"127.0.0.1:2927", "localhost:2927", "testserver"}:
            return JSONResponse({"detail": "仅允许本机访问"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin not in {"http://127.0.0.1:2927", "http://localhost:2927", "http://testserver"}:
            return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
        if request.method == "POST" and request.url.path == PREFIX + "/imports":
            length = request.headers.get("content-length")
            if not length or not length.isdigit() or int(length) > 6 * 1024 * 1024:
                return JSONResponse({"detail": "请上传小于 5 MB 的文件"}, status_code=413)
        if request.url.path.startswith(PREFIX) and request.url.path != PREFIX + "/session":
            session = sessions.get(request.cookies.get("boss_control_session", ""))
            if not session or time.time() > session[1]:
                return JSONResponse({"detail": "请通过本机启动脚本打开面板"}, status_code=401)
            if request.method not in {"GET", "HEAD"} and not secrets.compare_digest(request.headers.get("x-csrf-token", ""), session[0]):
                return JSONResponse({"detail": "会话校验失败，请刷新面板"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    async def health():
        return {"service": "boss-control", "ok": True, "control_version": 2}

    @app.post(PREFIX + "/session")
    async def login(payload: Login):
        path = RUNTIME / "bootstrap.json"
        saved = read_json(path, {})
        if time.time() > saved.get("expires", 0) or not secrets.compare_digest(payload.token, saved.get("token", "")):
            raise HTTPException(401, "入口已过期，请重新运行启动脚本")
        path.unlink(missing_ok=True)
        session, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        sessions[session] = (csrf, time.time()+43200)
        response = JSONResponse({"csrf": csrf})
        response.set_cookie("boss_control_session", session, httponly=True, samesite="strict", max_age=43200)
        return response

    @app.get(PREFIX + "/session")
    async def session(request: Request):
        current = sessions.get(request.cookies.get("boss_control_session", ""))
        if not current or time.time() > current[1]:
            raise HTTPException(401, "请通过启动脚本打开面板")
        return {"csrf": current[0]}

    @app.get(PREFIX + "/overview")
    async def overview():
        services = {name: await asyncio.to_thread(manager.processes.info, name) for name in ("mihomo", "boss")}
        try:
            boss = await manager.processes.boss()
        except Exception:
            boss = {"error": "BOSS 管理接口不可达"}
        try:
            state = await asyncio.wait_for(repo.state(), timeout=5)
            revision, snapshot = await repo.revision()
            checks = await repo.latest_checks()
            valid = {n["id"]: checks[n["id"]] for n in snapshot["nodes"] if n["id"] in checks and checks[n["id"]]["fingerprint"] == n["fingerprint"]}
            result = {"database": True, "services": services, "boss": boss, **state,
                      "configuration_drift": configuration_drift(revision, snapshot),
                      "total": len(snapshot["nodes"]), "enabled": sum(n["enabled"] for n in snapshot["nodes"]),
                      "healthy": sum(r.get("network_state") == "healthy" for r in valid.values()),
                      "distinct_ips": len({r["egress_ip"] for r in valid.values() if r.get("egress_ip")}), "cached_at": time.time()}
            atomic_json(RUNTIME / "overview.json", result)
            return result
        except Exception:
            return {**read_json(RUNTIME / "overview.json", {}), "database": False, "services": services, "boss": boss,
                    "message": "数据库未连接或尚未迁移；缓存数据可能过期，写操作暂停"}

    @app.get(PREFIX + "/proxies")
    async def proxies():
        revision, snapshot = await repo.revision()
        checks = await repo.latest_checks()
        return {"revision": revision, "strategy": snapshot.get("strategy", "ordered"), "workers": snapshot["workers"],
                "nodes": [{**Node.restore(n).public(), "check": checks.get(n["id"], {}) if checks.get(n["id"], {}).get("fingerprint") == n["fingerprint"] else {}} for n in snapshot["nodes"]]}

    @app.get(PREFIX + "/workers")
    async def workers():
        revision, snapshot = await repo.revision()
        try:
            runtime = await manager.processes.boss()
            error = None if runtime else "BOSS 服务未运行"
        except Exception:
            runtime, error = None, "BOSS 管理接口不可达"
        checks = await repo.latest_checks()
        active = [operation_public(op) for op in await repo.pending_workers()]
        actual = (runtime or {}).get("workers", {})
        for key, node in actual.items():
            check = checks.get(node.get("proxy_id"), {})
            info = runtime.get("proxy_states", {}).get(node.get("proxy_id"), {})
            if check and check.get("fingerprint") == info.get("fingerprint"):
                node["node_check"] = {k: check.get(k) for k in ("checked_at","egress_ip","network_state")}
        return {"revision": revision, "expected": snapshot["workers"], "runtime": runtime,
                "configuration_drift": configuration_drift(revision, snapshot),
                "active": active, "error": error, "capacity": (runtime or {}).get("capacity")}

    @app.get(PREFIX + "/workers/{worker_id}")
    async def worker_detail(worker_id: str):
        data = await workers()
        runtime = data["runtime"] or {}
        if worker_id not in runtime.get("workers", {}):
            raise ControlError("Worker 未运行")
        return {"worker": runtime["workers"][worker_id],
                "events": [e for e in runtime.get("lease_events", []) if e["worker_id"] == worker_id][-10:],
                "operations": (await repo.history(worker_id=worker_id))["operations"][:10]}

    @app.post(PREFIX + "/imports")
    async def upload(file: UploadFile = File(...), mode: str = Form("replace")):
        if mode not in {"replace", "merge"}:
            raise HTTPException(422, "导入模式无效")
        content = await file.read(5 * 1024 * 1024 + 1)
        return await repo.import_file(Path(file.filename or "nodes.yaml").name[:255], content, mode)

    @app.get(PREFIX + "/imports/{revision_id}")
    async def import_preview(revision_id: str):
        revision, snapshot = await repo.revision(revision_id)
        return {"revision_id": revision, "nodes": [Node.restore(n).public() for n in snapshot["nodes"]], "workers": snapshot["workers"]}

    @app.post(PREFIX + "/proxies/edit")
    async def edit(payload: EditRequest):
        version, snapshot = await repo.revision()
        if payload.expected_version != version:
            raise ControlError("配置已变化，请刷新")
        for node in snapshot["nodes"]:
            if node["id"] in payload.node_ids and payload.enabled is not None:
                node["enabled"] = payload.enabled
        if payload.strategy:
            snapshot["strategy"] = payload.strategy
        key = await repo.create_revision(snapshot, version)
        return {"revision_id": key, "expected_version": version, "nodes": [Node.restore(n).public() for n in snapshot["nodes"]],
                "preview": {"affected_workers": [w["worker_id"] for w in snapshot["workers"] if w["proxy_id"] not in {n["id"] for n in snapshot["nodes"] if n["enabled"]}]}}

    async def queue_apply(revision_id: str, payload: ApplyRequest):
        _, snapshot = await repo.revision(revision_id)
        apply_bindings(snapshot, payload.bindings)
        key = await repo.reserve("apply", {"revision_id": revision_id, **payload.model_dump()}, payload.expected_version)
        manager.launch(key)
        return JSONResponse({"operation_id": key}, status_code=202)

    app.post(PREFIX + "/revisions/{revision_id}/apply")(queue_apply)
    app.post(PREFIX + "/revisions/{revision_id}/rollback")(queue_apply)

    @app.post(PREFIX + "/checks")
    async def checks(payload: CheckRequest):
        _, snapshot = await repo.revision(payload.revision_id)
        if set(payload.node_ids) - {n["id"] for n in snapshot["nodes"]}:
            raise ControlError("存在未知节点")
        key = await repo.reserve("check", payload.model_dump())
        manager.launch(key)
        return JSONResponse({"operation_id": key}, status_code=202)

    @app.get(PREFIX + "/checks")
    async def check_results(operation_id: str | None = None):
        return {"results": await repo.check_history(operation_id)}

    @app.get(PREFIX + "/checks/export")
    async def export(operation_id: str | None = None):
        return Response(json.dumps(await repo.check_history(operation_id), ensure_ascii=False, indent=2), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="boss-proxy-checks.json"'})

    @app.post(PREFIX + "/services/{name}/actions")
    async def service(name: str, payload: ActionRequest):
        if name not in {"environment", "mihomo", "boss"} or payload.action not in {"start", "stop", "restart"}:
            raise HTTPException(422, "服务操作无效")
        key = await repo.reserve("service", {"name": name, "action": payload.action})
        manager.launch(key)
        return JSONResponse({"operation_id": key}, status_code=202)

    async def plan(worker_id, payload, action):
        revision, snapshot = await repo.revision()
        runtime = await manager.processes.boss()
        if not runtime or runtime.get("revision") != revision or (payload.expected_version and payload.expected_version != revision):
            raise ControlError("BOSS 未运行或版本变化，请刷新")
        result = preview(snapshot, runtime, worker_id, action, getattr(payload, "proxy_id", None))
        if payload.preview_token and payload.preview_token != result["preview_token"]:
            raise ControlError("配置或租约已变化，请重新预览")
        return result

    @app.post(PREFIX + "/workers/bindings/preview")
    async def preview_bindings(payload: BindingRequest):
        return await plan(payload.worker_id, payload, "bindings")

    @app.post(PREFIX + "/workers/bindings/commit")
    async def commit_bindings(payload: BindingRequest):
        if not payload.preview_token:
            raise ControlError("请先预览关联节点")
        await plan(payload.worker_id, payload, "bindings")
        key = await repo.reserve("bindings", {**payload.model_dump(), "action": "bindings"}, payload.expected_version)
        manager.launch(key)
        return JSONResponse({"operation_id": key}, status_code=202)

    @app.post(PREFIX + "/workers/{worker_id}/switch/preview")
    async def preview_switch(worker_id: str, payload: SwitchRequest):
        return await plan(worker_id, payload, "switch")

    @app.post(PREFIX + "/workers/{worker_id}/switch")
    async def switch(worker_id: str, payload: SwitchRequest):
        if not payload.preview_token or payload.action != "switch":
            raise ControlError("请先预览代理切换")
        return await worker_action(worker_id, payload)

    @app.post(PREFIX + "/workers/{worker_id}/actions")
    async def worker_action(worker_id: str, payload: ActionRequest):
        if payload.action not in {"pause", "resume", "verify", "switch", "restart", "check_exit"}:
            raise ControlError("Worker 操作无效")
        result = await plan(worker_id, payload, payload.action)
        command = {**payload.model_dump(), "worker_id": worker_id, "before": result["before"],
                   "preview_token": result["preview_token"], "expected_version": result["expected_version"]}
        key, created = await repo.reserve_worker(command)
        if created:
            manager.launch(key)
        return JSONResponse({"operation_id": key, "created": created}, status_code=202)

    @app.get(PREFIX + "/operations/{key}")
    async def operation(key: str):
        return operation_public(await repo.operation(key))

    @app.post(PREFIX + "/operations/{key}/cancel")
    async def cancel(key: str):
        await repo.cancel(key)
        return {"ok": True}

    @app.post(PREFIX + "/operations/{key}/continue")
    async def continue_wait(key: str):
        await repo.cancel(key, resume=True)
        return {"ok": True}

    @app.post(PREFIX + "/recover")
    async def recover():
        if manager.tasks:
            raise ControlError("后台任务仍在执行")
        await manager.bootstrap()
        return {"ok": True}

    @app.get(PREFIX + "/history")
    async def history(worker_id: str | None = None, action: str | None = None, status: str | None = None):
        return await repo.history(worker_id, action, status)

    @app.get("/")
    async def index():
        return FileResponse(FRONTEND / "index.html")

    app.mount("/assets", StaticFiles(directory=FRONTEND, check_dir=False), name="control-assets")
    return app
