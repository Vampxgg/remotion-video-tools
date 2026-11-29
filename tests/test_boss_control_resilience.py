import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from services.boss_control.files import atomic_json
from services.boss_control.instance import InstanceLock
from services.boss_control.manager import Manager, OperationCancelled
from services.boss_control.repository import Repository
from services.boss_control.types import ControlError


def test_database_connection_refusal_keeps_snapshot_and_rejects_writes(tmp_path, monkeypatch):
    import api.boss_control as module
    import time

    # Use a bound, non-listening local socket: a real refused connection, with no
    # dependency on the developer's business database or a well-known free port.
    import socket
    with socket.socket() as reserved:
        reserved.bind(('127.0.0.1', 0))
        port = reserved.getsockname()[1]
        engine = create_async_engine(f'postgresql+asyncpg://test:test@127.0.0.1:{port}/unavailable_test', poolclass=NullPool)
        app = module.create_app(Repository(async_sessionmaker(engine)), start_background=False)
        monkeypatch.setattr(module, 'RUNTIME', tmp_path)
        atomic_json(tmp_path/'bootstrap.json', {'token':'test-token','expires':time.time()+60})
        atomic_json(tmp_path/'overview.json', {'total':45,'cached_at':100})
        async def runtime(*args, **kwargs): return {'idle':True,'maintenance':False}
        app.state.manager.processes.boss = runtime
        app.state.manager.processes.info = lambda name: {'running':True}
        with TestClient(app, raise_server_exceptions=False) as client:
            csrf = client.post('/api/control/v1/session', json={'token':'test-token'}).json()['csrf']
            overview = client.get('/api/control/v1/overview')
            assert overview.status_code == 200
            data = overview.json()
            assert data['database'] is False and data['cached_at'] == 100 and data['total'] == 45
            assert data['boss']['idle'] is True
            response = client.post('/api/control/v1/checks', json={}, headers={'x-csrf-token':csrf})
            assert response.status_code == 503
            assert app.state.manager.tasks == set()


def test_instance_lock_excludes_second_owner_and_releases(tmp_path):
    first, second = InstanceLock(tmp_path/'instance.lock'), InstanceLock(tmp_path/'instance.lock')
    first.acquire()
    try:
        with pytest.raises((ControlError, OSError)):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()


@pytest.mark.asyncio
async def test_wait_timeout_requires_explicit_continue_or_cancel(monkeypatch):
    import services.boss_control.manager as module
    clock = iter([0,301])
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda:next(clock)))
    phases, calls = [], []
    class Repo:
        async def progress(self, key, phase, *args, **kwargs): phases.append(phase)
        async def operation(self, key):
            return SimpleNamespace(phase=phases[-1], cancel_requested=phases[-1]=='waiting_timeout')
    class Processes:
        async def boss(self, action='status', payload=None):
            calls.append(action)
            return {'idle':False,'owner':'op'}
    with pytest.raises(OperationCancelled):
        await Manager(Repo(), Processes()).drain('op')
    assert phases == ['waiting_idle','waiting_timeout']
    assert calls[-1] == 'resume'


@pytest.mark.asyncio
async def test_wait_timeout_continues_only_after_explicit_phase_change(monkeypatch):
    import services.boss_control.manager as module
    clock = iter([0,301,400])
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda:next(clock)))
    phases = []
    operation = SimpleNamespace(phase='queued',cancel_requested=False)
    class Repo:
        async def progress(self, key, phase, *args, **kwargs):
            phases.append(phase);operation.phase = phase
        async def operation(self, key): return operation
    class Processes:
        idle = False
        async def boss(self, action='status', payload=None): return {'idle':self.idle,'owner':'op'}
    processes = Processes()
    manager = Manager(Repo(), processes)
    async def continue_wait(delay):
        assert 'waiting_timeout' in phases
        operation.phase = 'waiting_idle'
        processes.idle = True
    monkeypatch.setattr(module, 'asyncio', SimpleNamespace(sleep=continue_wait))
    assert await manager.drain('op') is True
    assert phases == ['waiting_idle','waiting_timeout']


