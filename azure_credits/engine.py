"""UTC billing estimates. No estimate is a decision by Microsoft."""

import calendar
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from math import floor, fsum
from statistics import median

CORE = [
    "API Management",
    "Azure App Service",
    "Container Registry",
    "Web PubSub",
    "Azure Database for PostgreSQL",
    "Azure Database for MySQL",
    "Azure Cosmos DB",
    "Event Hubs",
    "Azure Cognitive Search",
    "Foundry",
]
ACTIVITY = "存在业务活动"
PLATFORM = "仅有平台活动"
IDLE = "未见业务活动"
UNKNOWN = "数据不足"
START = "2026-12-10"


def shift(day: str, offset: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=offset)).isoformat()


def aggregate(rows: list) -> dict:
    groups = defaultdict(lambda: defaultdict(list))
    for value, d, service, *_ in rows:
        groups[datetime.strptime(str(d), "%Y%m%d").date().isoformat()][service].append(
            value
        )
    return {
        k: {name: fsum(values) for name, values in items.items()}
        for k, items in groups.items()
    }


def merge(values: dict) -> dict:
    result = {key: values.get(key, 0) for key in CORE}
    for key in (
        "Virtual Machines",
        "Azure SQL Database",
        "Azure Kubernetes Service",
        "Azure Managed Redis",
    ):
        if key in values:
            result[key] = values[key]
    result["Foundry"] += values.get("Foundry Models", 0) + values.get(
        "Foundry Tools", 0
    )
    return result


def series(days: dict, cutoff: str) -> dict:
    out = {}
    if not days:
        return out
    day = min(days)
    runs = defaultdict(int)
    gap = False
    end = max(days)
    while day <= end:
        values = days.get(day, {})
        merged = merge(values)
        eligible = {k for k, v in merged.items() if v > 1}
        pending = day > cutoff or not values
        if not pending:
            for key in set(runs).union(merged):
                runs[key] = runs[key] + 1 if key in eligible else 0
        elif day <= cutoff:
            runs.clear()
            gap = True
        n = sorted(runs.values(), reverse=True)[9] if len(runs) >= 10 else 0
        out[day] = {
            "raw": sum(v > 1 for v in values.values()),
            "count": len(eligible),
            "pending": pending,
            "streak": n,
            "total": fsum(values.values()),
            "missing": sorted(set(CORE) - eligible),
            "gap": gap,
            "target": shift(day, 60 - n) if n else None,
        }
        day = shift(day, 1)
    return out


def evidence(service: str, metrics: dict, inventory: dict) -> str:
    def has(*keys):
        return any((metrics.get(k) or 0) > 0 for k in keys)

    if service == CORE[4]:
        if not inventory.get("pg") and not has(
            "connections_succeeded", "active_connections"
        ):
            return UNKNOWN
        if has("tup_inserted", "tup_updated", "tup_deleted"):
            return ACTIVITY
        return (
            PLATFORM if has("connections_succeeded", "active_connections") else UNKNOWN
        )
    if service == CORE[5]:
        if not inventory.get("mysql") and not has("active_connections", "Queries"):
            return UNKNOWN
        if has("Com_insert", "Com_update", "Com_delete") and set(
            inventory.get("mysql", [])
        ) - {"mysql", "sys", "performance_schema", "information_schema"}:
            return ACTIVITY
        return PLATFORM if has("active_connections", "Queries") else IDLE
    if service == CORE[6]:
        if inventory.get("containers") == [] or (
            metrics.get("DocumentCount") == 0 and not has("TotalRequests")
        ):
            return IDLE
        if (
            inventory.get("containers")
            and has("TotalRequests")
            and has("DocumentCount")
        ):
            return ACTIVITY
        return UNKNOWN
    keys = {
        CORE[0]: ["SuccessfulRequests"],
        CORE[1]: ["Http2xx"],
        CORE[2]: ["SuccessfulPullCount", "SuccessfulPushCount"],
        CORE[3]: ["ConnectionOpenCount", "InboundTraffic", "OutboundTraffic"],
        CORE[7]: ["IncomingMessages", "OutgoingMessages"],
        CORE[8]: ["SearchQueriesPerSecond", "DocumentsProcessedCount"],
        "Foundry": ["ModelRequests", "GeneratedTokens", "ProcessedPromptTokens"],
    }.get(service, [])
    if has(*keys):
        return ACTIVITY
    if has("Requests"):
        return "仅失败或未成功请求"
    return IDLE if keys and all(metrics.get(k) is not None for k in keys) else UNKNOWN


def track(previous: list, alerts: dict, now: str) -> list:
    log = [dict(row) for row in previous]
    for row in log:
        if not row.get("end") and row["key"] not in alerts:
            row["end"] = now
    opened = {row["key"]: row for row in log if not row.get("end")}
    for key, (level, title, action) in alerts.items():
        if key not in opened:
            opened[key] = {"key": key, "start": now, "end": None}
            log.append(opened[key])
        opened[key].update(level=level, title=title, action=action)
    return log


