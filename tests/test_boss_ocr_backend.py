"""Offline contract tests. No browser, user account or external server is required."""

import asyncio
import json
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
        self.pause_detail = None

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

    def pause(self, state, diagnostic=None):
        self.reason = state
        self.pause_detail = diagnostic.model_dump() if diagnostic else None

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


def test_single_bad_capture_excludes_only_that_candidate():
    from services.boss_ocr.schema import CaptureRejected

    session = FakeSession(3)
    original = session.detail

    def detail(args, job, budget):
        if job["title"] == "工程师 1":
            raise CaptureRejected("正文截图像素异常")
        return original(args, job, budget)

    session.detail = detail
    result = collect(Collector(session, interval=0))
    assert [job["encrypt_job_id"] for job in result["jobs"]] == ["A_0~", "A_2~"]
    assert any("正文截图像素异常" in note for note in result["warnings"])

    def all_bad(*_):
        raise CaptureRejected("正文截图像素异常")

    session.detail = all_bad
    with pytest.raises(Halt, match="无通过核验"):
        collect(Collector(session, interval=0))

    def identity_change(*_):
        raise Halt("ID 不匹配", "paused")

    session.detail = identity_change
    with pytest.raises(Halt, match="ID 不匹配"):
        collect(Collector(session, interval=0))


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


def test_industry_split_keeps_page_cursor_and_detail_budget():
    from urllib.parse import parse_qs, urlsplit

    session = FakeSession()
    by_industry = {"100609,101001,101101": [0, 1, 2, 3, 4, 5], "101303": [1, 6]}
    visited = []

    def search(args, budget):
        params = parse_qs(urlsplit(args["url"]).query)
        assert params["degree"] == ["203"]
        industry = params["industry"][0]
        assert args["filters"]["公司行业"] == len(industry.split(","))
        visited.append(industry)
        ids = by_industry[industry]
        if visited.count(industry) % 2 == 0 and industry != "101303":
            ids = list(reversed(ids))
        return {
            "cards": [card(i) for i in ids],
            "more": False,
            "empty": False,
        }

    session.search = search

    def detail(args, job, budget):
        assert args["url"].endswith("page=1")
        assert parse_qs(urlsplit(args["url"]).query)["industry"] == [visited[-1]]
        session.details.append(job["url"])
        return dict(job, jd="岗位职责：食品检验", degree="本科"), False

    session.detail = detail
    collector = Collector(session, interval=0)

    def run(page):
        return collector.collect(
            Budget(10),
            ["食品检测员"],
            [CITY],
            1,
            4,
            False,
            True,
            page,
            4,
            {"industry": "100609,101001,101101,101303,101303", "degree": "203"},
        )

    first = run(1)
    assert first["summary"]["has_more"] and first["summary"]["next_page"] == 2
    assert len(first["jobs"]) == len(session.details) == 4
    assert set(visited) == set(by_industry)
    second = run(2)
    assert not second["summary"]["has_more"]
    assert len(second["jobs"]) == 3
    assert len(set(session.details)) == len(session.details) == 7
    assert {x["encrypt_job_id"] for x in first["jobs"] + second["jobs"]} == {
        f"A_{i}~" for i in range(7)
    }


