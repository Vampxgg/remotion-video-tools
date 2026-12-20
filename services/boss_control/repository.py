from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.database import AsyncSessionLocal
from db.boss_control_models import (ControlNode, ControlRevision, ControlImport, ControlOperation,
                                    ControlCheckResult, ControlEvent, ControlState)
from .files import legacy_snapshot
from .imports import parse_upload, reconcile_nodes
from .types import ControlError, Node


def identity() -> str:
    return uuid4().hex


def now() -> datetime:
    return datetime.now(timezone.utc)


def operation_public(op: ControlOperation) -> dict:
    return {"worker_id": op.payload.get("worker_id"), "action": op.payload.get("action"),
            "scope": "worker" if op.kind == "worker" else "global",
            "before": op.payload.get("before"), "target": op.payload.get("proxy_id"),
            "revision": op.payload.get("expected_version"), "id": op.id, "kind": op.kind, "status": op.status, "phase": op.phase,
            "result": op.result, "cancel_requested": op.cancel_requested,
            "created_at": op.created_at.isoformat(), "updated_at": op.updated_at.isoformat()}


class Repository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = AsyncSessionLocal):
        self.sessions = sessions

    async def initialize(self, initial: dict | None = None) -> None:
        async with self.sessions.begin() as db:
            await db.execute(text("SELECT pg_advisory_xact_lock(292719090)"))
            # Existing installations store operation metadata in JSONB.
            await db.execute(text("""CREATE UNIQUE INDEX IF NOT EXISTS boss_active_worker_owner
                ON boss_control_operations ((payload->>'worker_id'))
                WHERE kind='worker' AND status IN ('running','waiting','attention')"""))
            await db.execute(text("""CREATE UNIQUE INDEX IF NOT EXISTS boss_active_proxy_owner
                ON boss_control_operations ((payload->>'proxy_id'))
                WHERE kind='worker' AND status IN ('running','waiting','attention')
                  AND payload->>'action'='switch'"""))
            if await db.get(ControlState, 1):
                return
            snapshot = initial if initial is not None else legacy_snapshot()
            key = identity()
            db.add(ControlRevision(id=key, snapshot=snapshot))
            db.add(ControlState(id=1, active_revision=key, settings={"auto_checks": True, "interval_seconds": 600}))
            for node in snapshot["nodes"]:
                db.add(ControlNode(id=node["id"], fingerprint=node["fingerprint"], port=node["port"], document=node))

    async def state(self) -> dict:
        async with self.sessions() as db:
            state = await db.get(ControlState, 1)
            if state is None:
                raise ControlError("控制数据库尚未初始化，请运行启动脚本")
            return {"active_revision": state.active_revision, "settings": state.settings, "operation_id": state.operation_id}

    async def revision(self, key: str | None = None) -> tuple[str, dict]:
        async with self.sessions() as db:
            if key is None:
                state = await db.get(ControlState, 1)
                if not state:
                    raise ControlError("控制数据库尚未初始化")
                key = state.active_revision
            revision = await db.get(ControlRevision, key)
            if revision is None:
                raise ControlError("配置版本不存在")
            return revision.id, revision.snapshot

    async def create_revision(self, snapshot: dict, expected: str) -> str:
        async with self.sessions.begin() as db:
            state = await db.get(ControlState, 1, with_for_update=True)
            if state.active_revision != expected:
                raise ControlError("配置已变化，请刷新后重试")
            key = identity()
            db.add(ControlRevision(id=key, parent_id=expected, snapshot=snapshot))
            for document in snapshot["nodes"]:
                existing = await db.get(ControlNode, document["id"])
                if not existing:
                    db.add(ControlNode(id=document["id"], fingerprint=document["fingerprint"], port=document["port"], document=document))
            return key

    async def import_file(self, filename: str, content: bytes, mode: str) -> dict:
        async with self.sessions.begin() as db:
            state = await db.get(ControlState, 1, with_for_update=True)
            expected = state.active_revision
            active = (await db.get(ControlRevision, expected)).snapshot
            catalog_by_id = {n.id: Node.restore(n.document) for n in (await db.scalars(select(ControlNode))).all()}
            # The catalog reserves identities/ports; current flags come from the active version.
            catalog_by_id.update({n["id"]: Node.restore(n) for n in active["nodes"]})
            catalog = list(catalog_by_id.values())
            incoming = parse_upload(filename, content, catalog)
            nodes = reconcile_nodes(incoming, catalog, source=filename)
            duplicate_count = len(incoming) - len(nodes)
            if mode == "merge":
                imported_ids = {n.id for n in nodes}
                nodes = [Node.restore(n) for n in active["nodes"] if n["id"] not in imported_ids] + nodes
            snapshot = {**active, "nodes": [n.document() for n in nodes]}
            key = identity()
            db.add(ControlRevision(id=key, parent_id=expected, snapshot=snapshot))
            for node in nodes:
                if node.id not in catalog_by_id:
                    db.add(ControlNode(id=node.id, fingerprint=node.fingerprint, port=node.port, document=node.document()))
            old_ids, new_ids = {n["id"] for n in active["nodes"]}, {n.id for n in nodes}
            preview = {"added": sorted(new_ids-old_ids), "removed": sorted(old_ids-new_ids),
                       "retained": sorted(new_ids & old_ids), "duplicates": duplicate_count,
                       "affected_workers": [w["worker_id"] for w in active["workers"] if w.get("proxy_id") not in new_ids]}
            db.add(ControlImport(id=identity(), revision_id=key, filename=filename, digest=hashlib.sha256(content).hexdigest(), mode=mode, preview=preview))
        return {"revision_id": key, "expected_version": expected, "preview": preview, "nodes": [n.public() for n in nodes]}

    @staticmethod
    def _active_workers():
        return select(ControlOperation).where(ControlOperation.kind == "worker",
            ControlOperation.status.in_(["running", "waiting", "attention"]))

    async def pending_workers(self):
        async with self.sessions() as db:
            return list((await db.scalars(self._active_workers())).all())

    async def reserve_worker(self, payload):
        async with self.sessions.begin() as db:
            state = await db.get(ControlState, 1, with_for_update=True)
            token = payload.get("idempotency_key")
            key = hashlib.sha256(("worker:" + token).encode()).hexdigest() if token else identity()
            existing = await db.get(ControlOperation, key)
            if existing:
                if any(existing.payload.get(k) != payload.get(k) for k in ("worker_id", "action", "proxy_id")):
                    raise ControlError("操作编号已用于其他请求")
                return existing.id, False
            if state.active_revision != payload["expected_version"]:
                raise ControlError("配置版本已变化，请重新预览")
            if state.operation_id and (await db.get(ControlOperation, state.operation_id)).kind != "check":
                raise ControlError("全局操作正在执行")
            for op in (await db.scalars(self._active_workers())).all():
                if op.payload["worker_id"] == payload["worker_id"]:
                    if payload["action"] == op.payload["action"] == "verify":
                        return op.id, False
                    raise ControlError("该 Worker 正在执行其他操作")
                if (op.payload["action"] == payload["action"] == "switch"
                        and op.payload["proxy_id"] == payload["proxy_id"]):
                    raise ControlError("目标代理正在被其他 Worker 预留")
            db.add(ControlOperation(id=key, kind="worker", status="running", phase="queued",
                                    payload=payload, result={}))
            return key, True

    async def reserve(self, kind: str, payload: dict, expected: str | None = None) -> str:
        async with self.sessions.begin() as db:
            state = await db.get(ControlState, 1, with_for_update=True)
            if state.operation_id:
                raise ControlError("已有后台操作，请等待完成或取消")
            if expected is not None and state.active_revision != expected:
                raise ControlError("配置版本已变化，请刷新后重试")
            key = identity()
            state.operation_id = key
            db.add(ControlOperation(id=key, kind=kind, status="running", phase="queued", payload=payload, result={}))
            return key

    async def operation(self, key: str) -> ControlOperation:
        async with self.sessions() as db:
            result = await db.get(ControlOperation, key)
            if not result:
                raise ControlError("操作不存在")
            return result

    async def progress(self, key: str, phase: str, result: dict | None = None, status: str = "running") -> None:
        async with self.sessions.begin() as db:
            op = await db.get(ControlOperation, key, with_for_update=True)
            if op.cancel_requested and phase not in {"waiting_idle", "waiting_timeout", "recovery_required"} and op.kind == "worker":
                raise ControlError("操作已取消")
            op.phase, op.status, op.updated_at = phase, status, now()
            if result is not None:
                op.result = result

    async def finish(self, key: str, status: str, result: dict) -> None:
        async with self.sessions.begin() as db:
            state = await db.get(ControlState, 1, with_for_update=True)
            op = await db.get(ControlOperation, key, with_for_update=True)
            op.status, op.result, op.updated_at = status, {**(op.result or {}), **result}, now()
            if state.operation_id == key:
                state.operation_id = None
            db.add(ControlEvent(id=identity(), operation_id=key, message=f"{op.kind}: {status}"))

    async def commit_revision(self, key: str, expected: str) -> None:
        async with self.sessions.begin() as db:
            state = await db.get(ControlState, 1, with_for_update=True)
            if state.active_revision != expected:
                raise ControlError("活动版本不一致，必须恢复配置")
            state.active_revision = key

    async def cancel(self, key: str, *, resume: bool = False) -> None:
        async with self.sessions.begin() as db:
            op = await db.get(ControlOperation, key, with_for_update=True)
            if not op or op.status not in {"running", "waiting", "attention"}:
                raise ControlError("操作已经结束")
            if op.phase not in {"queued", "checking", "waiting_idle", "waiting_timeout"}:
                raise ControlError("已开始修改配置，请等待应用或回滚完成")
            if resume:
                op.phase, op.status = "waiting_idle", "running"
            else:
                op.cancel_requested = True

    async def save_check(self, operation: str, node: Node, result: dict) -> None:
        async with self.sessions.begin() as db:
            db.add(ControlCheckResult(id=identity(), operation_id=operation, node_id=node.id,
                                      fingerprint=node.fingerprint, egress_ip=result.get("egress_ip"), result=result))

    async def latest_checks(self) -> dict:
        async with self.sessions() as db:
            rows = (await db.scalars(select(ControlCheckResult).distinct(ControlCheckResult.node_id)
                                    .order_by(ControlCheckResult.node_id, ControlCheckResult.created_at.desc()))).all()
            return {r.node_id: {**r.result, "fingerprint": r.fingerprint, "checked_at": r.created_at.isoformat()} for r in rows}

    async def check_history(self, operation: str | None = None) -> list[dict]:
        async with self.sessions() as db:
            query = select(ControlCheckResult).order_by(ControlCheckResult.created_at.desc()).limit(2000)
            if operation:
                query = query.where(ControlCheckResult.operation_id == operation)
            return [{"node_id": r.node_id, "operation_id": r.operation_id, "fingerprint": r.fingerprint,
                     "checked_at": r.created_at.isoformat(), **r.result} for r in (await db.scalars(query)).all()]

    async def history(self, worker_id=None, action=None, status=None) -> dict:
        async with self.sessions() as db:
            query = select(ControlOperation)
            if worker_id:
                query = query.where(ControlOperation.payload["worker_id"].astext == worker_id)
            if action:
                query = query.where(ControlOperation.payload["action"].astext == action)
            if status:
                query = query.where(ControlOperation.status == status)
            operations = (await db.scalars(query.order_by(ControlOperation.created_at.desc()).limit(100))).all()
            revisions = (await db.scalars(select(ControlRevision).order_by(ControlRevision.created_at.desc()).limit(100))).all()
            imports = (await db.scalars(select(ControlImport).order_by(ControlImport.created_at.desc()).limit(100))).all()
            events = (await db.scalars(select(ControlEvent).order_by(ControlEvent.created_at.desc()).limit(100))).all()
            return {"operations": [operation_public(o) for o in operations],
                    "revisions": [{"id": r.id, "parent_id": r.parent_id, "created_at": r.created_at.isoformat(), "count": len(r.snapshot["nodes"])} for r in revisions],
                    "imports": [{"id": i.id, "revision_id": i.revision_id, "filename": i.filename, "preview": i.preview} for i in imports],
                    "events": [{"id": e.id, "message": e.message, "created_at": e.created_at.isoformat()} for e in events]}
