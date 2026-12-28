"""One explicitly provisioned ego Space. Only the setup command may create or resume it."""

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from utils import boss_filters

from .ego_sdk import SDK
from .recognize import evidence, validate_ocr
from .schema import CaptureRejected, Halt, PauseDetail, WindowSnapshot

ROOT = Path(__file__).resolve().parents[2] / "runtime" / "boss-ocr"


def check_page_result(op: str, args: dict, result: dict, budget) -> None:
    """Keep bad requests and changing job lists out of persistent session state."""
    state = result.get("status")
    scope = result.get("scope") or {}
    expected = args.get("filters", {})
    actual = scope.get("filters", {})
    codes = args.get("industry_codes", [])
    selected = scope.get("industries")
    names = [boss_filters.industry_label(code) for code in codes]
    missing = (
        [name for name in names if name not in selected] if selected is not None else []
    )
    if state == "scope" or (state == "ok" and missing):
        budget.stage = f"{op}.scope"
        field = result.get("field")
        reason = result.get("reason", "rendered_filters")
        budget.diagnostic.update(
            page_state="scope",
            reason=reason,
            field=field,
            city_match=scope.get("city"),
            keyword_match=scope.get("word"),
            expected_filters=expected,
            actual_filters=actual,
            expected_industries=names,
            actual_industries=selected,
            missing_industries=missing,
        )
        if reason == "path":
            raise Halt("页面路径已偏离岗位搜索页，请核验原始标签", "paused")
        differences = [
            f"{k} 预期 {expected.get(k, 0)} 项、实际 {actual.get(k, 0)} 项"
            for k in sorted(set(expected) | set(actual))
            if expected.get(k) != actual.get(k)
        ]
        if field:
            differences = [f"网址参数 {field} 与请求不一致"]
        if scope.get("city") is False:
            differences.append("城市不符")
        if scope.get("word") is False:
            differences.append("关键词不符")
        if missing:
            differences.append("未选中 " + "、".join(missing))
        industry = (
            field == "industry"
            or missing
            or (not field and expected.get("公司行业") != actual.get("公司行业"))
        )
        raise Halt(
            "本次搜索条件未通过核验，" + ("，".join(differences) or "页面已变化"),
            "invalid_industry_filter" if industry else "invalid_parameter",
        )
    if state == "ok" or (op == "capture" and state in ("incomplete", "no_preview")):
        return
    budget.diagnostic.update(page_state=state)
    if op == "capture" and state == "load_failed":
        raise CaptureRejected("岗位详情重新加载后仍未显示")
    explanations = {
        "unstable": "岗位列表未稳定或无法确认空结果",
        "no_tail": "找不到追加列表的末项",
        "growth_unconfirmed": "无法确认列表已追加",
        "reordered": "列表顺序发生变化",
        "changed": "岗位正文或页面发生变化",
        "missing": "候选岗位已离开列表",
        "mismatch": "详情与候选岗位不一致",
    }
    if state in explanations:
        raise Halt(explanations[state], "boss_page_invalid")
    raise Halt(
        {
            "unknown": "未能识别登录状态，请核验页面",
            "off_site": "采集页离开 BOSS 站点",
        }.get(state, "页面状态未确认，请人工核验"),
        "paused",
    )


@contextmanager
def exclusive(root=ROOT):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "service.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("已有服务或绑定工具占用此 Space") from exc
        yield


