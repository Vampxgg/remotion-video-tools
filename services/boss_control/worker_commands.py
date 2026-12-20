"""Control-plane previews contain public data only. 2926 rechecks them before mutation."""
import asyncio
import hashlib
import json
import time

from .files import ACTIVE, PRIVATE, active_document, atomic_json, configuration_drift, read_json
from .types import ControlError
from . import worker_moves


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def preview(snapshot, runtime, key, action, target=None):
    if not runtime or runtime.get("control_version") != 2:
        raise ControlError("BOSS 服务未运行或管理接口需要升级")
    if runtime["maintenance"]:
        raise ControlError("服务正在维护")
    expected = {w["worker_id"]: w["proxy_id"] for w in snapshot["workers"]}
    workers = runtime["workers"]
    if key not in expected or key not in workers:
        raise ControlError("Worker 不存在或未运行")
    node = workers[key]
    changes = {}
    warning = None
    if action == "bindings":
        owners = {p: k for k, p in expected.items()}
        current = key
        while current and current not in changes:
            item = workers.get(current)
            if (not item or item["binding_state"] in {"inconsistent", "switching"}
                    or ("browser_unavailable" in item["blockers"])):
                raise ControlError("关联节点租约未确认")
            actual = item["proxy_id"]
            if runtime["proxy_states"].get(actual, {}).get("lease_worker_id") != current:
                raise ControlError("关联代理归属异常")
            changes[current] = actual
            current = owners.get(actual)
        if len(set({**expected, **changes}.values())) != len(expected):
            raise ControlError("保存后期望代理重复")
    elif action == "switch":
        info = runtime["proxy_states"].get(target)
        if not info or not info["enabled"]:
            raise ControlError("请选择已启用的代理")
        if target != node["proxy_id"]:
            if info["state"] != "available" or info.get("reserved_by") or not info.get("health_checked"):
                raise ControlError("目标代理未通过检测、已被占用、被预留或正在冷却")
            if node["binding_state"] in {"inconsistent", "switching"}:
                raise ControlError("当前绑定异常或切换中，请先恢复浏览器")
        other = next((k for k,v in expected.items() if k != key and v == target), None)
        if other:
            warning = f"该节点是 {other} 的期望代理，本次只修改运行租约"
    involved = changes or {key: target or node["proxy_id"]}
    rows = [{"worker_id": k, "expected": expected[k], "before": workers[k]["proxy_id"],
             "after": p, "lease_version": workers[k]["lease_version"],
             "fingerprint": runtime["proxy_states"].get(p, {}).get("fingerprint")} for k,p in involved.items()]
    token = digest([action, key, runtime["revision"], node["instance_id"], rows])
    return {"preview_token": token, "changes": rows, "bindings": changes, "warning": warning,
            "expected_version": runtime["revision"], "before": node["proxy_id"]}


def checked(runtime, command):
    if command["expected_version"] != runtime["revision"]:
        raise ControlError("运行版本已变化")
    document = read_json(ACTIVE, {})
    if document.get("revision") != runtime["revision"]:
        raise ControlError("活动配置与运行版本不同")
    result = preview(document["snapshot"], runtime, command["worker_id"], command["action"], command.get("proxy_id"))
    if result["preview_token"] != command["preview_token"]:
        raise ControlError("租约或 Worker 实例已变化，请重新预览")
    return result


async def runtime_command(runtime, owner, step, command):
    client = runtime.client()
    pool = client._proxy_pool
    key = command["worker_id"]
    action = command["action"]
    if step == "adopt":
        document = read_json(ACTIVE)
        if not pool or pool.frozen not in (None, owner) or pool.moves:
            raise ControlError("仍有租约事务，稍后重试")
        if runtime.revision not in command["versions"] or document["revision"] not in command["versions"]:
            raise ControlError("绑定版本不匹配")
        pool._revision = document["revision"]
        pool._save_state()
        runtime.revision = document["revision"]
        client._expected = {w["worker_id"]:w["proxy_id"] for w in document["snapshot"]["workers"]}
        pool.frozen = None
        return {"revision": runtime.revision}
    if step == "release":
        if pool and pool.frozen == owner:
            pool.frozen = None
        worker_moves.cancel(client, key, owner)
        return {"ok": True}
    if step == "prepare":
        result = checked(runtime.status(), command)
        if action == "bindings":
            if not pool or pool.moves or pool.frozen not in (None, owner):
                raise ControlError("仍有租约事务，稍后重试")
            pool.frozen = owner
            return result
        if action in {"pause", "resume", "verify"}:
            return await runtime.worker_action(key, action)
        if action == "switch" and command["proxy_id"] == result["before"]:
            return {"unchanged": True, "message": "当前已使用该代理"}
        worker_moves.prepare(client, key, owner, action, command.get("proxy_id"))
    if step == "execute":
        return await worker_moves.execute(client, key, owner)
    return {"ready": worker_moves.ready(client, key)}


