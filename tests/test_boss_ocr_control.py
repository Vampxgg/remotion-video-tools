"""Exercise the local UI and worker without touching live bindings or accounts."""

import json

import pytest
from fastapi.testclient import TestClient

from api.boss_ocr_control import create_app
from services.boss_ocr import control
from services.boss_ocr.schema import Halt
from services.boss_ocr.session import exclusive

HOST = "http://127.0.0.1:2937"
HEADERS = {"Origin": HOST, "X-OCR-Control": "1"}


@pytest.fixture
def panel(tmp_path, monkeypatch):
    manager = control.Control(tmp_path)
    monkeypatch.setattr(manager, "health", lambda: None)
    monkeypatch.setattr(
        manager, "windows", lambda: {"10": {"active": False, "minimized": True}}
    )
    monkeypatch.setattr(
        manager, "inspect", lambda: {"status": "missing", "other_ids": [0, 2]}
    )
    with TestClient(create_app(manager), base_url=HOST, headers=HEADERS) as api:
        yield api, manager


def bound(root):
    (root / "ego-space.json").write_text(
        json.dumps({"id": 1, "name": "script-tools-boss-old", "target": "private"})
    )
    (root / "desktop.json").write_text(json.dumps({"handle": 10, "mode": "minimized"}))
    (root / "PAUSED").write_text("paused")


def submit(api, action, **kw):
    state = api.get("/api/status").json()
    return api.post(
        "/api/action", json={"action": action, "revision": state["revision"], **kw}
    )


def test_local_only_and_explicit_actions(panel):
    api, manager = panel
    assert api.get("/", headers={"host": "evil.test"}).status_code == 403
    assert (
        api.post(
            "/api/action", headers={"origin": "https://evil.test"}, json={}
        ).status_code
        == 403
    )
    assert (
        api.post("/api/action", headers={"X-OCR-Control": ""}, json={}).status_code
        == 403
    )
    assert (
        api.post("/api/action", json={"action": "shell", "revision": "x"}).status_code
        == 422
    )
    assert api.get("/api/status").status_code == 200
    assert not list(manager.root.iterdir())


def test_missing_space_does_not_adopt_user_space(panel):
    api, manager = panel
    bound(manager.root)
    state = api.get("/api/status").json()
    assert state["binding"]["id"] == 1
    assert "private" not in json.dumps(state)
    assert submit(api, "inspect").json()["status"] == "missing"
    assert submit(api, "open").status_code == 409
    assert submit(api, "archive").status_code == 409
    assert (
        api.post(
            "/api/action",
            json={"action": "archive", "revision": "outdated", "confirm": True},
        ).status_code
        == 409
    )
    assert (manager.root / "ego-space.json").exists()
    assert submit(api, "archive", confirm=True).status_code == 200
    assert not (manager.root / "desktop.json").exists()
    assert (manager.root / "PAUSED").exists()
    assert list(manager.root.glob("archive/*/ego-space.json"))


def test_no_mutation_while_locked_busy_or_stopped(panel, monkeypatch):
    api, manager = panel
    bound(manager.root)
    with exclusive(manager.root):
        assert submit(api, "archive", confirm=True).status_code == 409
    (manager.root / "STOP").touch()
    assert submit(api, "resume", confirm=True).status_code == 409
    (manager.root / "STOP").unlink()
    monkeypatch.setattr(
        manager,
        "health",
        lambda: {"service": "boss_ocr", "drained": False, "workers": {}},
    )
    for action in ("resume", "archive", "start", "stop", "verify", "inspect"):
        assert submit(api, action, confirm=True).status_code == 409
    assert (manager.root / "ego-space.json").exists()


def test_archive_only_confirmed_lost_binding(panel, monkeypatch):
    api, manager = panel
    bound(manager.root)
    for result in ("matched", "handoff", "unknown"):
        monkeypatch.setattr(
            manager, "inspect", lambda result=result: {"status": result}
        )
        assert submit(api, "archive", confirm=True).status_code == 409
    (manager.root / "PAUSED").write_text("account_restricted")
    monkeypatch.setattr(manager, "inspect", lambda: {"status": "missing"})
    assert submit(api, "archive", confirm=True).status_code == 409
    assert (manager.root / "ego-space.json").exists()


