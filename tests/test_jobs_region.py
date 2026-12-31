# -*- coding: utf-8 -*-
"""``/api/jobs/region-search`` 共享接口契约与稳定性测试。

覆盖：
- 成功返回统一信封 + data.request/summary/source_status/jobs
- region_job_market_scan (1).yml 同款 payload 的字段兼容
- 空 keyword → 统一 422 信封（保留 HTTP 422）
- 重复 sources 去重
- BOSS 熔断冷却中不触碰 BOSS 客户端，返回非重试型状态
- BOSS 风控（BossAccessLimitedError）返回非重试型 source_status，且不影响智联
- 智联全部组合失败 → source_status.zhilian.ok=False
- on_source_error=fail 时整体失败返回非 5xx 的非重试码
"""

import pytest
import httpx
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from api import jobs_region
from services.boss_zhipin_client import BossAccessLimitedError
from utils import zhilian_filters
from utils.responses import validation_exception_handler


# ─────────────── 测试替身 ───────────────

class _FakeBossClient:
    """记录调用并按脚本返回/抛错的 BOSS 客户端替身。"""

    def __init__(self, *, jobs=None, raises=None):
        self.calls = []
        self._jobs = jobs or []
        self._raises = raises

    async def scrape_many(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self._raises is not None:
            raise self._raises
        return {
            "summary": {"combinations": 1, "pages_fetched": 1, "total_jobs": len(self._jobs)},
            "jobs": self._jobs,
            "warnings": [],
        }


class _FakeZhilianClient:
    def __init__(self, *, jobs=None, summary=None):
        self.calls = []
        self._jobs = jobs or []
        self._last_scrape_summary = summary or {
            "combinations": 1,
            "failed_combinations": 0,
            "pages_fetched": 1,
            "pages_requested": 1,
        }

    async def scrape_many(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"jobs": list(self._jobs), "summary": dict(self._last_scrape_summary)}


def _boss_job():
    return {
        "job_name": "BOSS前端工程师",
        "company_name": "BOSS公司",
        "salary": "15-25K",
        "city": "深圳",
        "encrypt_job_id": "boss-1",
        "keyword": "前端",
    }


def _zhilian_job():
    return {
        "name": "智联前端工程师",
        "companyName": "智联公司",
        "salary": "10-20K",
        "positionNumber": "zl-1",
        "positionURL": "https://example.com/zl-1",
        "_query_keyword": "前端",
    }


@pytest.fixture
def client():
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.include_router(jobs_region.router, prefix="/api")
    # 每个用例前重置 BOSS 熔断器，避免用例间串扰
    jobs_region._boss_circuit.reset()
    jobs_region.set_boss_region_search_proxy_enabled(False)
    with TestClient(app) as test_client:
        yield test_client
    jobs_region._boss_circuit.reset()
    jobs_region.set_boss_region_search_proxy_enabled(False)


def _payload(**overrides):
    base = {
        "region": {
            "country": "CN",
            "province": "广东",
            "city": "深圳",
            "district": None,
            "platform_hints": {"zhilian_city_id": "765", "boss_city_code": 101280600},
        },
        "query": {"keywords": ["前端"], "keyword_mode": "any"},
        "sources": ["zhilian", "boss_zhipin"],
        "collection": {
            "max_pages_per_source": 1,
            "max_records_per_source": 20,
            "detail_level": "summary",
            "timeout_seconds": 90.0,
            "on_source_error": "continue",
        },
        "output": {"deduplicate": True, "include_raw": False, "include_source_metadata": True},
    }
    base.update(overrides)
    return base


# ─────────────── 用例 ───────────────

def test_busy_worker_does_not_trip_source_circuit(client, monkeypatch):
    from services.boss_zhipin_client import BossWorkersBusyError

    monkeypatch.setattr(jobs_region, "_boss_client", _FakeBossClient(
        raises=BossWorkersBusyError(worker_status={"a": {"state": "healthy", "in_flight": 1}}),
    ))
    response = client.post("/api/jobs/region-search", json=_payload(sources=["boss_zhipin"]))
    status = response.json()["data"]["source_status"]["boss_zhipin"]
    assert status["error_code"] == "boss_workers_busy"
    assert status["retryable"] is True
    assert status["retry_after_seconds"] == 5
    assert not jobs_region._boss_circuit.state()[0]
    monkeypatch.setattr(jobs_region, "_boss_client", _FakeBossClient(jobs=[_boss_job()]))
    response = client.post("/api/jobs/region-search", json=_payload(sources=["boss_zhipin"]))
    assert response.json()["data"]["source_status"]["boss_zhipin"]["ok"] is True


def test_circuit_deadline_includes_timezone():
    from datetime import datetime, timezone

    circuit = jobs_region._BossCircuitBreaker()
    circuit.trip(seconds=5, reason="test")
    _, deadline, _, _ = circuit.state()
    parsed = datetime.fromisoformat(deadline)
    assert parsed.tzinfo is not None
    assert 0 < (parsed - datetime.now(timezone.utc)).total_seconds() <= 5

def test_zhilian_food_industry_maps_to_native_code():
    assert zhilian_filters.build_filters(
        {"industry": "食品/饮品/烟酒制造"}
    ) == {"S_SOU_JD_INDUSTRY_LEVEL": "500100000"}


def test_success_dual_source_envelope(client, monkeypatch):
    monkeypatch.setattr(jobs_region, "_boss_client", _FakeBossClient(jobs=[_boss_job()]))
    monkeypatch.setattr(jobs_region, "get_zhilian_client", lambda: _FakeZhilianClient(jobs=[_zhilian_job()]))

    resp = client.post("/api/jobs/region-search", json=_payload())
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 200
    assert set(["request", "summary", "source_status", "jobs"]).issubset(body["data"].keys())
    data = body["data"]
    assert data["summary"]["total"] == 2
    assert set(data["summary"]["sources_succeeded"]) == {"zhilian", "boss_zhipin"}
    assert data["source_status"]["zhilian"]["ok"] is True
    assert data["source_status"]["boss_zhipin"]["ok"] is True


def test_yaml_style_payload_compat(client, monkeypatch):
    """使用 region_job_market_scan (1).yml 构造的字段形态，响应字段保持兼容。"""
    monkeypatch.setattr(jobs_region, "_boss_client", _FakeBossClient(jobs=[_boss_job()]))
    monkeypatch.setattr(jobs_region, "get_zhilian_client", lambda: _FakeZhilianClient(jobs=[_zhilian_job()]))

    resp = client.post("/api/jobs/region-search", json=_payload())
    assert resp.status_code == 200
    data = resp.json()["data"]
    # YAML 依赖的关键字段必须存在
    assert "sources_failed" in data["summary"]
    for source in ("zhilian", "boss_zhipin"):
        status = data["source_status"][source]
        assert set(["ok", "error", "warnings"]).issubset(status.keys())
    job = data["jobs"][0]
    for key in ("job_name", "source", "company", "salary", "location", "links"):
        assert key in job


def test_empty_keyword_returns_422_envelope(client):
    resp = client.post("/api/jobs/region-search", json=_payload(query={"keywords": ["  "], "keyword_mode": "any"}))
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == 422
    assert body["message"] == "请求参数错误"
    assert body["data"]["errors"]


def test_duplicate_sources_deduped(client, monkeypatch):
    fake_boss = _FakeBossClient(jobs=[_boss_job()])
    monkeypatch.setattr(jobs_region, "_boss_client", fake_boss)
    monkeypatch.setattr(jobs_region, "get_zhilian_client", lambda: _FakeZhilianClient(jobs=[_zhilian_job()]))

    resp = client.post("/api/jobs/region-search", json=_payload(sources=["boss_zhipin", "boss_zhipin"]))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["request"]["sources"] == ["boss_zhipin"]
    assert list(data["source_status"].keys()) == ["boss_zhipin"]
    # 去重后只跑一次
    assert len(fake_boss.calls) == 1


def test_boss_region_search_proxies_to_single_process_service(client, monkeypatch):
    calls = []

    class _FailingLocalBossClient:
        async def scrape_many(self, *args, **kwargs):
            raise AssertionError("main region-search must proxy BOSS to boss_server")

    class _FakeAsyncClient:
        def __init__(self, *, timeout, trust_env):
            self.timeout = timeout
            self.trust_env = trust_env

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, *, json, headers):
            calls.append({"url": url, "json": json, "headers": headers})
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "message": "ok",
                    "data": {
                        "jobs": [{"source": "boss_zhipin", "source_job_id": "boss-1"}],
                        "source_status": {
                            "boss_zhipin": {
                                "ok": True,
                                "error": None,
                                "warnings": [],
                                "pages_fetched": 1,
                                "queries_attempted": 1,
                                "pages_requested": 1,
                                "region_code": 101280600,
                                "total": 1,
                                "has_more": False,
                                "next_page": 2,
                                "worker_id": "boss-a",
                                "worker_status": {"boss-a": {"state": "ok"}},
                            }
                        },
                    },
                },
            )

    jobs_region.set_boss_region_search_proxy_enabled(True)
    monkeypatch.setattr(jobs_region, "_boss_client", _FailingLocalBossClient())
    monkeypatch.setattr(jobs_region._settings, "BOSS_SERVICE_URL", "http://boss.local")
    monkeypatch.setattr(jobs_region._settings, "BOSS_SERVICE_API_KEY", "internal-key", raising=False)
    monkeypatch.setattr(jobs_region._settings, "BOSS_PROXY_TIMEOUT_SEC", 3.0, raising=False)
    monkeypatch.setattr(jobs_region.httpx, "AsyncClient", _FakeAsyncClient)

    resp = client.post("/api/jobs/region-search", json=_payload(sources=["boss_zhipin"]))

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["jobs"][0]["source"] == "boss_zhipin"
    assert data["jobs"][0]["source_job_id"] == "boss-1"
    assert data["source_status"]["boss_zhipin"]["worker_id"] == "boss-a"
    assert calls[0]["url"] == "http://boss.local/api/jobs/region-search"
    assert calls[0]["json"]["sources"] == ["boss_zhipin"]
    assert calls[0]["headers"] == {"x-api-key": "internal-key"}


