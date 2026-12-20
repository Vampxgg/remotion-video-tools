"""Durable operations; PostgreSQL transactions never span external I/O."""
from __future__ import annotations

import asyncio
import copy
import random
import shutil
import time
from pathlib import Path
import httpx

from .checks import Checker
from .files import ACTIVE, PRIVATE, MIHOMO, ROOT, RUNTIME, atomic_json, read_json, write_mihomo, active_document, configuration_drift
from .processes import Processes
from .repository import Repository
from .types import ControlError, Node
from .worker_commands import WorkerCommands


class OperationCancelled(ControlError):
    pass


def apply_bindings(snapshot: dict, bindings: dict[str, str]) -> dict:
    result = copy.deepcopy(snapshot)
    enabled = {n["id"] for n in result["nodes"] if n["enabled"]}
    if not enabled:
        raise ControlError("不能应用空的可用代理池")
    used = set()
    worker_ids = {w["worker_id"] for w in result["workers"]}
    if set(bindings) - worker_ids:
        raise ControlError("绑定包含不存在的 worker")
    for worker in result["workers"]:
        proxy = bindings.get(worker["worker_id"], worker.get("proxy_id"))
        if proxy not in enabled:
            raise ControlError(f"请为 {worker['worker_id']} 选择启用的替代代理")
        if proxy in used:
            raise ControlError("不同 worker 不能绑定同一个代理节点")
        used.add(proxy)
        worker["proxy_id"] = proxy
        worker.pop("proxy_url", None)
        worker.pop("chrome_proxy_server", None)
    return result