def test_setup_login_then_bind(panel, monkeypatch):
    api, _manager = panel
    calls = []

    def provision(action, root, hwnd=None, *, clear_pause=True):
        assert not clear_pause
        calls.append(action)
        if action == "open":
            (root / "ego-space.json").write_text(
                json.dumps(
                    {"name": "script-tools-boss-new", "id": 3, "target": "private"}
                )
            )
            return "login"
        return "ok"

    monkeypatch.setattr(control, "provision", provision)
    assert submit(api, "open", confirm=True).json()["status"] == "login"
    assert submit(api, "resume", confirm=True).json()["status"] == "ok"
    assert submit(api, "minimized", confirm=True).status_code == 200
    assert calls == ["open", "resume", "minimized"]
    assert submit(api, "verify", confirm=True).status_code == 409


def test_rebuild_then_login_and_auto_verify(panel, monkeypatch):
    api, manager = panel
    bound(manager.root)
    calls = []

    def provision(action, root, hwnd=None, *, clear_pause=True):
        assert not clear_pause
        calls.append(action)
        if action == "open":
            (root / "ego-space.json").write_text(
                json.dumps(
                    {"name": "script-tools-boss-new", "id": 3, "target": "private"}
                )
            )
            return "login"
        if action == "minimized":
            (root / "desktop.json").write_text(
                json.dumps({"handle": 10, "mode": "minimized"})
            )
        return "ok"

    monkeypatch.setattr(control, "provision", provision)
    monkeypatch.setattr(manager, "start", lambda: calls.append("start"))
    monkeypatch.setattr(control, "verify", lambda: calls.append("verify"))
    assert submit(api, "rebuild", confirm=True).json()["status"] == "login"
    assert (manager.root / "PAUSED").exists()
    assert submit(api, "finish", confirm=True).status_code == 409
    assert (manager.root / "PAUSED").exists()
    assert calls == ["open"]
    (manager.root / "PAUSED").write_text("login_required")
    assert submit(api, "finish", confirm=True).json()["status"] == "verified"
    assert calls == ["open", "resume", "minimized", "start", "verify"]
    assert not (manager.root / "PAUSED").exists()
    assert "private" not in api.get("/api/status").text


def test_external_service_is_never_stopped(panel, monkeypatch):
    api, manager = panel
    bound(manager.root)
    monkeypatch.setattr(
        manager,
        "health",
        lambda: {
            "service": "boss_ocr",
            "version": 2,
            "drained": True,
            "workers": {"boss-ocr-1": {}},
        },
    )
    for action in ("stop", "restart", "rebuild", "finish", "start", "open"):
        assert submit(api, action, confirm=True).status_code == 409
    assert (manager.root / "ego-space.json").exists()


def test_inspection_failure_does_not_mean_loss(panel, monkeypatch):
    api, manager = panel
    bound(manager.root)

    def fail():
        raise Halt("SDK 无法连接")

    monkeypatch.setattr(manager, "inspect", fail)
    assert submit(api, "rebuild", confirm=True).status_code == 409
    assert (manager.root / "ego-space.json").exists()
    assert not (manager.root / "archive").exists()


def test_review_not_a_pause_bypass(panel, monkeypatch):
    api, manager = panel
    bound(manager.root)
    flag = manager.root / "PAUSED"
    assert submit(api, "review", confirm=True).status_code == 409
    monkeypatch.setattr(manager, "inspect", lambda: {"status": "handoff"})
    assert submit(api, "review", confirm=True).status_code == 200
    assert flag.exists()
    monkeypatch.setattr(control, "provision", lambda *args, **kw: "login")
    assert submit(api, "finish", confirm=True).json()["status"] == "login"
    assert flag.exists()
    assert not manager.status()["reviewed"]
    flag.write_text("account_restricted")
    for action in ("review", "finish", "open", "rebuild"):
        assert submit(api, action, confirm=True).status_code == 409
    assert flag.read_text() == "account_restricted"


def test_double_submit_rejected(panel):
    api, manager = panel
    with manager.mutex:
        assert submit(api, "inspect").status_code == 409


@pytest.mark.asyncio
async def test_managed_drain_refuses_new_work_and_waits_for_task(tmp_path):
    import asyncio
    import time
    from types import SimpleNamespace

    from services.boss_ocr.client import BossOcrClient
    from services.boss_ocr.managed import save_json, watch_stop
    from services.boss_ocr.session import Session

    client = BossOcrClient(Session(tmp_path))
    server = SimpleNamespace(should_exit=False)
    client.operation = object()
    signal = tmp_path / f"stop-{client.instance}.json"
    save_json(signal, {"owner": "other", "until": time.time() + 5})
    task = asyncio.create_task(watch_stop(client, server, tmp_path, "owned"))
    try:
        await asyncio.sleep(0.4)
        assert not client.closing
        save_json(signal, {"owner": "owned", "until": time.time() + 5})
        await asyncio.sleep(0.4)
        assert client.closing and not server.should_exit
        assert (
            client.worker_status()["boss-ocr-1"]["unavailable_reason"] == "maintenance"
        )
        client.operation = None
        await asyncio.wait_for(task, 2)
        assert server.should_exit and not signal.exists()
    finally:
        client.operation = None
        task.cancel()
        await client.shutdown()