def test_boss_cooling_skips_client(client, monkeypatch):
    fake_boss = _FakeBossClient(jobs=[_boss_job()])
    monkeypatch.setattr(jobs_region, "_boss_client", fake_boss)
    # 预先拉闸熔断
    jobs_region._boss_circuit.trip(seconds=600, reason="测试冷却")

    resp = client.post("/api/jobs/region-search", json=_payload(sources=["boss_zhipin"]))
    # 仅 BOSS 且冷却（非重试型失败）→ 非 5xx 的 409
    assert resp.status_code == 409
    status = resp.json()["data"]["source_status"]["boss_zhipin"]
    assert status["ok"] is False
    assert status["error_code"] == "boss_cooling_down"
    assert status["retryable"] is False
    assert status["retry_after_seconds"] is not None
    # 冷却期内不触碰 BOSS 客户端
    assert fake_boss.calls == []


def test_boss_access_limited_non_retry(client, monkeypatch):
    fake_boss = _FakeBossClient(
        raises=BossAccessLimitedError(
            "访问受限",
            retry_after_seconds=1800,
            worker_status={"boss-a": {"state": "cooldown", "in_flight": 0}},
        )
    )
    monkeypatch.setattr(jobs_region, "_boss_client", fake_boss)
    monkeypatch.setattr(jobs_region, "get_zhilian_client", lambda: _FakeZhilianClient(jobs=[_zhilian_job()]))

    resp = client.post("/api/jobs/region-search", json=_payload())
    # 智联成功 → 整体 200
    assert resp.status_code == 200
    status = resp.json()["data"]["source_status"]["boss_zhipin"]
    assert status["ok"] is False
    assert status["error_code"] == "boss_access_limited"
    assert status["retryable"] is False
    assert status["retry_after_seconds"] is not None
    assert status["worker_status"]["boss-a"]["state"] == "cooldown"
    # 熔断器已开启
    is_open, _, _, _ = jobs_region._boss_circuit.state()
    assert is_open is True


