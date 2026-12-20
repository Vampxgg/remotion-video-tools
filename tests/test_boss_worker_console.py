import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from services.boss_control import worker_moves as moves
from services.boss_control import worker_commands as commands
from services.boss_control.boss_runtime import BossRuntime
from services.boss_control.types import ControlError
from services.boss_proxy_pool import BossProxyPool
from services.boss_zhipin_client import BossWorkerPoolClient


class Browser:
    def __init__(self, key, proxy):
        self.worker_id = self.profile_id = key
        self.proxy_id = proxy
        self.chrome_proxy_server = proxy
        self._browser_host_port = "127.0.0.1:990" + str(1 if key == "a" else 2)
        self.gate = None

    async def probe_ready(self):
        if self.gate:
            await self.gate.wait()

    async def scrape_many(self):
        if self.gate:
            await self.gate.wait()
        return {"summary": {}}


class Chrome:
    def __init__(self):
        self.calls = []
        self.broken = set()

    def restart_worker(self, config, *, proxy_id, chrome_proxy_server):
        self.calls.append((config.worker_id, proxy_id))
        if proxy_id in self.broken:
            raise RuntimeError("fixture failure")
        return {"devtools_ok": True}

    def observe(self, config, proxy_id, chrome_proxy_server):
        return dict(matched=True, pid=500 + len(self.calls), observed_at=time.time(), devtools_ok=True)


@pytest.fixture
def env(tmp_path, monkeypatch):
    entries = [dict(proxy_id=k, local_proxy_url=f"http://127.0.0.1:{18080+i}",
                    chrome_proxy_server=k, fingerprint=k) for i,k in enumerate("xyzw")]
    path = tmp_path / "state.json"
    proxies = BossProxyPool(entries, state_path=path, revision="r1")
    proxies.update_evidence({k: {"fingerprint":k, "network_state":"healthy"} for k in "xyzw"})
    for k, p in zip("ab","xy"):
        proxies.lease_for_worker(k, requested_proxy_id=p)
    manager = Chrome()
    pool = BossWorkerPoolClient([Browser("a","x"), Browser("b","y")], proxy_pool=proxies,
        runtime_manager=manager, worker_factory=lambda w,l: Browser(w.worker_id,l.proxy_id))
    pool._control_disabled = set()
    pool._expected = {"a":"y","b":"w"}
    pool._runtime_snapshot["b"] = {"pid":123,"devtools_ok":True,"observed_at":time.time()}
    proxies.mark_cooldown("w",reason="prior",seconds=120)
    runtime = BossRuntime()
    runtime.client = lambda: pool
    runtime.maintenance = False
    runtime.revision = "r1"
    snapshot = {"nodes":[dict(id=k, enabled=True) for k in "xyzw"],
                "workers":[{"worker_id":"a","proxy_id":"y"},{"worker_id":"b","proxy_id":"w"}]}
    monkeypatch.setattr(moves, "exit_probe", lambda c:dict(ip="192.0.2.1",checked_at=time.time()))
    return SimpleNamespace(pool=pool, runtime=runtime, chrome=manager, snapshot=snapshot,
                           proxies=proxies, path=path, entries=entries)


@pytest.mark.asyncio
async def test_switch_while_other_worker_collects_and_its_expected_node_cools(env):
    p = env.pool
    b = p.workers[1]
    b.gate = asyncio.Event()
    p._cursor = 1
    job = asyncio.create_task(p.scrape_many())
    await asyncio.sleep(0)
    moves.prepare(p, "a","one","switch","z")
    assert p.worker_status()["b"]["in_flight"] == 1
    result = await moves.execute(p,"a","one")
    assert result["verification_id"]
    await asyncio.gather(*p._verification_tasks.values())
    assert p.worker_status()["a"]["account_state"] == "candidate"
    assert p.worker_status()["b"]["chrome_pid"] == 123
    assert p.workers[1] is b and b.proxy_id == "y" and not job.done()
    assert env.chrome.calls == [("a","z")]
    assert env.proxies.status()["x"]["state"] == "available"
    assert BossProxyPool(env.entries, state_path=env.path, revision="r1").restored_lease("a").proxy_id == "z"
    b.gate.set()
    result = await job
    assert result["summary"]["worker_status"]["b"]["can_accept"]
    await p.scrape_many()
    assert p.worker_status()["a"]["account_state"] == "healthy"


@pytest.mark.asyncio
@pytest.mark.parametrize("state",["paused","login_required","account_restricted","cooldown"])
async def test_isolation_survives_move(env,state):
    p = env.pool
    if state == "paused":
        p._control_disabled.add("a")
    elif state == "cooldown":
        p._record_cooldown("a", seconds=60, reason="temporary")
    else:
        p._record_login_required("a", reason="code=32" if state=="account_restricted" else "登录")
    moves.prepare(p,"a","owner","switch","z")
    result = await moves.execute(p,"a","owner")
    assert not result.get("verification_id")
    assert state in p.worker_status()["a"]["blockers"]
    assert not p.worker_status()["a"]["can_accept"]
    if state == "paused":
        accepted = await env.runtime.worker_action("a","verify")
        again = await env.runtime.worker_action("a","verify")
        assert accepted["started"] and not again["started"]
        assert accepted["verification_id"] == again["verification_id"]
        await asyncio.gather(*p._verification_tasks.values())
        assert p.worker_status()["a"]["paused"]