def test_rejected_filter_is_scoped_to_one_task(credentials, monkeypatch):
    from services.boss_ocr.session import check_page_result

    session = FakeSession()
    client = BossOcrClient(session)
    client.state = "candidate"
    original = session.search

    def mismatch(args, budget):
        check_page_result(
            "search",
            args,
            {
                "status": "scope",
                "scope": {
                    "city": True,
                    "word": True,
                    "filters": {"公司行业": 1},
                    "industries": ["餐饮"],
                },
            },
            budget,
        )

    session.search = mismatch
    logs = []
    monkeypatch.setattr(
        "services.boss_ocr.client.logger.warning",
        lambda fmt, s: logs.append(json.loads(s)),
    )
    payload = {
        **PAYLOAD,
        "query": {"keywords": ["工程师"], "filters": {"industry": "餐饮,农/林/牧/渔"}},
    }
    with TestClient(create_app(lambda: client), headers=KEY) as api:
        failed = api.post(REGION, json=payload)
        assert failed.status_code == 409
        result = failed.json()["data"]["source_status"]["boss_zhipin"]
        assert result["error_code"] == "invalid_industry_filter"
        assert not result["retryable"] and "农/林/牧/渔" in result["error"]
        assert api.get("/health").json()["ready"] and session.reason is None
        assert logs[-1]["failure_stage"] == "search.scope"
        assert logs[-1]["missing_industries"] == ["农/林/牧/渔"]
        assert logs[-1]["expected_filters"] == {"公司行业": 2}
        assert logs[-1]["actual_filters"] == {"公司行业": 1}
        session.search = original
        assert api.post(REGION, json=PAYLOAD).status_code == 200
        assert client.state == "healthy"


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("unknown", "paused"),
        ("off_site", "paused"),
        ("scope", "invalid_parameter"),
        ("unstable", "boss_page_invalid"),
        ("missing", "boss_page_invalid"),
    ],
)
def test_classification(state, code):
    from services.boss_ocr.session import check_page_result

    with pytest.raises(Halt) as caught:
        check_page_result(
            "search",
            {},
            {"status": state, "scope": {"city": False, "word": True, "filters": {}}},
            Budget(2),
        )
    assert caught.value.code == code


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("rendered_filters", "boss_page_invalid"),
        ("parameter", "invalid_parameter"),
        ("path", "paused"),
    ],
)
def test_rendered_scope_mismatch_preserves_page(reason, code):
    from services.boss_ocr.session import check_page_result

    budget = Budget(5)
    with pytest.raises(Halt) as captured:
        check_page_result(
            "search",
            {"city": "南通", "word": "ADAS"},
            {
                "status": "scope",
                "reason": reason,
                "scope": {"city": False, "word": True, "filters": {}},
            },
            budget,
        )
    assert captured.value.code == code
    assert budget.diagnostic["city_match"] is False


def test_setup_lock_and_sticky_pause(tmp_path):
    s = Session(tmp_path)
    assert s.blocked() == "paused"
    with exclusive(tmp_path), pytest.raises(RuntimeError), exclusive(tmp_path):
        pass
    s.pause("account_restricted")
    assert Session(tmp_path).blocked() == "account_restricted"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows window guard")
@pytest.mark.asyncio
async def test_pause_diagnostic_survives_restart(tmp_path, monkeypatch):
    from services.boss_ocr import client, ego_desktop

    session = Session(tmp_path)
    for name in ("desktop.json", "ego-space.json"):
        (tmp_path / name).write_text("{}", encoding="utf8")
    session.desktop = {"handle": 10, "desktop": "d", "mode": "dedicated"}
    session.sdk = SimpleNamespace(meta={"id": "private", "target": "private"})
    monkeypatch.setattr(session, "close", lambda: None)
    monkeypatch.setattr(
        ego_desktop, "windows", lambda: {"10": {"active": False, "minimized": False}}
    )
    monkeypatch.setattr(ego_desktop, "placement", lambda *_: "viewing")
    events = []
    monkeypatch.setattr(
        client.logger, "warning", lambda fmt, *args: events.append(fmt % args)
    )
    c = BossOcrClient(session)
    try:
        c.begin_verification(manual=True)
        await asyncio.gather(c.operation, return_exceptions=True)
        worker = c.health_sample()["workers"][WORKER]
        detail = worker["pause_detail"]
        assert detail["operation_id"] == worker["verification"]["operation_id"]
        assert detail["failure_stage"] == "check.before"
        assert "专用桌面" in detail["message"] and detail["elapsed_ms"] >= 0
        assert worker["unavailable_reason"] == "paused" and not worker["can_accept"]
        event = json.loads(events[-1])
        assert (
            event["worker_id"] == WORKER
            and event["operation_id"] == detail["operation_id"]
        )
        assert event["window_count"] == 1 and event["window_handle"] == 10
        assert event["window_minimized"] is False and event["window_active"] is False
        assert event["desktop_status"] == "viewing" and "private" not in events[-1]
        assert "window_handle" not in detail
    finally:
        await c.shutdown()
    with TestClient(create_app(lambda: BossOcrClient(Session(tmp_path)))) as api:
        assert api.get("/health").json()["workers"][WORKER]["pause_detail"] == detail
        (tmp_path / "PAUSED").unlink()
        assert not api.get("/health").json()["workers"][WORKER].get("pause_detail")