def test_zhilian_all_failed_marks_not_ok(client, monkeypatch):
    summary = {"combinations": 1, "failed_combinations": 1, "pages_fetched": 0, "pages_requested": 1}
    monkeypatch.setattr(
        jobs_region,
        "get_zhilian_client",
        lambda: _FakeZhilianClient(jobs=[], summary=summary),
    )

    resp = client.post("/api/jobs/region-search", json=_payload(sources=["zhilian"]))
    # 智联失败是可重试的瞬时错误 → 503
    assert resp.status_code == 503
    status = resp.json()["data"]["source_status"]["zhilian"]
    assert status["ok"] is False
    assert status["error_code"] == "zhilian_all_failed"


def test_boss_detail_records_capped_server_side(client, monkeypatch):
    """BOSS 逐条详情（description）时，服务端对单轮记录数做安全上限，避免慢采超时。"""
    fake_boss = _FakeBossClient(jobs=[_boss_job()])
    monkeypatch.setattr(jobs_region, "_boss_client", fake_boss)
    monkeypatch.setattr(jobs_region._settings, "REGION_JOBS_BOSS_MAX_DETAIL_RECORDS", 15)

    collection = {
        "max_pages_per_source": 3,
        "max_records_per_source": 50,
        "detail_level": "description",
        "timeout_seconds": 90.0,
        "on_source_error": "continue",
    }
    resp = client.post(
        "/api/jobs/region-search",
        json=_payload(sources=["boss_zhipin"], collection=collection),
    )
    assert resp.status_code == 200
    # scrape_many 第 4 个位置参数是 max_items_per_query，应被收敛到 15（单关键词）
    args, _kwargs = fake_boss.calls[0]
    assert args[3] == 15
    warnings = resp.json()["data"]["source_status"]["boss_zhipin"]["warnings"]
    assert any("安全上限" in w for w in warnings)