def test_owned_process_roundtrip(tmp_path, monkeypatch):
    """Run the real lifecycle on an ephemeral port and temporary bindings."""
    import socket

    from services.boss_ocr import managed

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    script = f"""import sys
from pathlib import Path
sys.path.insert(0,{str(managed.BASE)!r})
from boss_ocr_server import create_app, serve
serve(create_app(root=Path.cwd()), port={port})
"""
    (tmp_path / "boss_ocr_server.py").write_text(script, "utf8")
    monkeypatch.setattr(managed, "BASE", tmp_path)
    monkeypatch.setattr(managed, "URL", f"http://127.0.0.1:{port}/health")
    service = managed.ManagedService(tmp_path)
    service.start()
    live = service.health()
    assert service.owned(live)
    assert not service.owned({**live, "instance_id": "other"})
    service.stop(live)
    assert service.health() is None
    with exclusive(tmp_path):
        assert not service.owner.exists()


def test_browser_rebuild_and_finish(panel, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    api, manager = panel
    bound(manager.root)
    calls = []

    def fake(action, root, hwnd=None, *, clear_pause=True):
        calls.append(action)
        if action == "open":
            (root / "ego-space.json").write_text(
                json.dumps(
                    {"name": "script-tools-boss-abc", "id": 3, "target": "private"}
                )
            )
            monkeypatch.setattr(manager, "inspect", lambda: {"status": "handoff"})
            return "login"
        if action == "minimized":
            (root / "desktop.json").write_text(
                json.dumps({"handle": 10, "mode": "minimized"})
            )
        return "ok"

    monkeypatch.setattr(control, "provision", fake)
    monkeypatch.setattr(manager, "start", lambda: calls.append("start"))
    monkeypatch.setattr(control, "verify", lambda: calls.append("verify"))

    def respond(route):
        req = route.request
        assert req.url.startswith(HOST + "/")
        result = api.request(
            req.method, req.url, headers=req.headers, content=req.post_data_buffer
        )
        route.fulfill(
            status=result.status_code, headers=dict(result.headers), body=result.content
        )

    with pw.sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, channel="chrome")
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.route("**/*", respond)
        page.goto(HOST)
        page.get_by_text("Space 1 · p1", exact=True).wait_for()
        page.locator("#inspect").click()
        page.locator("[data-act=rebuild]").click()
        assert "0、2" in page.locator("#confirmText").inner_text()
        page.locator("#accept").click()
        page.get_by_text("Space 3 · p1", exact=True).wait_for()
        assert page.locator("[data-act=finish]").is_disabled()
        page.locator("[data-act=review]").click()
        page.locator("#accept").click()
        page.locator("[data-act=finish]").click()
        assert "立即" in page.locator("#confirmText").inner_text()
        page.locator("#accept").click()
        page.locator("#notice").get_by_text("验证通过", exact=False).wait_for()
        assert calls == ["open", "resume", "minimized", "start", "verify"]
        assert not (manager.root / "PAUSED").exists()
        assert list(manager.root.glob("archive/*/PAUSED"))
        browser.close()

def test_structured_field_recovery(panel):
    _, manager=panel
    bound(manager.root)
    flag=manager.root/"PAUSED"
    detail=dict(error_code="paused",failure_stage="capture.evidence",operation_id="old",occurred_at=1,elapsed_ms=2,message="同岗字段发生变化 title")
    flag.write_text(json.dumps(detail))
    assert manager.recoverable()
    flag.write_text(json.dumps(dict(detail,message="列表与详情 ID 不匹配")))
    assert not manager.recoverable()

def test_failed_verification_preserves_structured_pause(panel,monkeypatch):
    api,manager=panel
    bound(manager.root)
    (manager.root/"desktop.json").unlink()
    flag=manager.root/"PAUSED"
    initial=json.dumps(dict(error_code="paused",failure_stage="capture.evidence",operation_id="old",occurred_at=1,elapsed_ms=2,message="同岗字段发生变化 title"))
    flag.write_text(initial)
    monkeypatch.setattr(control,"provision",lambda *a,**kw:"ok")
    monkeypatch.setattr(manager,"start",lambda:None)
    def fail():
        raise Halt("模拟验证失败")
    monkeypatch.setattr(control,"verify",fail)
    assert submit(api,"finish",confirm=True).status_code==409
    assert flag.read_text()==initial