@pytest.mark.asyncio
@pytest.mark.parametrize("double",[True,False])
async def test_move_rolls_back_or_quarantines(env,double):
    p = env.pool
    env.chrome.broken = {"z","x"} if double else {"z"}
    moves.prepare(p,"a","owner","switch","z")
    with pytest.raises(ControlError):
        await moves.execute(p,"a","owner")
    assert p.worker_status()["b"]["can_accept"]
    assert p.workers[0].proxy_id == "x"
    assert env.proxies.status()["z"]["reserved_by"] == ("a" if double else None)
    assert not p.worker_status()["a"]["can_accept"]


@pytest.mark.asyncio
async def test_restart_interrupted_move_and_concurrent_reservation(env):
    p = env.pool
    moves.prepare(p,"a","1","switch","z")
    with pytest.raises(ControlError):
        moves.prepare(p,"b","2","switch","z")
    p._proxy_pool = BossProxyPool(env.entries, state_path=env.path, revision="r1")
    p._switching.clear()
    assert p._proxy_pool.status()["z"]["reserved_by"] == "a"
    await moves.observe(p, {"workers":[{"worker_id":"a","chrome_pid":500,"egress_ip":"192.0.2.1"}]})
    assert not p._proxy_pool.moves and p._proxy_pool.restored_lease("a").proxy_id=="x"


def test_capacity_and_paused_account_reason(env):
    p = env.pool
    p._control_disabled.add("a")
    p._record_login_required("a", reason="code=32")
    p._source_guard = lambda: (True,None,10,None)
    sample = p.health_sample()
    assert sample["capacity"] == env.runtime.status()["capacity"] == dict(total=2,busy=0,dispatchable=0,unavailable=2)
    assert sample["workers"]["a"]["blockers"] == ["source_cooldown","paused","account_restricted"]
    assert not p._acquire_worker(exclude=set())


def test_linked_preview_and_stale_token(env):
    result = commands.preview(env.snapshot,env.runtime.status(),"b","bindings")
    assert result["bindings"] == {"a":"x","b":"y"}
    env.proxies.versions["b"]=1
    assert result["preview_token"] != commands.preview(env.snapshot,env.runtime.status(),"b","bindings")["preview_token"]


@pytest.mark.asyncio
async def test_binding_commit_no_restarts(env,tmp_path,monkeypatch):
    from services.boss_control.manager import Manager
    active = tmp_path/"active.json"
    monkeypatch.setattr(commands,"PRIVATE",tmp_path)
    monkeypatch.setattr(commands,"ACTIVE",active)
    monkeypatch.setattr(commands,"configuration_drift",lambda *args:False)
    monkeypatch.setattr(commands,"active_document",lambda r,s:{"revision":r,"snapshot":s})
    commands.atomic_json(active,{"revision":"r1","snapshot":env.snapshot})
    class Repo:
        rev = "r1"
        async def revision(self):return self.rev,env.snapshot if self.rev=="r1" else self.new
        async def create_revision(self,snapshot,old):
            self.new=snapshot
            return "r2"
        async def commit_revision(self,new,old):self.rev=new
        async def progress(self,*args):pass
        async def operation(self,key):return SimpleNamespace(cancel_requested=False)
    class Processes:
        async def boss(self,action,payload):
            return await commands.runtime_command(env.runtime,payload["owner"],payload["action"],payload["command"])
    manager=Manager(Repo(),processes=Processes())
    plan=commands.preview(env.snapshot,env.runtime.status(),"b","bindings")
    before=env.pool.workers
    await manager.save_bindings("op",dict(plan,worker_id="b",action="bindings"))
    assert before==env.pool.workers and not env.chrome.calls
    assert env.runtime.revision==json.loads(env.path.read_text())["revision"]=="r2"
    assert env.pool._expected=={"a":"x","b":"y"}
    assert not manager.binding_journal.exists()


@pytest.mark.asyncio
async def test_probe_failure_after_commit_keeps_new_lease(env):
    from services.boss_zhipin_client import BossAccessLimitedError
    class BadLogin(Browser):
        async def probe_ready(self):
            raise BossAccessLimitedError("用户未登录")
    env.pool._worker_factory=lambda w,l:BadLogin(w.worker_id,l.proxy_id)
    moves.prepare(env.pool,"a","op","switch","z")
    result=await moves.execute(env.pool,"a","op")
    await asyncio.gather(*env.pool._verification_tasks.values())
    a=env.pool.worker_status()["a"]
    assert a["account_state"]=="login_required" and a["proxy_id"]=="z"
    assert a["last_verification"]["operation_id"]==result["verification_id"]
    assert env.proxies.restored_lease("a").proxy_id=="z"


@pytest.mark.asyncio
async def test_cancel_wait_and_expired_cooldown(env):
    env.pool._in_flight["a"]=1
    moves.prepare(env.pool,"a","op","switch","z")
    assert not moves.ready(env.pool,"a")
    moves.cancel(env.pool,"a","op")
    assert not env.proxies.moves and not env.pool._switching and not env.chrome.calls
    env.pool._release_worker("a")
    env.pool._record_cooldown("a",seconds=1,reason="test")
    env.pool._cooldown_until["a"]=0
    env.proxies._entries["x"].cooldown_until=0
    state=env.pool.worker_status()["a"]
    assert state["can_accept"] and state["state"]!="cooldown"


@pytest.mark.asyncio
async def test_wrong_chrome_binding_blocks_claim_and_validation(env):
    env.chrome.observe=lambda *a:dict(matched=False,devtools_ok=False,observed_at=time.time())
    await moves.observe(env.pool)
    assert env.pool._acquire_worker(exclude=set()) is None
    result=await env.runtime.worker_action("a","verify")
    assert not result["accepted"] and result["reason"]=="binding_inconsistent"