def test_boss_summary_not_capped(client, monkeypatch):
    """summary 快速路径不受详情安全上限影响，仍按请求量抓取。"""
    fake_boss = _FakeBossClient(jobs=[_boss_job()])
    monkeypatch.setattr(jobs_region, "_boss_client", fake_boss)
    monkeypatch.setattr(jobs_region._settings, "REGION_JOBS_BOSS_MAX_DETAIL_RECORDS", 15)

    collection = {
        "max_pages_per_source": 3,
        "max_records_per_source": 50,
        "detail_level": "summary",
        "timeout_seconds": 90.0,
        "on_source_error": "continue",
    }
    resp = client.post(
        "/api/jobs/region-search",
        json=_payload(sources=["boss_zhipin"], collection=collection),
    )
    assert resp.status_code == 200
    args, _kwargs = fake_boss.calls[0]
    assert args[3] == 50


def test_boss_pagination_cursor_exposed_and_start_page_threaded(client, monkeypatch):
    """BOSS 透出翻页游标 total/has_more/next_page，且 start_page 透传到客户端。"""

    class _PagedBoss:
        def __init__(self):
            self.calls = []

        async def scrape_many(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            start_page = args[6]
            return {
                "summary": {
                    "combinations": 1,
                    "pages_fetched": 1,
                    "total_jobs": 1,
                    "start_page": start_page,
                    "next_page": start_page + 1,
                    "has_more": True,
                    "total_count": 300,
                    "res_count": 450,
                },
                "jobs": [_boss_job()],
                "warnings": [],
            }

    fake = _PagedBoss()
    monkeypatch.setattr(jobs_region, "_boss_client", fake)

    collection = {
        "max_pages_per_source": 1,
        "max_records_per_source": 15,
        "start_page": 3,
        "detail_level": "description",
        "timeout_seconds": 90.0,
        "on_source_error": "continue",
    }
    resp = client.post(
        "/api/jobs/region-search",
        json=_payload(sources=["boss_zhipin"], collection=collection),
    )
    assert resp.status_code == 200
    status = resp.json()["data"]["source_status"]["boss_zhipin"]
    assert status["has_more"] is True
    assert status["next_page"] == 4
    assert status["total"] == 300
    # start_page 透传（scrape_many 第 7 个位置参数）
    args, _kwargs = fake.calls[0]
    assert args[6] == 3


def test_boss_default_start_page_is_one(client, monkeypatch):
    """未显式传 start_page 时默认从第 1 页开始（外部 YAML 兼容）。"""
    fake_boss = _FakeBossClient(jobs=[_boss_job()])
    monkeypatch.setattr(jobs_region, "_boss_client", fake_boss)
    monkeypatch.setattr(jobs_region, "get_zhilian_client", lambda: _FakeZhilianClient(jobs=[_zhilian_job()]))

    resp = client.post("/api/jobs/region-search", json=_payload())
    assert resp.status_code == 200
    args, _kwargs = fake_boss.calls[0]
    assert args[6] == 1


def test_boss_worker_metadata_exposed_compatibly(client, monkeypatch):
    """BOSS worker pool metadata 作为 source_status 扩展字段透出，不破坏旧字段。"""

    class _WorkerMetaBoss:
        def __init__(self):
            self.calls = []

        async def scrape_many(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return {
                "summary": {
                    "combinations": 1,
                    "pages_fetched": 1,
                    "total_jobs": 1,
                    "worker_id": "boss-a",
                    "worker_status": {
                        "boss-a": {
                            "state": "healthy",
                            "in_flight": 0,
                            "proxy_id": "boss-proxy-a",
                            "proxy_state": "leased",
                            "local_proxy_url_masked": "http://user:***@127.0.0.1:18081",
                        },
                    },
                },
                "jobs": [_boss_job()],
                "warnings": [],
            }

    monkeypatch.setattr(jobs_region, "_boss_client", _WorkerMetaBoss())

    resp = client.post("/api/jobs/region-search", json=_payload(sources=["boss_zhipin"]))

    assert resp.status_code == 200
    status = resp.json()["data"]["source_status"]["boss_zhipin"]
    assert status["ok"] is True
    assert status["worker_id"] == "boss-a"
    assert status["worker_status"]["boss-a"]["state"] == "healthy"
    assert status["worker_status"]["boss-a"]["proxy_id"] == "boss-proxy-a"
    assert status["worker_status"]["boss-a"]["proxy_state"] == "leased"
    assert "secret" not in status["worker_status"]["boss-a"]["local_proxy_url_masked"]
    assert set(["ok", "error", "warnings"]).issubset(status.keys())


def test_boss_generic_error_exposes_worker_status(client, monkeypatch):
    """BOSS 通用异常也要带 worker_status，便于灰度定位是哪一个 worker 异常。"""

    class _ErrorBoss:
        async def scrape_many(self, *args, **kwargs):
            raise RuntimeError("浏览器异常")

        def worker_status(self):
            return {"boss-a": {"state": "healthy", "in_flight": 0}}

    monkeypatch.setattr(jobs_region, "_boss_client", _ErrorBoss())

    resp = client.post("/api/jobs/region-search", json=_payload(sources=["boss_zhipin"]))

    assert resp.status_code == 503
    status = resp.json()["data"]["source_status"]["boss_zhipin"]
    assert status["error_code"] == "boss_error"
    assert status["worker_status"]["boss-a"]["state"] == "healthy"


def test_on_source_error_fail_returns_non_retry_code(client, monkeypatch):
    fake_boss = _FakeBossClient(raises=BossAccessLimitedError("访问受限"))
    monkeypatch.setattr(jobs_region, "_boss_client", fake_boss)
    monkeypatch.setattr(jobs_region, "get_zhilian_client", lambda: _FakeZhilianClient(jobs=[_zhilian_job()]))

    collection = {
        "max_pages_per_source": 1,
        "max_records_per_source": 20,
        "detail_level": "summary",
        "timeout_seconds": 90.0,
        "on_source_error": "fail",
    }
    resp = client.post("/api/jobs/region-search", json=_payload(collection=collection))
    # fail 模式下只要有失败即整体失败；失败源为 BOSS 风控（非重试）→ 409
    assert resp.status_code == 409
    data = resp.json()["data"]
    assert data["source_status"]["boss_zhipin"]["ok"] is False
    assert "boss_zhipin" in data["summary"]["sources_failed"]


# ─────────────── salary 档位统一（智联侧档位→区间转换） ───────────────

@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("3K以下", "0,3000"),
        ("3-5K", "3001,5000"),
        ("5-10K", "5001,10000"),
        ("10-20K", "10001,20000"),
        ("20-50K", "20001,50000"),
        ("50K以上", "50000,999999"),
        ("10-20k", "10001,20000"),  # 大小写不敏感
    ],
)
def test_zhilian_salary_tier_to_range(token, expected):
    """面板统一档位标签 → 智联原生 min,max 区间。"""
    assert zhilian_filters.map_value("salary", token) == expected


