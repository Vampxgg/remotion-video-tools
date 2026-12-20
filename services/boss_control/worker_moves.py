"""Single-worker operations. Only the collector owns Chrome and the lease journal."""
import asyncio
import ipaddress
import time
from uuid import uuid4

from .types import ControlError


def exit_probe(config):
    from services.boss_worker_reconciler import _probe_egress_ip
    try:
        ip = str(ipaddress.ip_address(_probe_egress_ip(config.browser_host_port)))
    except ValueError as exc:
        raise ControlError("浏览器出口探测失败") from exc
    return {"ip": ip, "checked_at": time.time()}


async def observe(client, report=None):
    manager = client.runtime_manager
    if not manager or not hasattr(manager, "observe"):
        return
    client._browser_monitor = True
    results = {w["worker_id"]: w for w in (report or {}).get("workers", [])}

    async def inspect(worker):
        key = worker.worker_id
        if key in client._switching or key in client._recovering:
            return
        try:
            snap = await asyncio.to_thread(manager.observe, client._runtime_config_for_worker(worker),
                                           worker.proxy_id, worker.chrome_proxy_server)
        except Exception:
            snap = {"observed_at": time.time(), "devtools_ok": False}
        with client._lock:
            if worker is not client._find_worker(key) or key in client._switching or key in client._recovering:
                return
            old = client._runtime_snapshot.get(key, {})
            if old.get("pid") == snap.get("pid") and snap.get("matched"):
                snap["exit"] = old.get("exit")
            elif old:
                client._unverified.add(key)
            if not snap.get("devtools_ok"):
                client._unverified.add(key)
            item = results.get(key, {})
            if item.get("egress_ip") and item.get("chrome_pid") == snap.get("pid"):
                snap["exit"] = {"ip": item["egress_ip"], "checked_at": time.time()}
            client._runtime_snapshot[key] = snap

    await asyncio.gather(*(inspect(w) for w in client.workers))
    pool = client._proxy_pool
    if pool and report is not None:
        # Startup reconciliation uses the durable old lease for any uncommitted move.
        for key, move in list(pool.moves.items()):
            snap = client._runtime_snapshot.get(key, {})
            if snap.get("matched") and snap.get("devtools_ok") and snap.get("exit"):
                pool.finish_move(key, move["owner"])
            else:
                pool.move_phase(key, "attention")


def ready(client, key):
    worker = client._find_worker(key)
    return bool(worker and not client._in_flight.get(key) and key not in client._recovering
                and not getattr(worker, "has_pending_execution", False)
                and not client.verification_in_progress(key))


def prepare(client, key, owner, action, target, automatic=False):
    pool = client._proxy_pool
    worker = client._find_worker(key)
    if not pool or not worker or not client.runtime_manager:
        raise ControlError("需要托管的浏览器和代理池")
    if key in client._switching or getattr(client, "_control_paused", False):
        raise ControlError("节点忙碌或正在维护")
    old = pool.restored_lease(key)
    if not old or worker.proxy_id != old.proxy_id:
        raise ControlError("当前租约与 Worker 不一致")
    try:
        lease = pool.reserve_move(key, owner, target if action == "switch" else old.proxy_id,
                                  automatic=automatic)
    except ValueError as exc:
        raise ControlError(str(exc)) from exc
    client._switching[key] = {"owner": owner, "phase": "waiting_idle", "action": action,
                              "target": lease.proxy_id}
    return lease


def cancel(client, key, owner):
    switch = client._switching.get(key)
    if switch and switch["owner"] == owner and switch["phase"] == "waiting_idle":
        client._proxy_pool.finish_move(key, owner, outcome="cancelled")
        del client._switching[key]


