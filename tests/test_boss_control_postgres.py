"""Run against an explicitly provided disposable PostgreSQL database, never SQLite."""
import asyncio
import importlib
import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from alembic.migration import MigrationContext
from alembic.operations import Operations

from services.boss_control.repository import Repository
from services.boss_control.imports import reconcile_nodes
from services.boss_control.types import ControlError

URL = os.environ.get("BOSS_CONTROL_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="Requires explicit disposable PostgreSQL BOSS_CONTROL_TEST_DATABASE_URL")


@pytest_asyncio.fixture
async def repo():
    assert URL.rsplit('/', 1)[-1].split('?')[0].endswith('_test'), "Only an explicitly named test database is permitted"
    engine = create_async_engine(URL)
    from importlib.util import spec_from_file_location, module_from_spec
    from pathlib import Path
    spec = spec_from_file_location('control_migration', Path(__file__).resolve().parents[1]/'alembic/versions/b7c8d9e0f1a2_boss_control.py')
    migration = module_from_spec(spec); spec.loader.exec_module(migration)
    def migrate(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, action)()
    async with engine.begin() as connection:
        await connection.run_sync(lambda c: migrate(c, 'upgrade'))
    repository = Repository(async_sessionmaker(engine, expire_on_commit=False))
    nodes = reconcile_nodes([{"name": "node", "type": "ss", "server": "example.com", "port": 443, "cipher": "aes-128-gcm", "password": "secret"}], [])
    await repository.initialize({"nodes": [n.document() for n in nodes], "workers": [], "strategy": "ordered"})
    yield repository
    async with engine.begin() as connection:
        await connection.run_sync(lambda c: migrate(c, 'downgrade'))
    await engine.dispose()


@pytest.mark.asyncio
async def test_migration_jsonb_inet_and_roundtrip(repo):
    version, snapshot = await repo.revision()
    from services.boss_control.types import Node
    key = await repo.reserve('check', {})
    await repo.save_check(key, Node.restore(snapshot['nodes'][0]), {"egress_ip": "2001:db8::1", "network": "ok"})
    checks = await repo.latest_checks()
    assert checks[snapshot['nodes'][0]['id']]['egress_ip'] == '2001:db8::1'
    assert snapshot['nodes'][0]['upstream']['password'] == 'secret'
    async with repo.sessions() as db:
        result = await db.execute(text("select pg_typeof(egress_ip)::text, pg_typeof(result)::text from boss_control_check_results"))
        assert result.one() == ('inet', 'jsonb')
    await repo.finish(key, 'succeeded', {})


@pytest.mark.asyncio
async def test_concurrent_operation_reservation_has_exactly_one_owner(repo):
    outcomes = await asyncio.gather(repo.reserve('check', {}), repo.reserve('apply', {}), return_exceptions=True)
    assert sum(isinstance(o, str) for o in outcomes) == 1
    assert sum(isinstance(o, ControlError) for o in outcomes) == 1
    assert (await repo.state())['operation_id'] in outcomes


@pytest.mark.asyncio
async def test_continue_wait_and_reject_cancel_after_runtime_mutation(repo):
    key = await repo.reserve('apply', {})
    await repo.progress(key, 'waiting_timeout', status='waiting')
    await repo.cancel(key, resume=True)
    resumed = await repo.operation(key)
    assert resumed.status == 'running' and resumed.phase == 'waiting_idle'
    assert resumed.cancel_requested is False
    await repo.progress(key, 'applying')
    with pytest.raises(ControlError, match='已开始修改配置'):
        await repo.cancel(key)


@pytest.mark.asyncio
async def test_stale_version_cannot_commit_and_preview_does_not_mutate_active(repo):
    original, snapshot = await repo.revision()
    preview = await repo.import_file('new.yaml', b'proxies:\n- {name: two, type: ss, server: other.example, port: 443, cipher: aes-128-gcm, password: other}\n', 'replace')
    assert (await repo.state())['active_revision'] == original
    assert preview['preview']['removed'] == [snapshot['nodes'][0]['id']]
    await repo.commit_revision(preview['revision_id'], original)
    with pytest.raises(ControlError):
        await repo.commit_revision(original, original)


@pytest.mark.asyncio
async def test_concurrent_identical_imports_reuse_identity_and_keep_disabled_flag(repo):
    original, snapshot = await repo.revision()
    snapshot['nodes'][0]['enabled'] = False
    disabled = await repo.create_revision(snapshot, original)
    await repo.commit_revision(disabled, original)
    content = b'proxies:\n- {name: renamed, type: ss, server: example.com, port: 443, cipher: aes-128-gcm, password: secret}\n'
    first, second = await asyncio.gather(repo.import_file('one.yaml', content, 'replace'), repo.import_file('two.yaml', content, 'replace'))
    assert first['nodes'][0]['id'] == second['nodes'][0]['id'] == snapshot['nodes'][0]['id']
    assert first['nodes'][0]['enabled'] is False
    assert (await repo.state())['active_revision'] == disabled


@pytest.mark.asyncio
async def test_worker_scope_and_proxy_uniqueness(repo):
    revision,_ = await repo.revision()
    def command(key,target):
        return dict(worker_id=key, proxy_id=target, expected_version=revision, action="switch",
                    idempotency_key=key+target)
    a,created=await repo.reserve_worker(command("a","p1"))
    assert created and await repo.reserve_worker(command("a","p1")) == (a,False)
    with pytest.raises(ControlError):
        await repo.reserve_worker(command("b","p1"))
    b,_=await repo.reserve_worker(command("b","p2"))
    assert len(await repo.pending_workers()) == 2
    check=await repo.reserve("check",{})
    c,_=await repo.reserve_worker(command("c","p3"))
    await repo.finish(check,"succeeded",{})
    global_key=await repo.reserve("apply",{})
    with pytest.raises(ControlError):
        await repo.reserve_worker(command("d","p4"))
    for op in [a,b,c,global_key]:
        await repo.finish(op,"succeeded",{})
    assert len((await repo.history("b","switch","succeeded"))["operations"])==1


@pytest.mark.asyncio
async def test_console_worker_http_chain(repo, tmp_path, monkeypatch):
    import time
    import httpx
    from api import boss_control
    from services.boss_control import worker_commands, boss_runtime, worker_moves
    from services.boss_control.files import atomic_json
    from services.boss_proxy_pool import BossProxyPool
    from services.boss_zhipin_client import BossWorkerPoolClient
    from types import SimpleNamespace

    old, snapshot = await repo.revision()
    node = snapshot["nodes"][0]
    before = node["id"]
    other = {**node,"id":"target","port":node["port"]+1,"fingerprint":"other"}
    snapshot["nodes"].append(other)
    snapshot["workers"] = [{"worker_id":"a","proxy_id":before}]
    rev = await repo.create_revision(snapshot,old)
    await repo.commit_revision(rev,old)
    active = tmp_path/"active.json"
    for module in (worker_commands, boss_runtime, boss_control):
        monkeypatch.setattr(module,"ACTIVE",active,raising=False)
        monkeypatch.setattr(module,"RUNTIME",tmp_path,raising=False)
        monkeypatch.setattr(module,"configuration_drift",lambda *a:False,raising=False)
    monkeypatch.setattr(worker_commands,"PRIVATE",tmp_path)
    monkeypatch.setattr(worker_commands,"active_document",lambda r,s:{"revision":r,"snapshot":s})
    monkeypatch.setattr(worker_moves,"exit_probe",lambda cfg: {"ip":"192.0.2.3","checked_at":time.time()})
    atomic_json(active,{"revision":rev,"snapshot":snapshot})
    from services.boss_control.files import pool_entries
    proxies=BossProxyPool(pool_entries(snapshot),revision=rev)
    proxies.lease_for_worker("a",requested_proxy_id=before)
    proxies.update_evidence({"target":{"fingerprint":"other","network_state":"healthy"}})
    class Worker:
        worker_id=profile_id="a"
        _browser_host_port="127.0.0.1:9902"
        def __init__(self,proxy_id): self.proxy_id=proxy_id
        async def probe_ready(self): await asyncio.sleep(.05)
    manager=SimpleNamespace(restart_worker=lambda *a,**kw:{"devtools_ok":True},
                            observe=lambda *a:{"matched":True,"devtools_ok":True,"observed_at":time.time()})
    pool=BossWorkerPoolClient([Worker(before)],proxy_pool=proxies,runtime_manager=manager,
                              worker_factory=lambda w,l:Worker(l.proxy_id))
    runtime=boss_runtime.BossRuntime()
    runtime.client=lambda:pool
    runtime.maintenance=False
    async def boss(action="status",payload=None):
        if action=="status":return runtime.status()
        return await worker_commands.runtime_command(runtime,payload["owner"],payload["action"],payload["command"])
    app=boss_control.create_app(repo,start_background=False)
    app.state.manager.processes.boss=boss
    atomic_json(tmp_path/"bootstrap.json",{"token":"test","expires":time.time()+60})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://testserver/api/control/v1/") as c:
        c.headers["x-csrf-token"]=(await c.post("session",json={"token":"test"})).json()["csrf"]
        async def run(path,body):
            reply=await c.post(path,json=body)
            assert reply.status_code==202,reply.text
            await asyncio.wait_for(asyncio.gather(*app.state.manager.tasks),timeout=5)
            op=(await c.get("operations/"+reply.json()["operation_id"])).json()
            assert op["status"]=="succeeded",op
            return op
        assert (await c.get("workers")).json()["capacity"]["total"]==1
        assert (await c.get("workers/a")).status_code==200
        await run("workers/a/actions",{"action":"pause"})
        await run("workers/a/actions",{"action":"verify"})
        assert pool.worker_status()["a"]["paused"]
        await run("workers/a/actions",{"action":"resume"})
        body={"expected_version":rev,"action":"switch","proxy_id":"target"}
        preview=(await c.post("workers/a/switch/preview",json=body)).json()
        body["preview_token"]=preview["preview_token"]
        op=await run("workers/a/switch",body)
        assert op["result"]["verification"]["state"]=="candidate"
        assert (await c.post("workers/a/switch",json=body)).status_code==409
        body={"expected_version":rev,"worker_id":"a"}
        preview=(await c.post("workers/bindings/preview",json=body)).json()
        body["preview_token"]=preview["preview_token"]
        await run("workers/bindings/commit",body)
        assert (await repo.revision())[1]["workers"][0]["proxy_id"]=="target"
        assert len((await c.get("history?worker_id=a&action=switch")).json()["operations"])==1
