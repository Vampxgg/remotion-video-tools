"""Offline contract tests. No browser, user account or external server is required."""

import asyncio
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api import boss_proxy, boss_zhipin, jobs_region
from boss_ocr_server import create_app
from services.boss_backend import BackendFailure, local_backend
from services.boss_ocr import paging
from services.boss_ocr.client import WORKER, BossOcrClient, Budget
from services.boss_ocr.mapping import check_fields, query
from services.boss_ocr.paging import Collector
from services.boss_ocr.schema import Halt
from services.boss_ocr.session import Session, exclusive
from utils.settings import BossOcrSettings, settings

HEALTH = "/api/jobs/sources/boss_zhipin/health"
REGION = "/api/jobs/region-search"
SEARCH = "/api/scrape/boss/search"
BATCH = "/api/scrape/boss/batch-search"
CITY = 101280600
PAYLOAD = {
    "region": {"city": "深圳"},
    "sources": ["boss_zhipin"],
    "query": {"keywords": ["工程师"]},
}
KEY = {"x-api-key": "internal"}


def card(i):
    return {
        "url": f"https://www.zhipin.com/job_detail/A_{i}~.html",
        "city": "深圳",
        "title": f"工程师 {i}",
        "company": "示例公司",
        "salary": "\ue000K",
        "degree": "本科",
    }


class FakeSession:
    def __init__(self, n=65):
        self.cards = [card(i) for i in range(n)]
        self.searches = []
        self.details = []
        self.reject = set()
        self.reason = None

    def verify(self, budget):
        budget.remaining()

    def search(self, args, budget):
        size = len(args.get("advance", [])) + 15
        self.searches.append(size)
        return {
            "cards": self.cards[:size],
            "empty": not self.cards,
            "more": False if size >= len(self.cards) else None,
        }

    def detail(self, args, job, budget):
        self.details.append(job["title"])
        return {
            **job,
            "jd": "岗位职责：开发\n任职资格：本科",
            "salary": "8-12K·13薪",
        }, job["title"] in self.reject

    def blocked(self):
        return self.reason

    def pause(self, state):
        self.reason = state

    def close(self):
        pass


def collect(engine, *, size=4, page=1, detail=True, **kwargs):
    return engine.collect(
        Budget(5),
        ["工程师"],
        [CITY],
        kwargs.get("max_pages", 1),
        size,
        True,
        detail,
        page,
        size if detail else None,
        {},
    )


def test_interval_config(monkeypatch):
    name = "BOSS_OCR_DETAIL_INTERVAL_SECONDS"
    monkeypatch.delenv(name, raising=False)
    assert BossOcrSettings(_env_file=None).BOSS_OCR_DETAIL_INTERVAL_SECONDS == 25
    monkeypatch.setenv(name, "15.5")
    with TestClient(create_app(lambda: BossOcrClient(FakeSession()))) as api:
        assert api.get("/health").json()["detail_interval_seconds"] == 15.5
    for invalid in ("0", "-1", "inf", "nan", "bad"):
        monkeypatch.setenv(name, invalid)
        with pytest.raises(ValidationError, match=name):
            Collector(FakeSession())