def evaluate(state: dict, now: str) -> dict:
    dt = datetime.fromisoformat(now).astimezone(UTC)
    today = dt.date().isoformat()
    days = state["days"]
    yesterday = shift(today, -1)
    # Hold a low or incomplete result for at least 24h after UTC close.
    cutoff = (
        yesterday
        if dt.hour >= 8
        and sum(v > 1 for v in merge(days.get(yesterday, {})).values()) >= 10
        else shift(today, -2)
    )
    cal = series({**days, today: days.get(today, {})}, cutoff)
    last = max((k for k, v in cal.items() if not v["pending"]), default=None)
    current = cal.get(last, {"streak": 0, "count": 0, "raw": 0, "target": None})
    month = fsum(v["total"] for k, v in cal.items() if k[:7] == today[:7])
    averages = {}
    for n in (7, 14, 30):
        nums = (
            [cal.get(shift(last, -i), {}).get("total") for i in range(n)]
            if last
            else []
        )
        averages[str(n)] = (
            fsum(nums) / n
            if len(nums) == n
            and None not in nums
            and all(days.get(shift(last, -i)) for i in range(n))
            else None
        )
    balance = state.get("balance")
    runway = (
        floor(balance / averages["7"])
        if balance is not None and averages["7"]
        else None
    )
    alerts = {}
    if yesterday in cal and cal[yesterday]["pending"] and cal[yesterday]["count"] < 10:
        alerts["pending"] = [
            "yellow",
            yesterday + " 金额尚未齐全，暂不计入",
            "等待 UTC 日结束满 24 小时后复核",
        ]
    for k, v in cal.items():
        if (
            k > START
            and k >= shift(today, -7)
            and not v["pending"]
            and v["streak"] == 0
            and cal.get(shift(k, -1), {}).get("streak", 0) > 0
        ):
            alerts["interruption:" + k] = [
                "red",
                k + " 同组消费中断",
                "核对当日未过线服务与费用补录",
            ]
    if last != cutoff or any(
        v["pending"] for k, v in cal.items() if START <= k <= cutoff
    ):
        alerts["gap"] = [
            "red",
            "账单有缺失，连续天数待核",
            "检查查询权限、分页与历史回补",
        ]
    if last and last >= START:
        if current["count"] < 10:
            alerts["break"] = [
                "red",
                "连续消费中断 · " + last,
                "核对服务分类与实际账单，等待后续补录",
            ]
        for name, value in merge(days[last]).items():
            if name not in CORE:
                continue
            if value <= 1:
                alerts["low:" + name] = [
                    "red",
                    name + " 未超过 $1",
                    "核对费用明细及该服务的运行状态",
                ]
            elif value < 1.2:
                alerts["near:" + name] = [
                    "yellow",
                    name + " 日费用接近门槛",
                    "检查用量变化与延迟账单",
                ]
    activity = {}
    for k, items in state.get("metrics", {}).items():
        inv = state.get("inventories", {}).get(k, {})
        activity[k] = {n: evidence(n, items.get(n, {}), inv) for n in CORE}
    check_day = yesterday
    for name in CORE:
        marks = [
            activity.get(shift(check_day, -i), {}).get(name, UNKNOWN) for i in range(3)
        ]
        if ACTIVITY not in marks:
            if UNKNOWN in marks:
                alerts["unknown:" + name] = [
                    "yellow",
                    name + " 活动证据不足",
                    "检查监控指标与网络接入，不将缺失值计为零",
                ]
            else:
                alerts["idle:" + name] = [
                    "orange",
                    name + " 连续三天未见有效业务活动",
                    "核查真实业务接入及成功请求，评估闲置开销",
                ]
    for k, v in cal.items():
        if k < shift(today, -7):
            continue
        vals = [cal.get(shift(k, -i), {}).get("total") for i in range(1, 8)]
        if (
            v["total"] > 300
            and all(days.get(shift(k, -i)) for i in range(1, 8))
            and v["total"] > median(vals) * 2
        ):
            alerts["spike:" + k] = [
                "red",
                k + " 费用突增",
                "点击当日，检查主要计费资源和模型调用",
            ]
    if runway is not None and runway < max(0, 60 - current["streak"]):
        alerts["short"] = [
            "red",
            "预计赠金不足以覆盖剩余周期",
            "检查模型成本、余额及按量付费风险",
        ]
    if runway is not None and runway < 30:
        alerts["runway"] = ["orange", "赠金预计不足 30 天", "检查付款方式与预算"]
    if balance is None:
        alerts["balance"] = ["orange", "赠金余额不可用", "检查计费配置只读权限"]

    closed = [
        v["total"] for k, v in cal.items() if k[:7] == today[:7] and not v["pending"]
    ]
    if (
        dt.day >= 15
        and closed
        and fsum(closed) * calendar.monthrange(dt.year, dt.month)[1] / len(closed)
        < 3000
    ):
        alerts["month"] = ["yellow", "预计月用量不足 $3,000", "复核月用量与项目需求"]
    for issue in state.get("issues", []):
        alerts["source:" + issue] = [
            "orange",
            issue + " 采集未完成",
            "检查权限与服务状态，等待重试",
        ]
    log = track(state.get("log", []), alerts, now)
    return {
        **current,
        "log": log,
        "calendar": cal,
        "last": last,
        "today": today,
        "timestamp": now,
        "averages": averages,
        "month": month,
        "balance": balance,
        "runway": runway,
        "activity": activity,
        "expires": shift(today, runway)
        if runway is not None and 0 <= runway < 100000
        else None,
    }