@pytest.mark.asyncio
async def test_restart_cleans_interrupted_check_and_resumes_owned_maintenance(tmp_path, monkeypatch):
    import services.boss_control.manager as module
    monkeypatch.setattr(module, 'PRIVATE', tmp_path)
    calls = []
    class Repo:
        async def initialize(self): pass
        async def state(self): return {'operation_id':'op'}
        async def operation(self, key): return SimpleNamespace(id=key)
        async def finish(self, key, status, result): calls.append(('finish',status))
    class Processes:
        def stop(self, name, directory): calls.append(('stop',directory.name))
        async def boss(self, action='status', payload=None):
            calls.append(('boss',action));return {'owner':'op','idle':True}
    await Manager(Repo(), Processes()).bootstrap()
    assert calls == [('stop','op'),('boss','status'),('boss','resume'),('finish','interrupted')]


@pytest.mark.asyncio
@pytest.mark.parametrize('committed', [False, True])
async def test_restart_journal_uses_database_revision_as_authority(tmp_path, monkeypatch, committed):
    import services.boss_control.manager as module
    monkeypatch.setattr(module, 'PRIVATE', tmp_path)
    monkeypatch.setattr(module, 'RUNTIME', tmp_path)
    active = 'new' if committed else 'old'
    installed, phases = [], []
    class Repo:
        async def initialize(self): pass
        async def state(self): return {'operation_id':'op'}
        async def revision(self): return active, {'nodes':[], 'workers':[]}
        async def finish(self, key, status, result): phases.append(status)
    class Processes:
        async def boss(self, action='status', payload=None): return {'owner':'op','idle':True}
    manager = Manager(Repo(), Processes())
    atomic_json(manager.journal, {'operation_id':'op','old_revision':'old','new_revision':'new','old_proxy_state':{'restored':True}})
    async def install(revision, snapshot, owner, running): installed.append(revision)
    manager.install = install
    await manager.bootstrap()
    assert installed == [active] and phases == ['recovered']
    assert not manager.journal.exists()
    assert (tmp_path/'proxy-state.json').exists() is (not committed)


@pytest.mark.asyncio
@pytest.mark.parametrize('success,outage,previous,expected', [
    (True,False,{},'unknown'),
    (True,False,{'success_streak':1},'healthy'),
    (False,False,{'network_state':'healthy'},'healthy'),
    (False,False,{'failure_streak':1},'unhealthy'),
    (False,True,{'failure_streak':1,'network_state':'healthy'},'healthy'),
])
async def test_network_hysteresis_and_detector_outage(tmp_path, monkeypatch, success, outage, previous, expected):
    import services.boss_control.manager as module
    from services.boss_control.types import Node
    monkeypatch.setattr(module, 'PRIVATE', tmp_path)
    node = Node('node','test',20000,'fingerprint',{'type':'http','server':'example.com','port':80})
    saved = []
    class Repo:
        async def revision(self, key): return 'revision', {'nodes':[node.document()]}
        async def progress(self, *args, **kwargs): pass
        async def operation(self, key): return SimpleNamespace(cancel_requested=False)
        async def latest_checks(self): return {'node':{'fingerprint':'fingerprint',**previous}}
        async def save_check(self, key, node, result): saved.append(result.copy())
    class Processes:
        def stop(self, *args): pass
        async def boss(self, *args): pass
    manager = Manager(Repo(), Processes())
    async def stage(key, nodes): return nodes,tmp_path/'checks'/key
    async def inspect(node, **kwargs): return {'network':'ok' if success else 'failed'}
    async def endpoints(): return not outage
    manager.checker.stage, manager.checker.inspect, manager.checker.endpoints_available = stage, inspect, endpoints
    await manager.check('op', {})
    assert saved[0]['network_state'] == expected
    if outage:
        assert saved[0]['failure_streak'] == 0
        assert saved[0]['error'] == 'check_service_unavailable'


@pytest.mark.asyncio
async def test_patrol_is_network_only_and_respects_disable(tmp_path, monkeypatch):
    import services.boss_control.manager as module
    calls, sleeps = [], []
    class Repo:
        async def state(self): return {'operation_id':None,'settings':{'auto_checks':True}}
        async def reserve(self, kind, payload): calls.append((kind,payload));return 'op'
    manager = Manager(Repo())
    manager.launch = lambda key: None
    async def sleep(delay): sleeps.append(delay);manager.stopping = True
    monkeypatch.setattr(module, 'asyncio', SimpleNamespace(sleep=sleep))
    await manager.patrol()
    assert calls == [('check',{'target':False})]
    assert 570 <= sleeps[0] <= 630
    manager.stopping = False
    async def disabled(): return {'operation_id':None,'settings':{'auto_checks':False}}
    manager.repo.state = disabled
    await manager.patrol()
    assert len(calls) == 1
