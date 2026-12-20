from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.usage_report_api import router
from azure_credits import job
from azure_credits.engine import CORE, evaluate, series, shift


def test_script_tools_index_and_routes():
    app = FastAPI()
    app.include_router(router, prefix="/api")
    with TestClient(app, follow_redirects=False) as c:
        assert "/api/usage/credits" in c.get("/api/usage").text
        for suffix in ("", "/status", "/history", "/report/2026-12-14"):
            result = c.get("/api/usage/credits" + suffix + "?secret=ignored")
            assert result.status_code == 303
            assert (
                result.headers["location"]
                == "https://xpilot-credit-view.azurewebsites.net/api/usage/credits"
                + suffix
            )
            assert "no-store" in result.headers["cache-control"]
        assert c.get("/api/usage/credits/report/2026-99-99").status_code in (400, 422)
        assert c.get("/api/usage/credits/anything").status_code == 404


def test_timer_dedup_and_last_success(monkeypatch):
    now = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    blobs = {"latest": {"timestamp": now.isoformat(), "schema": 2}}
    monkeypatch.setattr(job, "read", lambda n: blobs.get(n))
    monkeypatch.setattr(job, "write", lambda n, v: blobs.update({n: v}))
    monkeypatch.setattr(job, "identity", lambda: object())

    def fail(*args):
        raise TimeoutError("private message")

    monkeypatch.setattr(job, "collect", fail)
    job.run(now + timedelta(minutes=10))
    assert len(blobs) == 1
    with pytest.raises(RuntimeError):
        job.run(now + timedelta(hours=5))
    assert blobs["latest"]["timestamp"] == now.isoformat()
    assert blobs["status"]["error"] == "TimeoutError"
    assert "private" not in str(blobs)


def test_late_data_and_risks():
    day = "2026-12-15"
    days = {shift(day, -i): dict.fromkeys(CORE, 2) for i in range(1, 31)}
    days["2026-12-14"][CORE[1]] = 0
    days["2026-12-13"][CORE[0]] = 500
    state = {"days": days, "metrics": {}, "balance": 100}
    result = evaluate(state, day + "T10:00:00+00:00")
    assert result["last"] == "2026-12-13"
    assert result["calendar"]["2026-12-14"]["pending"]
    assert {"spike:2026-12-13", "short", "runway", "month"} <= {
        item["key"] for item in result["log"]
    }
    assert evaluate(state, "2026-12-16T01:10:00+00:00")["streak"] == 0
    days["2026-12-14"][CORE[1]] = 1.02
    recovered = evaluate(state, day + "T10:00:00+00:00")
    assert recovered["last"] == "2026-12-14"
    assert "near:" + CORE[1] in {item["key"] for item in recovered["log"]}


def test_same_set_rotation():
    d = {shift("2026-12-10", i): dict.fromkeys(CORE, 2) for i in range(3)}
    d["2026-12-11"].update({"Virtual Machines": 12, CORE[2]: 0})
    c = series(d, max(d))
    assert c["2026-12-11"]["count"] == 10
    assert c["2026-12-12"]["streak"] == 1