def test_zhilian_salary_passthrough_range_unchanged():
    """已是 min,max 形式的输入（手动调用方）原样透传，向后兼容。"""
    assert zhilian_filters.map_value("salary", "10001,20000") == "10001,20000"


def test_zhilian_salary_unlimited_dropped():
    """不限 → 不写入该字段。"""
    assert zhilian_filters.build_filters({"salary": "不限"}) == {}


# ─────────────── 可用过滤维度发现接口 ───────────────

def test_region_search_filters_endpoint(client):
    resp = client.get("/api/jobs/region-search/filters")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 200
    dims = {d["key"]: d for d in body["data"]["dimensions"]}

    # 10 维度齐全（以 JobFilters schema 为准）
    assert set(dims) == {
        "education", "experience", "salary", "company_type", "company_scale",
        "industry", "position_type", "district", "stage", "subway",
    }
    # 支持矩阵：company_type/position_type/subway 仅智联，stage 仅 BOSS
    assert dims["company_type"]["sources"] == ["zhilian"]
    assert dims["position_type"]["sources"] == ["zhilian"]
    assert dims["subway"]["sources"] == ["zhilian"]
    assert dims["stage"]["sources"] == ["boss_zhipin"]
    # 通用维度双源
    assert set(dims["education"]["sources"]) == {"zhilian", "boss_zhipin"}
    # district 不吐全量区县，只标 dynamic_by_city
    assert dims["district"]["options"] == []
    assert dims["district"]["dynamic_by_city"] is True
    # salary 走档位标签（有 note，不吐 options）
    assert dims["salary"]["options"] == []
    assert "note" in dims["salary"]
    # 常规维度有可选标签
    assert len(dims["education"]["options"]) > 0