class WorkerCommands:
    async def command(self, owner, step, payload):
        result = await self.processes.boss("worker-command", {"owner": owner, "action": step, "command": payload})
        if result is None:
            raise ControlError("BOSS 服务未运行")
        return result

    async def worker_job(self, owner, payload):
        from .manager import OperationCancelled
        action = payload["action"]
        if await self.cancelled(owner):
            raise OperationCancelled()
        if action in {"pause", "resume", "verify"}:
            await self.repo.progress(owner, "requesting")
        try:
            result = await self.command(owner, "prepare", payload)
        except Exception:
            await self.command(owner, "release", payload)
            raise
        if result.get("unchanged"):
            return result
        if action in {"pause", "resume"}:
            return {"message": "已暂停接单" if action == "pause" else "已解除暂停"}
        if action == "verify":
            if not result["accepted"]:
                await self.repo.progress(owner, "rejected", result)
                raise ControlError("验证未启动 · " + str(result["reason"]))
            result["message"] = "验证已受理"
        else:
            try:
                await self.repo.progress(owner, "waiting_idle")
                deadline = time.monotonic() + 300
                while not result["ready"]:
                    op = await self.repo.operation(owner)
                    if op.cancel_requested:
                        raise OperationCancelled()
                    if time.monotonic() >= deadline:
                        await self.repo.progress(owner, "waiting_timeout", {"message": "等待超时，可继续或取消"}, status="waiting")
                        while (await self.repo.operation(owner)).phase == "waiting_timeout":
                            if await self.cancelled(owner):
                                raise OperationCancelled()
                            await asyncio.sleep(1)
                        deadline = time.monotonic() + 300
                    await asyncio.sleep(.5)
                    result = await self.command(owner, "poll", payload)
                if await self.cancelled(owner):
                    raise OperationCancelled()
                await self.repo.progress(owner, "checking_exit" if action == "check_exit" else "restarting")
                result = await self.command(owner, "execute", payload)
            finally:
                await self.command(owner, "release", payload)
        if result.get("verification_id"):
            await self.repo.progress(owner, "verifying", result)
            while True:
                sample = await self.processes.boss()
                node = (sample or {}).get("workers", {}).get(payload["worker_id"], {})
                last = node.get("last_verification") or {}
                if last.get("operation_id") == result["verification_id"]:
                    result["verification"] = last
                    if last["state"] == "candidate":
                        result["message"] = ("验证通过" if action == "verify" else result["message"] + "，验证通过") + "，待业务确认"
                    elif action == "verify":
                        await self.repo.progress(owner, "verification_failed", result)
                        raise ControlError("账号验证失败 · " + str(last["reason_kind"]))
                    else:
                        result["message"] += "，账号不可用"
                    break
                if node.get("verification", {}).get("operation_id") != result["verification_id"] or node.get("execution") not in {"verifying", "draining"}:
                    raise ControlError("未确认验证结果，请刷新节点")
                await asyncio.sleep(.5)
        return result

    @property
    def binding_journal(self):
        return PRIVATE / "bindings-journal.json"

    async def resolve_bindings(self, doc):
        revision, snapshot = await self.repo.revision()
        if revision not in doc["versions"]:
            raise ControlError("绑定版本已变化，需要人工确认")
        atomic_json(ACTIVE, active_document(revision, snapshot))
        await self.command(doc["owner"], "adopt", doc)
        self.binding_journal.unlink(missing_ok=True)
        return revision

    async def save_bindings(self, owner, payload):
        from .manager import apply_bindings
        old, snapshot = await self.repo.revision()
        if configuration_drift(old, snapshot):
            raise ControlError("运行配置被外部修改")
        try:
            if await self.cancelled(owner):
                from .manager import OperationCancelled
                raise OperationCancelled()
            await self.repo.progress(owner, "preparing")
            result = await self.command(owner, "prepare", payload)
            candidate = apply_bindings(snapshot, result["bindings"])
            new = await self.repo.create_revision(candidate, old)
            doc = {"owner": owner, "versions": [old,new], "worker_id": payload["worker_id"], "action": "bindings"}
            atomic_json(self.binding_journal, doc)
            await self.repo.progress(owner, "committing", result)
            try:
                await self.repo.commit_revision(new, old)
            except Exception:
                if (await self.repo.state())["active_revision"] != new:
                    await self.resolve_bindings(doc)
                    raise ControlError("期望配置保存失败，保留原版本")
            await self.resolve_bindings(doc)
            return {"message": "期望配置已保存，运行租约未改变", "revision": new, **result}
        finally:
            if not self.binding_journal.exists():
                await self.command(owner, "release", payload)
