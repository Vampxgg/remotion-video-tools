"""Offline Ego ownership and Worker verification checks."""

import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from services.boss_backend import BackendFailure
from services.boss_ocr.client import WORKER, BossOcrClient, Budget
from services.boss_ocr.schema import Halt
from services.boss_ocr.session import SECURITY, Session, check_access


@pytest.mark.parametrize(
    "reason,location,handed,expected",
    [
        ("verification_page", "none", True, SECURITY),
        ("verification_element", "verification_control", True, SECURITY),
        ("verification_text", "page_or_dialog", True, SECURITY),
        ("verification_text", "job_description", True, "account_restricted"),
        ("verification_text", "page_or_dialog", False, "account_restricted"),
        ("restriction_text", "page_or_dialog", True, "account_restricted"),
        ("frequency_text", "page_or_dialog", True, "account_restricted"),
        ("http_429", "resource_status", True, "account_restricted"),
        (None, None, True, "account_restricted"),
    ],
)
def test_classification(reason, location, handed, expected):
    with pytest.raises(Halt) as e:
        check_access(
            {
                "status": "blocked",
                "block_reason": reason,
                "signal_location": location,
                "handedOff": handed,
            },
            Budget(1),
        )
    assert e.value.code == expected


class Browser:
    def __init__(self):
        self.meta = {"name": "test", "id": 5, "target": "original"}
        self.ownership = "handoff"
        self.result = {
            "status": "blocked",
            "block_reason": "verification_element",
            "handedOff": True,
            "challenge_page": "p2",
        }
        self.calls = []

    def call(self, op, args, timeout):
        self.calls.append((op, args))
        if op == "inspect":
            assert args == {"inventoryOnly": True}
            return {"status": self.ownership}
        assert op == "check"
        return self.result


@pytest.fixture
def worker(tmp_path, monkeypatch):
    session = Session(tmp_path)
    session.sdk = Browser()
    session.desktop = {"mode": "minimized", "handle": 12}
    (tmp_path / "ego-space.json").write_text(json.dumps(session.sdk.meta))
    (tmp_path / "desktop.json").write_text(json.dumps(session.desktop))
    monkeypatch.setitem(
        sys.modules,
        "services.boss_ocr.ego_desktop",
        SimpleNamespace(check_window=lambda *_: None),
    )
    monkeypatch.setitem(
        sys.modules,
        "services.boss_ocr.ego_watch",
        SimpleNamespace(
            windows=lambda: {"12": {}},
            Watch=lambda: nullcontext(SimpleNamespace(events=[])),
        ),
    )
    monkeypatch.setattr(session, "close", lambda: None)
    return BossOcrClient(session)


async def challenge(client):
    client.begin_verification(manual=True)
    with pytest.raises(BackendFailure):
        await client.operation
    status = client.worker_status()[WORKER]
    assert status["unavailable_reason"] == SECURITY and not status["can_accept"]
    assert status["pause_detail"]["challenge_page"] == "p2"
    assert "binding_revision" not in status["pause_detail"]
    assert Session(client.session.root).pending_handoff()
    client.session.sdk.calls.clear()


@pytest.mark.asyncio
async def test_check_once_only_after_return(worker, tmp_path):
    try:
        await challenge(worker)
        sdk = worker.session.sdk
        for sdk.ownership in ["handoff", "user", "conflict", "missing"]:
            await worker.check_handoff()
            worker.begin_verification(manual=True, allow_paused=True)
            assert worker.operation is None
        assert all(op == "inspect" for op, _ in sdk.calls)
        sdk.ownership = "present"
        sdk.result = {"status": "ok"}
        await worker.check_handoff()
        assert worker.verifying and not worker.worker_status()[WORKER]["can_accept"]
        assert (tmp_path / "PAUSED").exists()
        await worker.check_handoff()
        await worker.operation
        await worker.check_handoff()
        assert [args for op, args in sdk.calls if op == "check"] == [
            {"challenge_page": "p2"}
        ]
        assert not (tmp_path / "PAUSED").exists()
        assert len(list(tmp_path.glob("archive/*/PAUSED"))) == 1
        assert worker.worker_status()[WORKER]["can_accept"]
        assert worker.verification["state"] == "candidate"
    finally:
        await worker.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,reason",
    [
        (Browser().result, SECURITY),
        (
            {"status": "blocked", "block_reason": "restriction_text"},
            "account_restricted",
        ),
        ({"status": "login"}, "login_required"),
        ({"status": "off_site"}, "paused"),
        ({"status": "unknown"}, "paused"),
    ],
)
async def test_early_return_stays_paused(worker, result, reason):
    try:
        await challenge(worker)
        sdk = worker.session.sdk
        sdk.ownership, sdk.result = "present", result
        await worker.check_handoff()
        with pytest.raises(BackendFailure):
            await worker.operation
        assert worker.session.blocked() == reason
        assert worker.verification["state"] == "failed"
        sdk.ownership = "handoff"
        sdk.calls.clear()
        await worker.check_handoff()
        assert bool(sdk.calls) == (reason == SECURITY)
        assert not worker.worker_status()[WORKER]["can_accept"]
    finally:
        await worker.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,value",
    [
        ("STOP", ""),
        ("PAUSED", "account_restricted"),
        ("ego-space.json", '{"name":"test","id":5,"target":"replaced"}'),
        ("desktop.json", '{"handle":99}'),
    ],
)
async def test_superseded_during_check(worker, tmp_path, name, value):
    try:
        await challenge(worker)
        sdk = worker.session.sdk
        sdk.ownership = "present"
        original = sdk.call

        def replace(op, args, timeout):
            if op == "check":
                (tmp_path / name).write_text(value)
                return {"status": "ok"}
            return original(op, args, timeout)

        sdk.call = replace
        await worker.check_handoff()
        with pytest.raises(BackendFailure):
            await worker.operation
        assert (tmp_path / name).read_text() == value
        assert (tmp_path / "PAUSED").is_file()
        assert not worker.worker_status()[WORKER]["can_accept"]
        await worker.check_handoff()
        assert worker.operation is None
    finally:
        await worker.shutdown()