def _run_region(client, monkeypatch, region, *, district=None, boss_jobs=None, zhi_jobs=None):
    boss = _FakeBossClient(jobs=boss_jobs)
    zhi = _FakeZhilianClient(jobs=zhi_jobs)
    monkeypatch.setattr(jobs_region, "_boss_client", boss)
    monkeypatch.setattr(jobs_region, "get_zhilian_client", lambda: zhi)
    payload = _payload(region=region, query={"keywords": ["化验员"], "filters": {"district": district}})
    body = client.post("/api/jobs/region-search", json=payload).json()
    return body, boss, zhi


def test_xinjiang_aliases_and_native_district_filters(client, monkeypatch):
    for name in ("昌吉", "昌吉回族自治州"):
        body, boss, zhi = _run_region(client, monkeypatch, {"city": name, "province": "新疆"}, district="阜康市")
        assert body["code"] == 200
        assert boss.calls[0][0][1] == [101130300]
        assert boss.calls[0][0][8]["multiBusinessDistrict"] == "652302"
        assert zhi.calls[0][1]["city_id_overrides"] == {name: "894"}
        assert zhi.calls[0][1]["filters"]["S_SOU_WORK_CITY"] == "5219"


def test_explicit_codes_control_district_scope_and_warnings(client, monkeypatch):
    region = {"city": "深圳", "platform_hints": {"boss_city_code": 101130300, "zhilian_city_id": "894"}}
    body, boss, zhi = _run_region(client, monkeypatch, region, district="昌吉市")
    status = body["data"]["source_status"]
    assert all(s["ok"] and any("编码" in w for w in s["warnings"]) for s in status.values())
    assert boss.calls[0][0][8]["multiBusinessDistrict"] == "652301"
    assert zhi.calls[0][1]["filters"]["S_SOU_WORK_CITY"] == "5218"
    assert body["data"]["request"]["region"]["city"] == "深圳"


