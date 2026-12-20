"""Read-only Azure sources. Do not persist credentials, log payloads or request content."""

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.parse import urlsplit

import requests
from azure.core.exceptions import AzureError

from .engine import CORE, aggregate, shift

ARM = "https://management.azure.com"
SUB = (
    ARM
    + "/subscriptions/"
    + os.getenv("CREDIT_SUBSCRIPTION", "a6dfdf96-3081-4996-bd76-7e07d8ea63b0")
)
GROUP = SUB + "/resourceGroups/xpilot-integration-test"
AI_GROUP = SUB + "/resourceGroups/x-pilot"
SOURCES = [
    ("Microsoft.ApiManagement/service/xpit-a6df-api", "Requests,SuccessfulRequests"),
    ("Microsoft.Web/sites/xpit-a6df-app", "Requests,Http2xx"),
    (
        "Microsoft.ContainerRegistry/registries/xpita6dfregistry",
        "SuccessfulPullCount,SuccessfulPushCount",
    ),
    (
        "Microsoft.SignalRService/webPubSub/xpit-a6df-pubsub",
        "ConnectionOpenCount,InboundTraffic,OutboundTraffic",
    ),
    (
        "Microsoft.DBforPostgreSQL/flexibleServers/xpit-a6df-pg",
        "connections_succeeded,active_connections",
    ),
    (
        "Microsoft.DBforMySQL/flexibleServers/xpit-a6df-mysql-w2",
        "active_connections,Queries,Com_insert,Com_update,Com_delete",
    ),
    (
        "Microsoft.DocumentDB/databaseAccounts/xpit-a6df-cosmos-c",
        "TotalRequests,DocumentCount",
    ),
    (
        "Microsoft.EventHub/namespaces/xpit-a6df-events",
        "IncomingMessages,OutgoingMessages",
    ),
    (
        "Microsoft.Search/searchServices/xpit-a6df-search",
        "SearchQueriesPerSecond,DocumentsProcessedCount",
    ),
]
INVENTORY = {
    "pg": (4, "/databases?api-version=2024-08-01"),
    "mysql": (5, "/databases?api-version=2023-12-30"),
    "containers": (6, "/sqlDatabases/integration/containers?api-version=2024-05-15"),
}


class QueryError(RuntimeError):
    pass


SOURCE_ERRORS = (
    QueryError,
    AzureError,
    requests.RequestException,
    KeyError,
    ValueError,
    TypeError,
    OSError,
)


def request_json(credential, url: str, body: dict | None = None) -> dict:
    if urlsplit(url).netloc != "management.azure.com" or not url.startswith("https://"):
        raise QueryError("untrusted endpoint")
    for i in range(5):
        delay = 2**i
        try:
            token = credential.get_token(ARM + "/.default").token
            r = requests.request(
                "POST" if body else "GET",
                url,
                headers={
                    "Authorization": "Bearer " + token,
                    "ClientType": "XpilotCreditAudit",
                },
                json=body,
                timeout=(8, 35),
            )
            if r.status_code == 200:
                return r.json()
            if r.status_code not in (408, 429, 500, 502, 503, 504):
                raise QueryError(str(r.status_code))
            delay = max(
                [delay]
                + [
                    int(v)
                    for k, v in r.headers.items()
                    if "retry-after" in k.lower() and v.isdigit()
                ]
            )
        except requests.RequestException:
            pass
        if i < 4:
            time.sleep(min(delay, 60))
    raise QueryError("retry exhausted")


def costs(credential, start: str, end: str) -> tuple[dict, dict]:
    url = SUB + "/providers/Microsoft.CostManagement/query?api-version=2025-03-01"
    body = {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {"from": start + "T00:00:00Z", "to": end + "T23:59:59Z"},
        "dataset": {
            "granularity": "Daily",
            "aggregation": {"total": {"name": "PreTaxCost", "function": "Sum"}},
            "grouping": [
                {"type": "Dimension", "name": n} for n in ("ServiceName", "ResourceId")
            ],
        },
    }
    rows = []
    details = {}
    seen = set()
    while url:
        if url in seen:
            raise QueryError("pagination")
        seen.add(url)
        page = request_json(credential, url, body)["properties"]
        cols = [c["name"].lower() for c in page["columns"]]
        for row in page["rows"]:
            v, d, name, rid, currency = [
                row[cols.index(n)]
                for n in (
                    "pretaxcost",
                    "usagedate",
                    "servicename",
                    "resourceid",
                    "currency",
                )
            ]
            if currency != "USD":
                raise QueryError("unexpected currency")
            day = datetime.strptime(str(d), "%Y%m%d").date().isoformat()
            name = name or "未分类"
            rows.append((v, d, name))
            res = (
                (rid or "未分配")
                .lower()
                .split("/resourcegroups/")[-1]
                .replace("/providers/", "/")
            )
            group = details.setdefault(day, {}).setdefault(name, {})
            group[res] = group.get(res, 0) + v
        url = page.get("nextLink")
    if not rows:
        raise QueryError("empty billing response")
    return aggregate(rows), details