@pytest.mark.asyncio
async def test_unexpected_scrape_failure_does_not_expose_raw_exception():
    session = FakeSession()

    def fail(*args):
        raise RuntimeError("private-cookie-or-page-content")

    session.search = fail
    c = BossOcrClient(session)
    c.state = "candidate"
    try:
        with pytest.raises(BackendFailure):
            await c.scrape_many(["a"], [CITY], 1)
        worker = c.worker_status()[WORKER]
        assert worker["pause_detail"]["operation_id"]
        assert "RuntimeError" in worker["pause_detail"]["message"]
        assert "private-cookie" not in json.dumps(worker)
    finally:
        await c.shutdown()


def test_pause_diagnostic_for_legacy_stop_and_missing_binding(tmp_path):
    with TestClient(create_app(lambda: BossOcrClient(Session(tmp_path)))) as api:

        def reason():
            return api.get("/health").json()["workers"][WORKER]["pause_detail"][
                "message"
            ]

        assert "ego-space.json" in reason()
        (tmp_path / "ego-space.json").touch()
        assert "desktop.json" in reason()
        (tmp_path / "PAUSED").write_text("paused", encoding="utf8")
        assert "未记录" in reason()
        (tmp_path / "STOP").touch()
        assert "STOP" in reason()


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

                def fail_check(budget):
                    raise Halt("采集窗口位于前台", "paused")

                new.state.client.session.verify = fail_check
                started = api.post(HEALTH, json={"manual": True, "worker_id": WORKER})
                op = started.json()["data"]["verification_operations"][WORKER]
                for _ in range(50):
                    health = api.get(HEALTH).json()["data"]
                    worker = health["workers"][WORKER]
                    if worker["verification"]["state"] == "failed":
                        break
                    time.sleep(0.01)
                assert worker["pause_detail"]["operation_id"] == op["operation_id"]
                assert worker["pause_detail"]["message"] == "采集窗口位于前台"
                assert health["capacity"]["dispatchable"] == 0


def test_sdk_explains_ownership_loss_without_copying_stderr(tmp_path, monkeypatch):
    from services.boss_ocr import ego_sdk

    response = SimpleNamespace(
        stdout=b"",
        stderr=b"Error: Space ownership changed; paused\nprivate data",
        returncode=1,
    )
    monkeypatch.setattr(ego_sdk, "sdk_path", lambda: tmp_path / "sdk")
    monkeypatch.setattr(ego_sdk.subprocess, "run", lambda *a, **kw: response)
    with pytest.raises(Halt, match="归属已变化") as error:
        ego_sdk.SDK(tmp_path).call("check")
    assert "private" not in str(error.value)


def test_sdk_timeout_cleans_reply_and_pauses(tmp_path, monkeypatch):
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
        client.session.pause("security_verification")
        resp = api.post(REGION, json=PAYLOAD)
        status = resp.json()["data"]["source_status"]["boss_zhipin"]
        assert status["error_code"] == "boss_workers_security_verification"
        assert not status["retryable"] and not client.session.searches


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
def test_ordinary_window_accepts_restore_but_rejects_extra_window(monkeypatch):
    from services.boss_ocr import ego_desktop

    state = {"10": {"active": False, "minimized": True}}
    monkeypatch.setattr(ego_desktop, "windows", lambda: state)
    monkeypatch.setattr(ego_desktop, "placement", lambda *_: "viewing")
    binding = {"desktop": "d", "handle": 10, "mode": "minimized"}
    ego_desktop.check_window(binding)
    with pytest.raises(Halt):
        ego_desktop.check_window({"desktop": "d", "handle": 10})
    state["10"]["minimized"] = False
    ego_desktop.check_window(binding)
    state["10"]["minimized"] = True
    state["11"] = dict(state["10"])
    with pytest.raises(Halt):
        ego_desktop.check_window(binding)
    del state["11"]
    monkeypatch.setattr(ego_desktop, "placement", lambda *_: "moved")
    with pytest.raises(Halt):
        ego_desktop.check_window(binding)


def rolling(session, seen, size=4):
    return Collector(session, interval=0).collect(
        Budget(5), ["工程师"], [CITY], 1, size, True, True, 2, size, {}, boss_seen=seen
    )