def test_baiyang_dual_platform_codes(client, monkeypatch):
    body, boss, zhi = _run_region(client, monkeypatch, {"province": "新疆", "city": "白杨市"})
    assert body["code"] == 200
    assert boss.calls[0][0][1] == [101132700]
    assert zhi.calls[0][1]["city_id_overrides"] == {"白杨市": "659012"}


@pytest.mark.parametrize("district,boss_code,zhi_code", [
    ("城口县", "500229", "2346"),
    ("丰都县", "500230", "2342"),
    ("垫江县", "500231", "2341"),
    ("忠县", "500233", "2337"),
    ("云阳县", "500235", "2339"),
    ("奉节县", "500236", "2343"),
    ("巫山县", "500237", "2344"),
    ("巫溪县", "500238", "2345"),
    ("石柱土家族自治县", "500240", "2433"),
    ("秀山土家族苗族自治县", "500241", "2434"),
    ("酉阳土家族苗族自治县", "500242", "2435"),
    ("彭水苗族土家族自治县", "500243", "2436"),
])
def test_chongqing_county_filters(client, monkeypatch, district, boss_code, zhi_code):
    body, boss, zhi = _run_region(client, monkeypatch, {"city": "重庆市"}, district=district)
    assert body["code"] == 200
    assert boss.calls[0][0][1] == [101040100]
    assert boss.calls[0][0][8]["multiBusinessDistrict"] == boss_code
    assert zhi.calls[0][1]["filters"]["S_SOU_WORK_CITY"] == zhi_code


@pytest.mark.parametrize("city,ok,failed", [
    ("东沙群岛", "boss_zhipin", "zhilian"),
    ("雄安新区", "zhilian", "boss_zhipin"),
])
def test_one_platform_can_search_independently(client, monkeypatch, city, ok, failed):
    body, boss, zhi = _run_region(client, monkeypatch, {"city": city})
    assert body["code"] == 200
    status = body["data"]["source_status"]
    assert status[ok]["ok"] and not status[failed]["ok"]
    assert status[failed]["retryable"] is False
    assert bool(boss.calls) == (ok == "boss_zhipin")
    assert bool(zhi.calls) == (ok == "zhilian")


@pytest.mark.parametrize("region,district", [
    ({"city": "昌吉", "province": "甘肃"}, None),
    ({"city": "昌吉"}, "朝阳区"),
    ({"city": "成都"}, "奉节县"),
    ({"city": "昌吉"}, "天山区,阜康市"),
])
def test_invalid_scope_never_scrapes(client, monkeypatch, region, district):
    body, boss, zhi = _run_region(client, monkeypatch, region, district=district)
    assert body["code"] == 409
    assert not boss.calls and not zhi.calls


