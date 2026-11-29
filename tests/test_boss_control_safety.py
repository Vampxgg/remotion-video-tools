import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.boss_control.checks import classify_target, parse_ip
from services.boss_control.manager import Manager, OperationCancelled, apply_bindings
from services.boss_control.types import ControlError
from services.boss_proxy_pool import BossProxyPool


@pytest.mark.parametrize("body", ['<html>error</html>', '{"origin":"1.2.3.4, 5.6.7.8"}', '{"ip":"not an ip"}', '{}'])
def test_invalid_probe_response_cannot_become_egress(body):
    assert parse_ip(body) is None


def test_ipv6_and_target_classification():
    assert parse_ip('{"ip":"2001:db8::1"}') == "2001:db8::1"
    assert classify_target(200, "", "captcha") == "verification"
    assert classify_target(200, "", "arbitrary 200 page") == "unknown"
    assert classify_target(302, "https://www.zhipin.com/login", "") == "login"


def test_binding_validation_rejects_removed_disabled_or_shared_proxy():
    snapshot = {"nodes": [{"id": "one", "enabled": True}, {"id": "two", "enabled": False}],
                "workers": [{"worker_id": "a", "proxy_id": "one"}, {"worker_id": "b", "proxy_id": "two"}]}
    with pytest.raises(ControlError):
        apply_bindings(snapshot, {})
    with pytest.raises(ControlError):
        apply_bindings(snapshot, {"b": "one"})


def test_proxy_cooldown_and_lease_survive_restart_but_revision_changes_binding(tmp_path):
    entries = [{"proxy_id": "a", "local_proxy_url": "http://127.0.0.1:18081", "fingerprint": "one"},
               {"proxy_id": "b", "local_proxy_url": "http://127.0.0.1:18082", "fingerprint": "two"}]
    pool = BossProxyPool(entries, state_path=tmp_path/'state.json', revision="v1")
    pool.lease_for_worker("worker", requested_proxy_id="b")
    pool.mark_cooldown("a", reason="limited", seconds=120)
    restored = BossProxyPool(entries, state_path=tmp_path/'state.json', revision="v1")
    assert restored.restored_lease("worker").proxy_id == "b"
    assert restored.status()["a"]["cooldown_remaining_seconds"] > 100
    changed = BossProxyPool(entries, state_path=tmp_path/'state.json', revision="v2")
    assert changed.restored_lease("worker") is None
    assert changed.status()["a"]["state"] == "cooldown"


def test_stale_health_cannot_restore_replaced_connection():
    pool = BossProxyPool([{"proxy_id": "a", "local_proxy_url": "http://127.0.0.1:18081", "fingerprint": "new"}])
    pool.update_evidence({"a": {"fingerprint": "old", "network_state": "unhealthy", "egress_ip": "1.2.3.4"}})
    assert pool.status()["a"]["state"] == "available"
    assert pool.status()["a"]["egress_ip"] is None


@pytest.mark.asyncio
async def test_drain_never_returns_while_underlying_work_is_running():
    class Repo:
        async def progress(self, *args, **kwargs): pass
        async def operation(self, key): return SimpleNamespace(cancel_requested=False)
    class Processes:
        def __init__(self): self.idle = False; self.paused = False
        async def boss(self, action="status", payload=None):
            if action == "pause": self.paused = True
            return {"idle": self.idle, "owner": "op" if self.paused else None}
    processes = Processes()
    manager = Manager(Repo(), processes)
    task = asyncio.create_task(manager.drain("op"))
    await asyncio.sleep(.05)
    assert not task.done()
    processes.idle = True
    assert await asyncio.wait_for(task, 2) is True


@pytest.mark.asyncio
async def test_cancel_during_drain_resumes_without_mutating_configuration():
    calls = []
    class Repo:
        async def progress(self, *args, **kwargs): pass
        async def operation(self, key): return SimpleNamespace(cancel_requested=True)
    class Processes:
        async def boss(self, action="status", payload=None):
            calls.append(action)
            return {"idle": False, "owner": "op"}
    with pytest.raises(OperationCancelled):
        await Manager(Repo(), Processes()).drain("op")
    assert calls == ["status", "pause", "resume"]


def test_session_one_time_token_csrf_and_static_isolation(tmp_path, monkeypatch):
    import api.boss_control as api
    from services.boss_control.files import atomic_json
    import time
    monkeypatch.setattr(api, "RUNTIME", tmp_path)
    atomic_json(tmp_path / "bootstrap.json", {"token": "test-token", "expires": time.time()+60})
    app = api.create_app(start_background=False)
    with TestClient(app) as client:
        assert client.get('/api/control/v1/proxies').status_code == 401
        login = client.post('/api/control/v1/session', json={"token": "test-token"})
        assert login.status_code == 200
        assert client.post('/api/control/v1/session', json={"token": "test-token"}).status_code == 401
        assert client.post('/api/control/v1/checks', json={}).status_code == 403
        assert client.post('/api/control/v1/checks', json={}, headers={"Origin": "https://evil.example", "x-csrf-token": login.json()['csrf']}).status_code == 403
        assert client.get('/assets/../secrets/boss-control/service-key').status_code == 404
        assert client.get('/').status_code == 200
        assert client.get('/assets/js/app.js').status_code == 200