class Manager(WorkerCommands):
    def __init__(self, repository: Repository, processes: Processes | None = None):
        self.repo = repository
        self.processes = processes or Processes()
        self.checker = Checker(self.processes)
        self.tasks: set[asyncio.Task] = set()
        self.journal = PRIVATE / "apply-journal.json"
        self.stopping = False
        self.recovery_lock = asyncio.Lock()

    def launch(self, key: str) -> None:
        task = asyncio.create_task(self.run(key))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def bootstrap(self) -> None:
        async with self.recovery_lock:
            await self._bootstrap()

    async def _bootstrap(self) -> None:
        await self.repo.initialize()
        state = await self.repo.state()
        pending = state["operation_id"]
        if hasattr(self.repo, "pending_workers"):
            for op in await self.repo.pending_workers():
                try:
                    await self.command(op.id, "release", op.payload)
                except Exception:
                    pass
                await self.repo.finish(op.id, "interrupted", {"message": "控制服务重启，请核对节点及租约记录"})
        binding = read_json(self.binding_journal, {})
        if binding:
            key = binding["owner"]
            try:
                revision = await self.resolve_bindings(binding)
                await self.repo.finish(key, "recovered", {"revision": revision, "message": "已恢复绑定版本"})
            except Exception:
                await self.repo.progress(key, "recovery_required", {"message": "需要重试同步绑定版本"}, status="attention")
            return
        journal = read_json(self.journal, {})
        if journal:
            # The DB commit is authoritative. Reconcile the runtime to that version.
            key = journal["operation_id"]
            try:
                revision, snapshot = await self.repo.revision()
                boss = await self.processes.boss()
                if boss:
                    await self.processes.boss("pause", {"owner": key})
                    if not (await self.processes.boss())["idle"]:
                        raise ControlError("恢复配置前仍需等待 BOSS 实际任务结束")
                if revision == journal["old_revision"] and journal.get("old_proxy_state") is not None:
                    atomic_json(RUNTIME / "proxy-state.json", journal["old_proxy_state"])
                await self.install(revision, snapshot, key, bool(boss))
                if boss:
                    await self.processes.boss("resume", {"owner": key})
                self.journal.unlink(missing_ok=True)
                await self.repo.finish(key, "recovered", {"message": "已按数据库活动版本恢复运行环境"})
            except Exception:
                await self.repo.progress(key, "recovery_required", {"message": "恢复未完成，请检查服务并点击重试恢复"}, status="attention")
        elif pending:
            operation = await self.repo.operation(pending)
            if getattr(operation, "kind", None) == "bindings":
                await self.command(pending, "release", operation.payload)
                await self.repo.finish(pending, "interrupted", {"message": "已释放未提交的绑定预留"})
                return
            stage = PRIVATE / "checks" / pending
            await asyncio.to_thread(self.processes.stop, "mihomo", stage)
            boss = await self.processes.boss()
            if boss and boss.get("owner") == pending:
                await self.processes.boss("resume", {"owner": pending})
            await self.repo.finish(operation.id, "interrupted", {"message": "控制服务重启，未完成任务已终止，配置未修改"})

    async def run(self, key: str) -> None:
        try:
            operation = await self.repo.operation(key)
            if operation.kind not in {"worker","check"}:
                while await self.repo.pending_workers():
                    await self.repo.progress(key, "waiting_idle")
                    if await self.cancelled(key):
                        raise OperationCancelled()
                    await asyncio.sleep(.5)
            if operation.kind == "worker":
                result = await self.worker_job(key, operation.payload)
            elif operation.kind == "bindings":
                result = await self.save_bindings(key, operation.payload)
            elif operation.kind == "check":
                result = await self.check(key, operation.payload)
            elif operation.kind == "apply":
                result = await self.apply(key, operation.payload)
            else:
                result = await self.service(key, operation.payload)
            await self.repo.finish(key, "succeeded", result)
        except OperationCancelled:
            await self.repo.finish(key, "cancelled", {"message": "操作已取消"})
        except asyncio.CancelledError:
            # Local journal + DB phase survive termination; never claim success.
            raise
        except Exception as exc:
            message = str(exc) if isinstance(exc, ControlError) else f"操作失败（{type(exc).__name__}），请检查本机服务状态"
            try:
                if self.journal.exists() or self.binding_journal.exists():
                    await self.repo.progress(key, "recovery_required", {"message": message}, status="attention")
                else:
                    await self.repo.finish(key, "failed", {"message": message})
            except Exception:
                pass  # Persistent operation ownership is retained until DB recovery.

    async def cancelled(self, key: str) -> bool:
        return (await self.repo.operation(key)).cancel_requested

    async def drain(self, key: str) -> bool:
        boss = await self.processes.boss()
        if boss is None:
            return False
        await self.processes.boss("pause", {"owner": key})
        try:
            await self.repo.progress(key, "waiting_idle")
            deadline = time.monotonic() + 300
            while True:
                operation = await self.repo.operation(key)
                if operation.cancel_requested:
                    raise OperationCancelled()
                status = await self.processes.boss()
                if not status or status.get("owner") != key:
                    raise ControlError("等待期间 BOSS 失去联系或维护归属变化")
                if status["idle"]:
                    return True
                if time.monotonic() > deadline:
                    await self.repo.progress(key, "waiting_timeout", {"message": "等待超过 300 秒，可继续等待或取消"}, status="waiting")
                    while (await self.repo.operation(key)).phase == "waiting_timeout":
                        if await self.cancelled(key):
                            raise OperationCancelled()
                        await asyncio.sleep(1)
                    deadline = time.monotonic() + 300
                await asyncio.sleep(1)
        except BaseException:
            try:
                await self.processes.boss("resume", {"owner": key})
            except Exception:
                pass
            raise

    async def install(self, revision: str, snapshot: dict, owner: str, boss_running: bool) -> None:
        nodes = [Node.restore(n) for n in snapshot["nodes"]]
        write_mihomo(nodes, MIHOMO)
        # Adopt only the exact legacy project-specific mihomo, after draining.
        legacy_dir = ROOT / "static/proxy/mihomo-boss"
        if self.processes.find("mihomo", legacy_dir):
            await asyncio.to_thread(self.processes.stop, "mihomo", legacy_dir)
        await self.processes.reload_mihomo()
        atomic_json(ACTIVE, active_document(revision, snapshot))
        if boss_running:
            await self.processes.boss("reload", {"owner": owner, "revision": revision})
        else:
            # Check all bound listeners even when Chrome is intentionally stopped.
            bound = {w["proxy_id"] for w in snapshot["workers"]}
            for node in nodes:
                if node.id in bound and (await self.checker.inspect(node))["network"] != "ok":
                    raise ControlError("绑定节点出口验证失败")

    async def apply(self, key: str, payload: dict) -> dict:
        old_revision, old = await self.repo.revision()
        if old_revision != payload["expected_version"]:
            raise ControlError("配置已变化，不能应用旧预览")
        if configuration_drift(old_revision, old) and not payload.get("accept_drift"):
            raise ControlError("检测到外部配置变更，请导入并确认接管后再应用")
        revision, candidate = await self.repo.revision(payload["revision_id"])
        candidate = apply_bindings(candidate, payload.get("bindings", {}))
        if payload.get("bindings"):
            revision = await self.repo.create_revision(candidate, old_revision)
        stage = PRIVATE / "staging" / key
        write_mihomo([Node.restore(n) for n in candidate["nodes"]], stage)
        await self.processes.validate(stage)
        running = await self.drain(key)
        if await self.cancelled(key):
            if running:
                await self.processes.boss("resume", {"owner": key})
            raise OperationCancelled()
        old_proxy_state = read_json(RUNTIME / "proxy-state.json", {})
        atomic_json(self.journal, {"operation_id": key, "old_revision": old_revision, "new_revision": revision,
                                  "old_proxy_state": old_proxy_state})
        committed = False
        try:
            await self.repo.progress(key, "applying")
            await self.install(revision, candidate, key, running)
            await self.repo.progress(key, "committing")
            await self.repo.commit_revision(revision, old_revision)
            committed = True
            if running:
                await self.processes.boss("resume", {"owner": key})
            self.journal.unlink(missing_ok=True)
            return {"revision": revision, "message": "配置已应用" if running else "代理配置已应用，worker 下次启动生效"}
        except Exception:
            # A commit acknowledgement can be lost: consult DB before rolling back.
            state = await self.repo.state()
            if committed or state["active_revision"] == revision:
                raise ControlError("配置已提交但恢复接单尚未确认，请重试恢复")
            await self.repo.progress(key, "rolling_back")
            atomic_json(RUNTIME / "proxy-state.json", old_proxy_state)
            await self.install(old_revision, old, key, running)
            if running:
                await self.processes.boss("resume", {"owner": key})
            self.journal.unlink(missing_ok=True)
            raise ControlError("应用失败，旧配置已恢复")

    async def check(self, key: str, payload: dict) -> dict:
        _, snapshot = await self.repo.revision(payload.get("revision_id"))
        nodes = [Node.restore(n) for n in snapshot["nodes"] if not payload.get("node_ids") or n["id"] in payload["node_ids"]]
        if not nodes:
            raise ControlError("没有选中可检测的节点")
        await self.repo.progress(key, "checking", {"completed": 0, "total": len(nodes)})
        staged, directory = await self.checker.stage(key, nodes)
        results: dict[str, dict] = {}
        semaphore = asyncio.Semaphore(5)
        progress_lock = asyncio.Lock()
        try:
            async def inspect(node: Node):
                async with semaphore:
                    if await self.cancelled(key):
                        return
                    result = await self.checker.inspect(node, target=payload.get("target", False))
                    async with progress_lock:
                        results[node.id] = result
                        await self.repo.progress(key, "checking", {"completed": len(results), "total": len(nodes)})
            tasks = [asyncio.create_task(inspect(n)) for n in staged]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            outage = bool(results) and not any(r["network"] == "ok" for r in results.values()) and not await self.checker.endpoints_available()
            previous = await self.repo.latest_checks()
            evidence = {}
            for node in nodes:
                if node.id not in results:
                    continue
                result = results[node.id]
                prev = previous.get(node.id, {})
                if prev.get("fingerprint") != node.fingerprint:
                    prev = {}
                success = result["network"] == "ok"
                result["success_streak"] = (prev.get("success_streak", 0) + 1) if success else 0
                result["failure_streak"] = 0 if success or outage else prev.get("failure_streak", 0) + 1
                result["network_state"] = ("healthy" if result["success_streak"] >= 2 else "unhealthy" if result["failure_streak"] >= 2 else prev.get("network_state", "unknown"))
                if outage:
                    result["error"] = "check_service_unavailable"
                await self.repo.save_check(key, node, result)
                evidence[node.id] = {**result, "fingerprint": node.fingerprint}
            # Candidates must never change production health until applied.
            if not payload.get("revision_id"):
                try:
                    await self.processes.boss("evidence", {"evidence": evidence})
                except (ControlError, httpx.HTTPError):
                    pass
            if await self.cancelled(key):
                raise OperationCancelled()
            return {"completed": len(results), "total": len(nodes), "check_service_unavailable": outage}
        finally:
            await asyncio.to_thread(self.processes.stop, "mihomo", directory)
            expected_parent = (PRIVATE / "checks").resolve()
            if directory.resolve().parent == expected_parent and directory.name == key:
                await asyncio.to_thread(shutil.rmtree, directory, True)

    async def service(self, key: str, payload: dict) -> dict:
        name, action = payload["name"], payload["action"]
        if name.startswith("worker:"):
            result = await self.processes.boss("worker", {"worker_id": name[7:], "action": action})
            if result is None:
                raise ControlError("BOSS 服务未运行")
            return {"message": "worker 状态已更新"}
        if name not in {"environment", "mihomo", "boss"} or action not in {"start", "stop", "restart"}:
            raise ControlError("服务操作无效")
        if action in {"stop", "restart"}:
            running = await self.drain(key)
            await self.repo.progress(key, "stopping")
            if running:
                # The collector owns Chrome; stop only after all underlying work drains.
                await self.processes.boss("stop-workers", {"owner": key})
                await asyncio.to_thread(self.processes.stop, "boss")
                atomic_json(RUNTIME / "maintenance.json", {"maintenance": False, "owner": None})
            if name in {"environment", "mihomo"}:
                await asyncio.to_thread(self.processes.stop, "mihomo")
        if action in {"start", "restart"}:
            await self.repo.progress(key, "starting")
            revision, snapshot = await self.repo.revision()
            if not self.processes.find("mihomo"):
                # No live collector may have its network replaced underneath it.
                if await self.processes.boss():
                    raise ControlError("请先停止采集环境，再启动托管代理")
                write_mihomo([Node.restore(n) for n in snapshot["nodes"]], MIHOMO)
                await self.processes.validate(MIHOMO)
                legacy = ROOT / "static/proxy/mihomo-boss"
                await asyncio.to_thread(self.processes.stop, "mihomo", legacy)
                await self.processes.reload_mihomo()
                atomic_json(ACTIVE, active_document(revision, snapshot))
            if name in {"environment", "boss"}:
                await asyncio.to_thread(self.processes.spawn, "boss")
                await self.processes.ready("boss", timeout=120)
                status = await self.processes.boss()
                if status and status["maintenance"] and status.get("owner") == key:
                    await self.processes.boss("resume", {"owner": key})
        return {"message": "服务操作完成"}

    async def patrol(self) -> None:
        while not self.stopping:
            await asyncio.sleep(600 + random.uniform(-30, 30))
            try:
                state = await self.repo.state()
                if state["operation_id"] or not state["settings"].get("auto_checks", True):
                    continue
                key = await self.repo.reserve("check", {"target": False})
                self.launch(key)
            except Exception:
                continue