def metric(credential, resource, start, now, names, extra=""):
    url = (
        resource
        + "/providers/Microsoft.Insights/metrics?api-version=2023-10-01&timespan="
        + start
        + "T00:00:00Z/"
        + now
        + "&interval=P1D&metricnames="
        + names
        + extra
    )
    result = {}
    for met in request_json(credential, url)["value"]:
        for serie in met.get("timeseries", []):
            key = met["name"]["value"]
            if extra:
                dims = [v["value"] for v in serie.get("metadatavalues", [])]
                if "GatewayResponseCode" in extra:
                    if not dims or dims[0] != "404":
                        continue
                    key = "404"
                elif not dims or dims[0].lower() in (
                    "postgres",
                    "azure_sys",
                    "azure_maintenance",
                    "template0",
                    "template1",
                    "",
                ):
                    continue
            for point in serie.get("data", []):
                x = next(
                    (
                        point[k]
                        for k in ("total", "average", "maximum")
                        if point.get(k) is not None
                    ),
                    None,
                )
                if x is None:
                    continue
                group = result.setdefault(point["timeStamp"][:10], {})
                group[key] = group.get(key, 0) + x
    return result


def collect(credential, state: dict, dt: datetime, full=False) -> dict:
    today = dt.date().isoformat()
    now = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    wide = (
        full
        or not state.get("days")
        or dt.weekday() == 0
        or state.get("today", "") < shift(today, -6)
    )
    start = shift(today, -60 if wide else -7)
    days, resources = costs(credential, start, today)
    issues = []
    for k, values in days.items():
        if k >= today:
            continue
        old = state.get("days", {}).get(k, {})
        if any(v > 0 and n not in values for n, v in old.items()):
            raise QueryError("partial day")
    if any(shift(today, -i) not in days for i in range(2, 8)):
        raise QueryError("incomplete billing response")
    state.setdefault("days", {}).update(days)
    state.setdefault("resources", {}).update(resources)
    state["balance"] = None
    try:
        profile = os.environ["CREDIT_BILLING_PROFILE"]
        credit = request_json(
            credential,
            ARM
            + profile
            + "/providers/Microsoft.Consumption/credits/balanceSummary?api-version=2024-08-01",
        )["properties"]
        state["balance"] = credit["balanceSummary"][
            "estimatedBalanceInBillingCurrency"
        ]["value"]
        state.setdefault("balances", {})[today] = state["balance"]
        state["pendingCredit"] = credit["pendingEligibleCharges"]["value"]
    except SOURCE_ERRORS:
        state.pop("pendingCredit", None)
    inv = {}
    gathered = {}
    activity_start = max(start, "2026-12-10")

    def inventory(index, suffix):
        val = request_json(
            credential, GROUP + "/providers/" + SOURCES[index][0] + suffix
        )
        return [item["name"] for item in val["value"]]

    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {}

        def add(name, path, keys, extra=""):
            jobs[
                pool.submit(metric, credential, path, activity_start, now, keys, extra)
            ] = name

        for i, (path, keys) in enumerate(SOURCES):
            add(CORE[i], GROUP + "/providers/" + path, keys)
        add(
            CORE[0],
            GROUP + "/providers/" + SOURCES[0][0],
            "Requests",
            "&$filter=GatewayResponseCode%20eq%20%27*%27",
        )
        add(
            CORE[4],
            GROUP + "/providers/" + SOURCES[4][0],
            "tup_inserted,tup_updated,tup_deleted",
            "&$filter=DatabaseName%20eq%20%27*%27",
        )
        for name, args in INVENTORY.items():
            jobs[pool.submit(inventory, *args)] = name
        try:
            accounts = request_json(
                credential,
                AI_GROUP
                + "/providers/Microsoft.CognitiveServices/accounts?api-version=2024-10-01",
            )["value"]
            if not accounts:
                issues.append("Foundry")
            for acct in accounts:
                add(
                    "Foundry",
                    ARM + acct["id"],
                    "ModelRequests,ProcessedPromptTokens,GeneratedTokens",
                )
        except SOURCE_ERRORS:
            issues.append("Foundry")
        for future in as_completed(jobs):
            name = jobs[future]
            try:
                values = future.result()
            except SOURCE_ERRORS as exc:
                issues.append(
                    name
                    + " "
                    + (str(exc) if isinstance(exc, QueryError) else type(exc).__name__)
                )
                continue
            if name in INVENTORY:
                inv[name] = values
                continue
            for day, items in values.items():
                group = gathered.setdefault(day, {}).setdefault(name, {})
                for key, v in items.items():
                    group[key] = group.get(key, 0) + v
    for day, items in gathered.items():
        apim = items.get(CORE[0], {})
        if apim.get("Requests") and "SuccessfulRequests" in apim:
            apim["未成功比例%"] = round(
                100 * (1 - apim["SuccessfulRequests"] / apim["Requests"]), 2
            )
        old = state.setdefault("metrics", {}).setdefault(day, {})
        for name, metrics in items.items():
            if (
                name == "Foundry"
                and any(x.startswith("Foundry") for x in issues)
                and old.get(name)
            ):
                continue
            old.setdefault(name, {}).update(metrics)
    state["inventory"] = inv
    state.setdefault("inventories", {})[today] = inv
    state["issues"] = sorted(set(issues))
    state["today"] = today
    return state