class Session:
    def __init__(self, root=ROOT):
        self.root = root
        self.pool = None
        self.sdk = None
        self.desktop = None
        self.pause_detail: dict[str, str | float] | None = None

    def blocked(self) -> str | None:
        self.pause_detail = None
        if (self.root / "STOP").exists():
            self.pause_detail = {"message": "检测到 STOP 标记，已主动停采"}
            return "paused"
        flag = self.root / "PAUSED"
        if flag.exists():
            try:
                raw = flag.read_bytes().strip()
                detail = PauseDetail.model_validate_json(raw)
            except OSError:
                self.pause_detail = {"message": "无法读取 PAUSED 标记，请检查文件权限"}
                return "paused"
            except ValidationError:
                # Older workers only stored the state. Never expose raw file contents.
                if raw in (b"login_required", b"account_restricted"):
                    return raw.decode("ascii")
                self.pause_detail = {
                    "message": "暂停标记未记录有效的具体原因，请人工核查"
                }
                return "paused"
            self.pause_detail = detail.model_dump()
            return detail.error_code
        for name in ("ego-space.json", "desktop.json"):
            if not (self.root / name).is_file():
                self.pause_detail = {"message": f"缺少 {name}，请完成采集会话绑定"}
                return "paused"
        return None

    def pause(self, state: str, diagnostic: PauseDetail | None = None) -> None:
        flag = self.root / "PAUSED"
        marker = diagnostic.model_dump_json() if diagnostic else state
        flag.write_text(marker, "utf8")

    def guard(self, snapshot: WindowSnapshot) -> None:
        from .ego_desktop import check_window

        if self.blocked():
            message = (self.pause_detail or {}).get("message", "会话未绑定或已暂停")
            raise Halt(str(message), "paused")
        if self.sdk is None:
            # COM apartments are thread-local. pyvda is only used on this worker.
            import comtypes

            comtypes.CoInitialize()
            self.sdk = SDK(self.root)
            self.desktop = json.loads((self.root / "desktop.json").read_text("utf8"))
        if not self.sdk.meta.get("id") or not self.sdk.meta.get("target"):
            raise Halt("缺少 Space 绑定", "paused")
        check_window(self.desktop, snapshot)

    def call(self, op, args, budget):
        from .ego_watch import Watch, windows

        budget.remaining()
        budget.stage = f"{op}.before"
        budget.window.clear()
        budget.diagnostic.clear()
        self.guard(budget.window)

        budget.stage = f"{op}.monitor"
        existing = set(windows())
        with Watch() as watch:
            budget.stage = f"{op}.sdk"
            result = self.sdk.call(op, args, timeout=min(32, budget.remaining()))
            time.sleep(0.05)
        budget.stage = f"{op}.page"
        state = result.get("status")
        if state == "login":
            raise Halt("页面要求登录，请在专属 Space 内人工核验", "login_required")
        if state == "blocked":
            budget.diagnostic.update(
                block_reason=result.get("block_reason"),
                signal_location=result.get("signal_location"),
            )
            raise Halt("页面显示访问限制，请人工核验账号", "account_restricted")
        if any(
            e["hwnd"] == str(self.desktop["handle"]) or e["hwnd"] not in existing
            for e in watch.events
        ):
            budget.stage = f"{op}.focus"
            raise Halt("执行期间检测到采集窗口或新 ego 窗口进入前台", "paused")
        budget.stage = f"{op}.after"
        self.guard(budget.window)
        budget.remaining()
        budget.stage = f"{op}.page"
        check_page_result(op, args, result, budget)
        budget.stage = "collect"
        return result

    def verify(self, budget):
        self.call("check", {}, budget)

    def search(self, args, budget):
        return self.call("search", args, budget)["list"]

    def detail(self, args, card, budget):
        with TemporaryDirectory(prefix="boss-ocr-") as folder:
            for detail in (False, True):
                base = (Path(folder) / ("detail" if detail else "preview")).as_posix()
                result = self.call(
                    "capture",
                    dict(args, job=card["url"], base=base, detail=detail),
                    budget,
                )
                if result["status"] == "ok":
                    budget.stage = "capture.evidence"
                    row, shots = evidence(card, result, base)
                    break
            else:
                raise CaptureRejected("无法核验完整正文")
        budget.remaining()
        budget.stage = "capture.ocr"
        if self.pool is None:
            self.pool = ProcessPoolExecutor(max_workers=1)
        future = self.pool.submit(validate_ocr, shots, row)
        try:
            merged, report = future.result(timeout=budget.remaining())
        except TimeoutError:
            # No second request can enter while native inference is draining.
            future.cancel()
            if not future.cancelled():
                future.result()
            raise
        budget.remaining()
        budget.stage = "collect"
        return merged, report["issues"]

    def close(self):
        if self.pool:
            self.pool.shutdown(cancel_futures=True)
        if self.sdk is not None:
            import comtypes

            comtypes.CoUninitialize()
        # The explicitly provisioned Space is retained for the next service start.
