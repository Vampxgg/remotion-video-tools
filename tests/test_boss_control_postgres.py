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
