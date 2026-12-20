"""Runs only inside boss_server: one owner for Chrome and collector state."""
from __future__ import annotations

import asyncio
import time

from .files import ACTIVE, RUNTIME, atomic_json, read_json
from .types import ControlError


class BossRuntime:
    def __init__(self):
        saved = read_json(RUNTIME / "maintenance.json", {})
        self.maintenance = bool(saved.get("maintenance"))
        self.owner = saved.get("owner")
        self.requests = 0
        self.revision = read_json(ACTIVE, {}).get("revision")
        self.action_lock = asyncio.Lock()

    def client(self):
        from services.boss_zhipin_client import get_boss_client
        return get_boss_client()

    def _persist(self) -> None:
        atomic_json(RUNTIME / "maintenance.json", {"maintenance": self.maintenance, "owner": self.owner})

    def status(self) -> dict:
        client = self.client()
        sample = client.health_sample()
        workers = sample["workers"]
        source = client._source_guard() if client._source_guard else (False, None, 0, None)
        sample["source_cooldown"] = {"active": source[0], "blocked_until": source[1], "retry_after_seconds": source[2]}
        pending = any(getattr(w, "has_pending_execution", False) for w in client.workers)
        busy = self.requests + sum(w.get("in_flight", 0) for w in workers.values())
        active_tasks = any(not t.done() for t in client._verification_tasks.values()) or any(not t.done() for t in client._drain_tasks)
        idle = not (busy or pending or active_tasks or client._recovering or client._switching)
        return {**sample, "control_version": 2, "lease_events": client._proxy_pool.events if client._proxy_pool else [],
                "revision": self.revision, "maintenance": self.maintenance, "owner": self.owner,
                "idle": idle, "requests": self.requests, "workers": workers,
                "proxy_states": client._proxy_pool.status() if client._proxy_pool else {}, "time": time.time()}

    def pause(self, owner: str) -> dict:
        if self.maintenance and self.owner != owner:
            raise ControlError("BOSS 已被另一操作置于维护状态")
        self.maintenance, self.owner = True, owner
        self.client()._control_paused = True
        self._persist()
        return self.status()

    def resume(self, owner: str) -> dict:
        if self.owner not in {None, owner}:
            raise ControlError("维护操作不匹配")
        self.maintenance, self.owner = False, None
        self.client()._control_paused = False
        self._persist()
        return self.status()

    async def reload(self, owner: str, revision: str) -> dict:
        if not self.maintenance or self.owner != owner or not self.status()["idle"]:
            raise ControlError("必须进入维护状态并等待真实任务结束")
        document = read_json(ACTIVE, {})
        if document.get("revision") != revision:
            raise ControlError("待加载版本不匹配")
        from services import boss_zhipin_client as module
        from services.boss_worker_reconciler import reconcile_workers
        old = self.client()
        paused = set(getattr(old, "_control_disabled", set()))
        await old.shutdown()
        module._shared_client = None
        # Routers cache the shared pool separately; invalidate them together.
        from api import boss_zhipin, jobs_region
        boss_zhipin._client = None
        if hasattr(jobs_region, "_boss_client"):
            jobs_region._boss_client = None
        client = self.client()
        client._control_paused = True
        client._control_disabled = paused
        report = await asyncio.to_thread(reconcile_workers, client.workers, client.runtime_manager)
        if any(not worker["ok"] for worker in report["workers"]):
            raise ControlError("worker 出口验证失败")
        client._source_guard = jobs_region._boss_circuit.state
        from .worker_moves import observe
        await observe(client, report)
        self.revision = revision
        return {**self.status(), "report": report}

    async def worker_action(self, worker_id: str, action: str) -> dict:
        client = self.client()
        if worker_id not in client.worker_status():
            raise ControlError("worker 不存在")
        if not hasattr(client, "_control_disabled"):
            client._control_disabled = set()
        if action == "pause":
            client._control_disabled.add(worker_id)
        elif action == "resume":
            client._control_disabled.discard(worker_id)
        elif action == "verify":
            started = set()
            state = client.begin_verification(manual=True, worker_id=worker_id, started=started,
                                              allow_paused=True)[worker_id]
            accepted = client.verification_in_progress(worker_id)
            return {"accepted": accepted, "started": worker_id in started,
                    "verification_id": state["verification"].get("operation_id") if accepted else None,
                    "reason": None if accepted else next((r for r in state["blockers"] if r != "paused"), "busy")}
        else:
            raise ControlError("不支持的 worker 操作")
        atomic_json(RUNTIME / "paused-workers.json", sorted(client._control_disabled))
        return self.status()

    async def stop_workers(self, owner: str) -> dict:
        if not self.maintenance or self.owner != owner or not self.status()["idle"]:
            raise ControlError("worker 仍在执行，不能停止")
        client = self.client()
        await client.shutdown()
        if client.runtime_manager:
            from services.boss_worker_runtime import WorkerRuntimeConfig
            for worker in client.workers:
                config = WorkerRuntimeConfig(worker.worker_id, worker._browser_host_port, worker.profile_id)
                await asyncio.to_thread(client.runtime_manager.stop_worker, worker.worker_id, config=config)
        return {"ok": True}


runtime = BossRuntime()
