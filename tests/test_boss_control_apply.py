import copy
from types import SimpleNamespace

import pytest

from services.boss_control.imports import reconcile_nodes
from services.boss_control.manager import Manager
from services.boss_control.types import ControlError


class Repo:
    def __init__(self):
        nodes = reconcile_nodes([{"name": "one", "type": "ss", "server": "example.com", "port": 443,
                                  "cipher": "aes-128-gcm", "password": "secret"}], [])
        self.snapshots = {v: {"nodes": [n.document() for n in nodes], "workers": [], "strategy": "ordered"} for v in ("old", "new")}
        self.active = "old"
        self.phases = []
        self.lose_commit_ack = False

    async def revision(self, key=None):
        key = key or self.active
        return key, copy.deepcopy(self.snapshots[key])

    async def operation(self, key):
        return SimpleNamespace(cancel_requested=False)

    async def progress(self, key, phase, *args, **kwargs):
        self.phases.append(phase)

    async def state(self):
        return {"active_revision": self.active}

    async def commit_revision(self, key, expected):
        assert self.active == expected
        self.active = key
        if self.lose_commit_ack:
            raise ConnectionError("lost acknowledgement")


class Processes:
    async def validate(self, directory): pass
    async def boss(self, action="status", payload=None): return None


@pytest.fixture
def manager(tmp_path, monkeypatch):
    import services.boss_control.manager as module
    import services.boss_control.files as files
    monkeypatch.setattr(module, "PRIVATE", tmp_path)
    monkeypatch.setattr(module, "RUNTIME", tmp_path)
    monkeypatch.setattr(files, "PRIVATE", tmp_path)
    monkeypatch.setattr(module, "configuration_drift", lambda revision, snapshot: False)
    return Manager(Repo(), Processes())


@pytest.mark.asyncio
async def test_failed_install_rolls_back_without_committing(manager):
    installed = []
    async def install(revision, snapshot, owner, running):
        installed.append(revision)
        if revision == "new":
            raise ControlError("new listener failed")
    manager.install = install
    with pytest.raises(ControlError, match="旧配置已恢复"):
        await manager.apply("op", {"expected_version": "old", "revision_id": "new"})
    assert installed == ["new", "old"]
    assert manager.repo.active == "old"
    assert not manager.journal.exists()


@pytest.mark.asyncio
async def test_failed_rollback_retains_journal_for_restart_recovery(manager):
    async def install(*args): raise ControlError("unavailable")
    manager.install = install
    with pytest.raises(ControlError):
        await manager.apply("op", {"expected_version": "old", "revision_id": "new"})
    assert manager.journal.exists()
    assert manager.repo.active == "old"


@pytest.mark.asyncio
async def test_lost_commit_ack_does_not_rollback_committed_configuration(manager):
    installed = []
    async def install(revision, *args): installed.append(revision)
    manager.install = install
    manager.repo.lose_commit_ack = True
    with pytest.raises(ControlError, match="配置已提交"):
        await manager.apply("op", {"expected_version": "old", "revision_id": "new"})
    assert manager.repo.active == "new"
    assert installed == ["new"]
    assert manager.journal.exists()


@pytest.mark.asyncio
async def test_stale_preview_never_touches_runtime(manager):
    with pytest.raises(ControlError, match="旧预览"):
        await manager.apply("op", {"expected_version": "stale", "revision_id": "new"})
    assert not manager.journal.exists()
    assert not manager.repo.phases