def test_work_location_never_inherits_query(client, monkeypatch):
    region = {"city": "乌鲁木齐", "province": "新疆", "district": "天山区"}
    body, _, _ = _run_region(
        client, monkeypatch, region,
        boss_jobs=[_boss_job(), {**_boss_job(), "city": None, "encrypt_job_id": "missing"}],
        zhi_jobs=[
            {**_zhilian_job(), "province": "乌鲁木齐", "address": "昌吉回族自治州·阜康市"},
            {**_zhilian_job(), "positionNumber": "zl-2", "address": "未知地点 某街道"},
            {**_zhilian_job(), "positionNumber": "zl-3", "address": "厦门 思明 莲前"},
        ],
    )
    data = body["data"]
    assert data["request"]["region"]["district"] == "天山区"
    places = {j["source_job_id"]: j["location"] for j in data["jobs"]}
    assert (places["boss-1"]["city"], places["boss-1"]["province"]) == ("深圳", "广东")
    assert places["zl-1"]["city"] == "昌吉" and places["zl-1"]["district"] == "阜康市"
    assert places["zl-3"]["district"] == "思明区" and places["zl-3"]["business_district"] == "莲前"
    for key in ("missing", "zl-2"):
        assert all(places[key][field] is None for field in ("province", "city", "district"))
    assert places["zl-2"]["address"] == "未知地点 某街道"


def test_weak_dedup_matches_aliases_but_separates_districts_and_unknowns():
    jobs = [
        {"job_id": str(i), "job_name": "化验员", "company": {"name": "同一公司"},
         "salary": {"text": "5K"}, "location": {"city": city, "district": district}}
        for i, (city, district) in enumerate([
            ("昌吉", "昌吉市"), ("昌吉回族自治州", "昌吉市"), ("昌吉", "阜康市"),
            (None, None), (None, None),
        ])
    ]
    assert [j["job_id"] for j in jobs_region._deduplicate_jobs(jobs + [jobs[0]])] == ["0", "2", "3", "4"]


@pytest.mark.parametrize("address,expected", [
    ("昌吉 ", ("昌吉", None, None)),
    ("昌吉 吉木萨尔县 五彩湾工业园区", ("昌吉", "吉木萨尔县", "五彩湾工业园区")),
    ("阿克苏 库车市", ("阿克苏", "库车市", None)),
    ("新疆 哈密 伊吾县 淖毛湖镇", ("哈密", "伊吾县", "淖毛湖镇")),
    ("石河子市 东城街道", ("石河子市", None, None)),
    ("昌吉 昌吉高新区", ("昌吉", None, None)),
    ("朝阳区", ("北京", "朝阳区", None)),
    ("长春 朝阳区", ("长春", "朝阳区", None)),
    ("昌吉市", (None, None, None)),
    ("甘肃 昌吉", (None, None, None)),
])
def test_address_parsing(address, expected):
    assert jobs_region._split_zhilian_address(address) == expected


def test_unknown_explicit_codes_are_preserved(client, monkeypatch):
    hints = {"zhilian_city_id": "98765432", "boss_city_code": 123456789}
    body, boss, zhi = _run_region(client, monkeypatch, {"city": "新地区", "platform_hints": hints})
    assert body["code"] == 200
    assert boss.calls[0][0][1] == [123456789]
    assert zhi.calls[0][1]["city_id_overrides"] == {"新地区": "98765432"}


@pytest.mark.parametrize("resolved,ok", [("890", False), (None, False), ("999999", True)])
def test_dynamic_lookup_rejects_known_wrong_city(client, monkeypatch, resolved, ok):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    zhi = _FakeZhilianClient()
    zhi._city = SimpleNamespace(resolve=AsyncMock(return_value=resolved))
    monkeypatch.setattr(jobs_region, "get_zhilian_client", lambda: zhi)
    payload = _payload(region={"city": "新地区"}, sources=["zhilian"])
    body = client.post("/api/jobs/region-search", json=payload).json()
    assert body["data"]["source_status"]["zhilian"]["ok"] == ok
    assert bool(zhi.calls) == ok
    zhi._city.resolve.assert_awaited_once_with("新地区")