def test_interval_across_pages_skips_cached_rows_and_counts_work(monkeypatch):
    now = [100.0]
    waits = []

    def wait(self, seconds):
        waits.append(max(seconds, 0))
        now[0] += waits[-1]

    monkeypatch.setattr(paging, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(Budget, "wait", wait)
    engine = Collector(FakeSession(), interval=15)
    collect(engine, size=1)
    now[0] += 7
    collect(engine, size=1)
    collect(engine, size=1, page=2)
    now[0] += 17
    collect(engine, size=1, page=3)
    assert waits == [0, 8, 0]


def test_windows_replay_and_summary():
    s = FakeSession()
    c = Collector(s, interval=0)
    rows = collect(c, size=50, max_pages=3, detail=False)
    assert s.searches == [15, 30, 45, 60] and not s.details
    assert len(rows["jobs"]) == 50 and rows["summary"]["has_more"]
    assert rows["jobs"][0]["salary"] is None and rows["warnings"]
    rows = collect(c)
    assert rows["summary"]["next_page"] == 2
    assert rows["jobs"][0]["encrypt_job_id"] == "A_0~"
    rows["jobs"].clear()
    assert len(collect(c)["jobs"]) == 4 and len(s.details) == 4
    assert collect(c, page=2)["jobs"][0]["encrypt_job_id"] == "A_4~"
    small = collect(c, size=1, page=3)
    assert small["warnings"] and small["jobs"][0]["encrypt_job_id"] == "A_2~"
    s.cards.reverse()
    with pytest.raises(Halt, match="前缀"):
        collect(c, page=3)
    assert collect(Collector(s, interval=0), page=3)["warnings"]


def test_empty_tail_ocr_failure_and_filter_guard():
    s = FakeSession(2)
    c = Collector(s, interval=0)
    s.reject = {"工程师 0", "工程师 1"}
    with pytest.raises(Halt, match="核验"):
        collect(c)
    s.reject.remove("工程师 1")
    result = collect(c)
    assert (
        not result["summary"]["has_more"]
        and len(result["jobs"]) == 1
        and result["warnings"]
    )
    assert not collect(Collector(FakeSession(0)))["jobs"]
    s.search = lambda *_: {"cards": [], "empty": False, "more": None}
    with pytest.raises(Halt, match="未确认"):
        collect(Collector(s))
    with pytest.raises(Halt):
        check_fields(card(0), "广州", {})
    with pytest.raises(Halt):
        check_fields(card(0), "深圳", {"degree": "9999"})
    assert query("测试+ &", CITY, {"degree": "203,204"})["filters"] == {"学历要求": 2}


def test_no_progress_or_reordered_growth():
    s = FakeSession(15)

    def search(args, budget):
        return {"cards": s.cards, "empty": False, "more": None}

    s.search = search
    with pytest.raises(Halt, match="增长"):
        collect(Collector(s), detail=False, size=15)

    def reorder(args, budget):
        return {
            "cards": s.cards[::-1] if args.get("advance") else s.cards,
            "empty": False,
            "more": None,
        }

    s.search = reorder
    with pytest.raises(Halt, match="顺序"):
        collect(Collector(s), detail=False, size=20)


def test_setup_lock_and_sticky_pause(tmp_path):
    s = Session(tmp_path)
    assert s.blocked() == "paused"
    with exclusive(tmp_path), pytest.raises(RuntimeError), exclusive(tmp_path):
        pass
    s.pause("account_restricted")
    assert Session(tmp_path).blocked() == "account_restricted"


@pytest.mark.asyncio
async def test_cancel_does_not_release_running_worker():
    s = FakeSession()
    entered = threading.Event()
    release = threading.Event()

    def slow(*args):
        entered.set()
        release.wait(3)
        return {"cards": [], "empty": True, "more": False}

    s.search = slow
    c = BossOcrClient(s)
    c.state = "candidate"
    try:
        task = asyncio.create_task(c.scrape_many(["a"], [CITY], 1))
        assert await asyncio.to_thread(entered.wait, 2)
        with pytest.raises(BackendFailure, match="busy"):
            await c.scrape_many(["b"], [CITY], 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert c.worker_status()[WORKER]["in_flight"] == 1
        assert not c.worker_status()[WORKER]["can_accept"]
        c.begin_verification(manual=True)
        assert not c.verifying
        release.set()
        await asyncio.gather(c.operation, return_exceptions=True)
        assert c.state == "unverified"
    finally:
        release.set()
        await c.shutdown()


@pytest.mark.asyncio
async def test_login_stops_and_does_not_reopen():
    s = FakeSession()

    def login(*args):
        raise Halt("请登录", "login_required")

    s.verify = login
    c = BossOcrClient(s)
    try:
        c.begin_verification()
        await asyncio.gather(c.operation, return_exceptions=True)
        assert c.worker_status()[WORKER]["unavailable_reason"] == "login_required"
        c.begin_verification()
        assert not c.verifying and not s.searches
    finally:
        await c.shutdown()


@pytest.fixture
def credentials(monkeypatch):
    monkeypatch.setattr(settings, "REGION_JOBS_API_KEY", "outer")
    monkeypatch.setattr(settings, "BOSS_ZHIPIN_API_KEY", "direct")
    monkeypatch.setattr(settings, "BOSS_SERVICE_API_KEY", "internal")
    monkeypatch.setattr(settings, "REGION_JOBS_BOSS_MAX_DETAIL_RECORDS", 10)
    monkeypatch.setattr(jobs_region, "_boss_region_search_proxy_enabled", True)
    monkeypatch.setattr(jobs_region, "_boss_circuit", jobs_region._BossCircuitBreaker())

    def unexpected():
        pytest.fail("old client initialized")

    monkeypatch.setattr(jobs_region, "get_boss_client", unexpected)
    monkeypatch.setattr(boss_zhipin, "get_boss_client", unexpected)


def fake_client():
    client = BossOcrClient(FakeSession())
    client.collector.interval = 0
    return client


def test_http_auth_health_and_both_routes(credentials):
    with TestClient(create_app(fake_client), headers=KEY) as api:
        assert api.get(HEALTH, headers={"x-api-key": "outer"}).status_code == 401
        assert (
            api.post(
                SEARCH, json={"keyword": "a"}, headers={"x-api-key": "direct"}
            ).status_code
            == 401
        )
        assert api.post(REGION, json={}).status_code == 422
        assert (
            api.post(REGION, json={**PAYLOAD, "sources": ["zhilian"]}).status_code
            == 422
        )
        assert api.post(REGION, json=PAYLOAD).status_code == 503
        assert api.post(HEALTH, json={"worker_id": "bad"}).status_code == 400
        dispatched = api.post(HEALTH, json={}).json()["data"]
        assert dispatched["verification_operations"][WORKER]["started"]
        for _ in range(50):
            status = api.get(HEALTH).json()["data"]
            if status["dispatchable_workers"]:
                break
            time.sleep(0.01)
        assert status["capacity"]["dispatchable"] == 1
        assert (
            status["workers"][WORKER]["verification"]["operation_id"]
            == dispatched["verification_operations"][WORKER]["operation_id"]
        )
        resp = api.post(
            REGION, json={**PAYLOAD, "collection": {"detail_level": "description"}}
        )
        data = resp.json()["data"]
        assert len(data["jobs"]) == 4
        assert data["jobs"][0]["description"]["requirements"] == "本科"
        assert data["source_status"]["boss_zhipin"]["next_page"] == 2
        assert "raw" not in data["jobs"][0]
        single = api.post(SEARCH, json={"keyword": "工程师", "max_items": 1}).json()[
            "data"
        ]
        assert single["summary"]["total_jobs"] == 1
        batch = api.post(
            BATCH,
            json={
                "keywords": ["甲", "乙"],
                "max_items_per_query": 3,
                "include_description": True,
            },
        ).json()["data"]
        assert [j["keyword"] for j in batch["jobs"]] == ["甲", "甲", "乙", "乙"]
        assert batch["summary"]["next_page"] is None and batch["warnings"]
        assert api.get("/health").json()["ready"]
        assert api.get(HEALTH).json()["data"]["workers"][WORKER]["verification"][
            "last_success_at"
        ]
    assert local_backend.get() is None


def test_route_specific_key_fallback(credentials, monkeypatch):
    monkeypatch.setattr(settings, "BOSS_SERVICE_API_KEY", None)
    with TestClient(create_app(fake_client)) as api:
        assert api.get(HEALTH, headers={"x-api-key": "outer"}).status_code == 200
        assert api.get(HEALTH, headers={"x-api-key": "direct"}).status_code == 401
        assert (
            api.post(
                SEARCH, json={"keyword": "a"}, headers={"x-api-key": "direct"}
            ).status_code
            == 503
        )
        assert (
            api.post(REGION, json=PAYLOAD, headers={"x-api-key": "direct"}).status_code
            == 401
        )


def test_gateway_switch_both_directions(credentials, monkeypatch):
    gateway = FastAPI()
    gateway.include_router(jobs_region.router, prefix="/api")
    gateway.include_router(boss_proxy.router, prefix="/api")
    old = FastAPI()

    @old.get(HEALTH)
    async def v1():
        return {"data": {"service": {"backend": "v1-stub"}}}

    original = httpx.AsyncClient
    new = create_app(fake_client)

    async def dispatch(request):
        assert request.url.host == "127.0.0.1"
        assert request.headers["x-api-key"] == "internal"
        backend = {2926: old, 2936: new}[request.url.port]
        return await httpx.ASGITransport(app=backend).handle_async_request(request)

    def transport(**kwargs):
        return original(transport=httpx.MockTransport(dispatch), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", transport)
    with TestClient(new), TestClient(gateway, headers={"x-api-key": "outer"}) as api:
        new.state.client.state = "candidate"
        for port, expected in [
            (2926, "v1-stub"),
            (2936, "boss_ocr"),
            (2926, "v1-stub"),
        ]:
            monkeypatch.setattr(
                settings, "BOSS_SERVICE_URL", f"http://127.0.0.1:{port}"
            )
            assert api.get(HEALTH).json()["data"]["service"]["backend"] == expected
            if port == 2936:
                data = api.post(
                    REGION,
                    json={**PAYLOAD, "output": {"include_source_metadata": False}},
                ).json()["data"]
                assert (
                    "source_status" not in data
                    and data["jobs"][0]["source_job_id"] == "A_0~"
                )
                for path, payload in [
                    (SEARCH, {"keyword": "工程师"}),
                    (BATCH, {"keywords": ["工程师"]}),
                ]:
                    res = api.post(path, json=payload, headers={"x-api-key": "direct"})
                    assert res.json()["data"]["summary"]["mode"] == "ocr"
                assert api.post(SEARCH, json={"keyword": "a"}).status_code == 401


def test_sdk_timeout_cleans_reply_and_pauses(tmp_path, monkeypatch):
    import json
    import subprocess
    from pathlib import Path

    from services.boss_ocr import ego_sdk

    files = []

    def run(command, **kwargs):
        source = kwargs["input"].decode()
        assert "createTaskSpace" in source
        cfg = json.JSONDecoder().raw_decode(source.split("const cfg=", 1)[1])[0]
        reply = Path(cfg["reply"])
        files.append(reply)
        reply.write_text("partial", encoding="utf8")
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(ego_sdk, "sdk_path", lambda: tmp_path / "sdk")
    monkeypatch.setattr(ego_sdk.subprocess, "run", run)
    with pytest.raises(Halt, match="SDK 超时") as error:
        ego_sdk.SDK(tmp_path).call("search")
    assert error.value.code == "paused"
    assert files and not files[0].parent.exists()


def test_partial_page_retry_reuses_verified_rows():
    s = FakeSession()
    engine = Collector(s, interval=0)
    real = s.detail

    def detail(args, job, budget):
        if job["title"] == "工程师 2":
            raise TimeoutError
        return real(args, job, budget)

    s.detail = detail
    with pytest.raises(TimeoutError):
        collect(engine)
    s.detail = real
    result = collect(engine)
    assert result["summary"]["next_page"] == 2
    assert len(result["jobs"]) == 4 and len(s.details) == 4


def test_page_rejects_out_of_scope_and_fails_closed(credentials):
    with TestClient(create_app(fake_client), headers=KEY) as api:
        client = api.app.state.client
        client.state = "candidate"
        assert (
            api.post(SEARCH, json={"keyword": "a", "city_code": 1}).status_code == 503
        )
        assert not client.session.searches
        client.session.pause("account_restricted")
        resp = api.post(REGION, json=PAYLOAD)
        assert resp.status_code == 409
        status = resp.json()["data"]["source_status"]["boss_zhipin"]
        assert not status["ok"] and not status["retryable"]
        assert status["error_code"] == "boss_workers_account_restricted"


def test_missing_district_requires_visible_evidence():
    s = FakeSession(2)
    s.cards[1]["district"] = "宝安区"

    def search(detail):
        return Collector(s, interval=0).collect(
            Budget(5),
            ["工程师"],
            [CITY],
            1,
            2,
            False,
            detail,
            1,
            None,
            {"multiBusinessDistrict": "440306"},
        )

    result = search(False)
    assert len(result["jobs"]) == 1 and result["warnings"]
    s.detail = lambda args, job, budget: (
        {**job, "district": "宝安区", "jd": "研发"},
        [],
    )
    assert len(search(True)["jobs"]) == 2
    del s.cards[1]["district"]
    with pytest.raises(Halt, match="无通过核验"):
        search(False)


def test_sdk_matches_installed_build_during_pending_update(tmp_path, monkeypatch):
    from services.boss_ocr import ego_sdk

    base = tmp_path / "Citro Labs/ego lite/Application"
    for build in ["0.6.5.39", "0.6.6.28"]:
        (base / build).mkdir(parents=True)
        (base / build / "ego-browser.exe").touch()
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.delenv("BOSS_OCR_EGO_SDK", raising=False)
    monkeypatch.setattr(ego_sdk, "_installed_version", lambda _: "0.6.5.39")
    assert ego_sdk.sdk_path() == base / "0.6.5.39" / "ego-browser.exe"
    override = base / "0.6.6.28" / "ego-browser.exe"
    monkeypatch.setenv("BOSS_OCR_EGO_SDK", str(override))
    assert ego_sdk.sdk_path() == override


@pytest.mark.skipif(sys.platform != "win32", reason="Windows window guard")
def test_minimized_mode_stops_on_restore_or_extra_window(monkeypatch):
    from services.boss_ocr import ego_desktop

    state = {"10": {"active": False, "minimized": True}}
    monkeypatch.setattr(ego_desktop, "windows", lambda: state)
    monkeypatch.setattr(ego_desktop, "placement", lambda *_: "viewing")
    binding = {"desktop": "d", "handle": 10, "mode": "minimized"}
    ego_desktop.check_window(binding)
    with pytest.raises(Halt):
        ego_desktop.check_window({"desktop": "d", "handle": 10})
    state["10"]["minimized"] = False
    with pytest.raises(Halt):
        ego_desktop.check_window(binding)
    state["10"]["minimized"] = True
    state["11"] = dict(state["10"])
    with pytest.raises(Halt):
        ego_desktop.check_window(binding)
    del state["11"]
    monkeypatch.setattr(ego_desktop, "placement", lambda *_: "moved")
    with pytest.raises(Halt):
        ego_desktop.check_window(binding)