async def execute(client, key, owner, *, automatic=False, cooldown=0):
    pool = client._proxy_pool
    switch = client._switching.get(key)
    if not switch or switch["owner"] != owner or switch["phase"] != "waiting_idle":
        raise ControlError("切换归属已变化")
    if not automatic and not ready(client, key):
        raise ControlError("节点仍有任务")
    old_worker = client._find_worker(key)
    config = client._runtime_config_for_worker(old_worker)
    manager = client.runtime_manager
    old = pool.restored_lease(key)
    target = pool._entries[switch["target"]].to_lease()
    action = switch["action"]

    async def restart(lease):
        snap = await asyncio.to_thread(manager.restart_worker, config, proxy_id=lease.proxy_id,
                                       chrome_proxy_server=lease.chrome_proxy_server) or {}
        if hasattr(manager, "observe"):
            snap = await asyncio.to_thread(manager.observe, config, lease.proxy_id, lease.chrome_proxy_server)
            if not snap.get("matched") or not snap.get("devtools_ok"):
                raise ControlError("Chrome 调试端口、代理参数或进程归属异常")
            snap["exit"] = await asyncio.to_thread(exit_probe, config)
        if snap.get("devtools_ok") is False:
            raise ControlError("Chrome 调试端口未恢复")
        return client._worker_factory(old_worker, lease), snap

    def install(worker, snap):
        client._replace_worker(key, worker)
        client._runtime_snapshot[key] = snap
        client._unverified.add(key)

    if action == "check_exit":
        switch["phase"] = "checking_exit"
        outcome = "failed"
        try:
            snap = await asyncio.to_thread(manager.observe, config, old.proxy_id, old.chrome_proxy_server)
            if not snap.get("matched") or not snap.get("devtools_ok"):
                raise ControlError("浏览器归属或调试端口异常")
            snap["exit"] = await asyncio.to_thread(exit_probe, config)
            client._runtime_snapshot[key] = snap
            outcome = "checked"
            return {"message": "已检查浏览器出口", "exit": snap["exit"]}
        finally:
            pool.finish_move(key, owner, outcome=outcome)
            del client._switching[key]

    switch["phase"] = "restarting"
    try:
        pool.move_phase(key, "restarting")
    except Exception:
        switch["phase"] = "waiting_idle"
        raise
    try:
        if hasattr(old_worker, "shutdown"):
            await old_worker.shutdown()
        new_worker, snap = await restart(target)
        pool.finish_move(key, owner, commit=True, cooldown=cooldown)
    except Exception as exc:
        switch["phase"] = "rolling_back"
        try:
            restored, snap = await restart(old)
            install(restored, snap)
            pool.finish_move(key, owner)
        except Exception:
            pool.move_phase(key, "attention")
            client._unverified.add(key)
            raise ControlError("浏览器回滚未确认，已隔离节点并保留预留，请恢复运行环境") from exc
        finally:
            client._switching.pop(key, None)
        reason = str(exc) if isinstance(exc, (ControlError, ValueError)) else type(exc).__name__
        raise ControlError(f"{reason}，已恢复原租约，节点需复验") from exc
    install(new_worker, snap)
    client._previous_proxy_id[key] = old.proxy_id
    client._last_recovery_error.pop(key, None)
    del client._switching[key]
    result = {"message": "浏览器已重启" if action == "restart" else "代理切换成功",
              "before": old.proxy_id, "after": target.proxy_id}
    if automatic:
        # The collecting coroutine still owns its slot and recovery guard.
        if hasattr(new_worker, "probe_ready"):
            await new_worker.probe_ready()
        with client._lock:
            client._unverified.discard(key)
            client._record_health_locked(key, state="candidate", reason_kind=None, error=None, retry_at=0)
    else:
        state = client.begin_verification(worker_id=key)[key]
        if client.verification_in_progress(key):
            result["verification_id"] = state["verification"]["operation_id"]
        else:
            result["reason"] = state["unavailable_reason"]
            result["message"] += "，保留原接单限制"
    return result


async def recover(client, key, seconds):
    owner = uuid4().hex
    prepare(client, key, owner, "switch", None, automatic=True)
    await execute(client, key, owner, automatic=True, cooldown=seconds)