@pytest.mark.parametrize(
    "order,expected",
    [
        ([9, 0, 1, 2, 3, 4, 5, 6, 7], [9, 4, 5, 6]),
        ([0, 2, 3, 4, 5, 6, 7], [4, 5, 6, 7]),
        ([2, 0, 4, 1, 5, 3, 6, 7], [4, 5, 6, 7]),
    ],
)
def test_rolling_repositions_after_restart(order, expected):
    s = FakeSession()
    s.cards = [card(i) for i in order]
    r = rolling(s, [f"A_{i}~" for i in range(4)])
    assert [j["encrypt_job_id"] for j in r["jobs"]] == [f"A_{i}~" for i in expected]
    assert len(s.details) == 4 and r["summary"]["boss_batch"]["complete"]


@pytest.mark.parametrize("count", [2, 3, 4])
def test_unconfirmed_tail_keeps_trusted_details(count):
    class SlowTail(FakeSession):
        def search(self, args, budget):
            if args.get("advance"):
                check_page_result(
                    "search", args, {"status": "growth_unconfirmed"}, budget
                )
            return {"cards": self.cards, "empty": False, "more": None}

    from services.boss_ocr.session import check_page_result

    result = rolling(SlowTail(count), [])
    assert len(result["jobs"]) == min(3, count)
    summary = result["summary"]
    assert not summary["boss_batch"]["complete"]
    assert summary["pages_fetched"] == 0
    assert summary["has_more"] is None and summary["next_page"] is None


def test_rolling_preserves_hole():
    s = FakeSession()
    s.cards[1] = {"title": "缺链接"}
    r = rolling(s, [])
    assert len(r["jobs"]) == 3
    assert r["summary"]["boss_batch"]["slots"] == ["A_0~", None, "A_2~", "A_3~"]
    assert r["summary"]["has_more"] is None and r["summary"]["next_page"] is None
    assert not r["summary"]["boss_batch"]["complete"]


def test_rolling_rejected_detail_counts_slot():
    s = FakeSession()
    s.reject.add("工程师 1")
    r = rolling(s, [])
    assert len(r["jobs"]) == 3 and r["summary"]["boss_batch"]["complete"]
    assert (
        rolling(s, r["summary"]["boss_batch"]["slots"])["jobs"][0]["encrypt_job_id"]
        == "A_4~"
    )


def test_title_conflict_is_local():
    from services.boss_ocr.recognize import evidence
    from services.boss_ocr.schema import CaptureRejected

    with pytest.raises(CaptureRejected):
        evidence(
            card(1),
            {"row": dict(card(1), title="different"), "card": card(1)},
            "unused",
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows window guard")
def test_bind_single_window_preserves_saved_mode_in_foreground(monkeypatch, tmp_path):
    from services.boss_ocr import ego_desktop

    view = SimpleNamespace(
        is_pinned=lambda: False,
        is_app_pinned=lambda: False,
        desktop=SimpleNamespace(id="workspace"),
    )
    monkeypatch.setitem(sys.modules, "pyvda", SimpleNamespace(AppView=lambda hwnd: view))
    monkeypatch.setattr(
        ego_desktop, "windows", lambda: {"10": {"active": True, "minimized": False}}
    )

    monkeypatch.setattr(ego_desktop, "placement", lambda *_: "viewing")
    ego_desktop.bind_single_window(tmp_path)

    binding = json.loads((tmp_path / "desktop.json").read_text("utf8"))
    assert binding == {"handle": 10, "desktop": "workspace", "mode": "minimized"}
    ego_desktop.check_window(binding)


def test_rolling_partial_through_http(credentials):
    c = fake_client()
    c.session.cards[1] = {"title": "未确定"}
    with TestClient(create_app(lambda: c), headers=KEY) as api:
        api.post(HEALTH, json={})
        for _ in range(60):
            if api.get(HEALTH).json()["data"]["dispatchable_workers"]:
                break
            time.sleep(0.01)
        response = api.post(
            REGION,
            json={
                **PAYLOAD,
                "collection": {
                    "detail_level": "description",
                    "max_records_per_source": 4,
                    "boss_seen": [],
                },
            },
        )
        result = response.json()["data"]
        meta = result["source_status"]["boss_zhipin"]
        assert len(result["jobs"]) == 3, meta
        assert meta["boss_batch"]["slots"] == ["A_0~", None, "A_2~", "A_3~"]
        assert meta.get("has_more") is None and meta.get("next_page") is None
