from datetime import UTC, datetime, timedelta

from .collect import SOURCE_ERRORS, collect
from .engine import CORE, evaluate
from .storage import identity, read, write


def slot(now: datetime) -> datetime:
    return max(
        t
        for day in (now, now - timedelta(days=1))
        for h, m in ((1, 10), (10, 0), (15, 0))
        if (t := day.replace(hour=h, minute=m, second=0, microsecond=0)) <= now
    )


def run(now: datetime | None = None, full: bool = False):
    now = now or datetime.now(UTC)
    when = now.isoformat()
    previous = read("latest") or {}
    prior_success = previous.get("timestamp")
    if (
        not full
        and previous.get("schema", 1) == 2
        and previous.get("timestamp", "") >= slot(now).isoformat()
    ):
        return
    try:
        state = collect(identity(), previous, now, full)
        state.update(evaluate(state, when))
        if (
            prior_success
            and (now - datetime.fromisoformat(prior_success)).total_seconds() > 108000
        ):
            state["log"].append(
                {
                    "key": "stale",
                    "level": "red",
                    "title": "采集中断超过 30 小时",
                    "action": "已恢复，核对历史补录与监控完整性",
                    "start": (
                        datetime.fromisoformat(prior_success) + timedelta(hours=30)
                    ).isoformat(),
                    "end": when,
                }
            )
        state["schema"] = 2
        state["core"] = CORE
        date = state["today"]
        state["history"] = sorted(set(state.get("history", [])) | {date}, reverse=True)
        # Snapshots preserve the evidence available when each day's report was generated.
        write("history/" + date, state)
        write("latest", state)
        write(
            "status",
            {
                "success": when,
                "attempt": when,
                "error": None,
                "issues": state.get("issues", []),
            },
        )
    except SOURCE_ERRORS as exc:
        write(
            "status",
            {
                "success": prior_success,
                "attempt": when,
                "error": type(exc).__name__,
            },
        )
        raise RuntimeError(
            "Azure credits collection failed: " + type(exc).__name__
        ) from None
