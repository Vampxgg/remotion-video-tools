from datetime import date, timedelta

import pytest

from azure_credits.collect import request_json
from azure_credits.engine import CORE, aggregate, evaluate, evidence, series, track
from azure_credits.web import handle, make_hash


def sample():
    return {
        f"2026-12-{i:02}": {
            **dict.fromkeys(CORE[:-1], 1.536),
            "Foundry Models": 121,
            "Foundry Tools": 0.891799838709677 if i == 12 else 1.5,
        }
        for i in range(11, 15)
    }


def test_history():
    days = sample()
    result = series(days, "2026-12-14")
    assert [v["streak"] for v in result.values()] == [1, 2, 3, 4]
    assert result["2026-12-12"]["raw"] == 10
    assert result["2026-12-14"]["count"] == 10
    assert result["2026-12-14"]["target"] == "2027-02-08"
    days["2026-12-12"][CORE[0]] = 1
    assert series(days, "2026-12-14")["2026-12-14"]["streak"] == 2
    days["2026-12-12"][CORE[0]] = 1.0000001
    assert series(days, "2026-12-14")["2026-12-14"]["streak"] == 4
    assert series(days, "2026-12-13")["2026-12-14"]["pending"]
    del days["2026-12-12"]
    assert series(days, "2026-12-14")["2026-12-12"]["pending"]


def test_intersection_and_cross_month():
    start = date(2026, 12, 11)
    d = {
        (start + timedelta(days=i)).isoformat(): dict.fromkeys(CORE, 2)
        for i in range(60)
    }
    assert series(d, max(d))[max(d)]["streak"] == 60
    d["2027-02-07"][CORE[1]] = 0
    d["2027-02-07"]["Virtual Machines"] = 10
    assert series(d, max(d))[max(d)]["streak"] == 1


def test_group():
    v = aggregate([[0.4, 20261213, CORE[0], "a"], [0.7, 20261213, CORE[0], "b"]])
    assert v["2026-12-13"][CORE[0]] == pytest.approx(1.1)


def test_no_activity():
    assert (
        evidence(
            "API Management", {"Requests": 961, "SuccessfulRequests": 0, "404": 961}, {}
        )
        != "存在业务活动"
    )
    assert (
        evidence(
            "Azure Database for PostgreSQL",
            {"connections_succeeded": 4113},
            {"pg": ["postgres", "azure_sys"]},
        )
        != "存在业务活动"
    )
    assert (
        evidence("Azure Cosmos DB", {"DocumentCount": 0}, {"containers": []})
        != "存在业务活动"
    )
    assert evidence("Web PubSub", {}, {}) == "数据不足"


def test_alerts():
    m = {"days": sample(), "metrics": {}, "balances": {}, "inventory": {}}
    t = "2026-12-15T10:00:00+00:00"
    result = evaluate(m, t)
    assert result["streak"] == 4 and result["balance"] is None
    assert result["month"] == pytest.approx(
        sum(sum(v.values()) for v in sample().values())
    )
    a = track([], {"x": ["red", "bad", "fix"]}, t)
    assert len(track(a, {"x": ["red", "bad", "fix"]}, t)) == 1
    assert track(a, {}, t)[0]["end"] == t


def test_login(monkeypatch):
    monkeypatch.delenv("CREDIT_PASSWORD_HASH", raising=False)

    def read(name):
        return {"confidential": True}

    assert handle("GET", "", {}, b"", read)[0] == 503
    monkeypatch.setenv("CREDIT_PASSWORD_HASH", make_hash("test-password"))
    monkeypatch.setenv("CREDIT_SESSION_KEY", "s" * 64)
    for path in ["", "history", "status", "report/2026-12-14", "data", "../latest"]:
        code, headers, b = handle("GET", path, {}, b"", read)
        assert "confidential" not in b and "no-store" in headers["Cache-Control"]
    assert handle("POST", "login", {}, b"password=no", read)[0] == 401
    code, headers, _ = handle("POST", "login", {}, b"password=test-password", read)
    assert (
        code == 303
        and "HttpOnly" in headers["Set-Cookie"]
        and "Secure" in headers["Set-Cookie"]
    )
    cookie = headers["Set-Cookie"].split(";")[0]
    assert handle("GET", "status", {"cookie": cookie}, b"", read)[0] == 200
    assert handle("GET", "status", {"cookie": cookie + "x"}, b"", read)[0] != 200


def test_retry(monkeypatch):
    from unittest.mock import Mock

    import requests

    c = Mock()
    c.get_token.return_value.token = "fake"
    mock = Mock(
        side_effect=[
            requests.Timeout(),
            Mock(status_code=429, headers={"Retry-After": "1"}),
            Mock(status_code=200, json=lambda: {"ok": True}),
        ]
    )
    monkeypatch.setattr("requests.request", mock)
    monkeypatch.setattr("time.sleep", lambda n: None)
    assert request_json(c, "https://management.azure.com/test") == {"ok": True}
    assert mock.call_count == 3
