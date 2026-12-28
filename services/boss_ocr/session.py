"""One explicitly provisioned ego Space. Only the setup command may create or resume it."""

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from .ego_sdk import SDK
from .recognize import evidence, validate_ocr
from .schema import Halt

ROOT = Path(__file__).resolve().parents[2] / "runtime" / "boss-ocr"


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

    def blocked(self):
        if (self.root / "STOP").exists():
            return "paused"
        flag = self.root / "PAUSED"
        if flag.exists():
            state = flag.read_text("utf8").strip()
            return (
                state if state in ("login_required", "account_restricted") else "paused"
            )
        if not all(
            (self.root / name).is_file() for name in ("desktop.json", "ego-space.json")
        ):
            return "paused"
        return None

    def pause(self, state):
        (self.root / "PAUSED").write_text(state, "utf8")

    def guard(self):
        from .ego_desktop import check_window

        if self.blocked():
            raise Halt("会话未绑定或已暂停", "paused")
        if self.sdk is None:
            # COM apartments are thread-local. pyvda is only used on this worker.
            import comtypes

            comtypes.CoInitialize()
            self.sdk = SDK(self.root)
            self.desktop = json.loads((self.root / "desktop.json").read_text("utf8"))
        if not self.sdk.meta.get("id") or not self.sdk.meta.get("target"):
            raise Halt("缺少 Space 绑定", "paused")
        check_window(self.desktop)

    def call(self, op, args, budget):
        from .ego_watch import Watch, windows

        budget.remaining()
        self.guard()

        existing = set(windows())
        with Watch() as watch:
            result = self.sdk.call(op, args, timeout=min(32, budget.remaining()))
            time.sleep(0.05)
        state = result.get("status")
        if state in ("blocked", "login"):
            raise Halt(
                "登录失效或出现访问限制，请人工核验",
                "login_required" if state == "login" else "account_restricted",
            )
        if any(
            e["hwnd"] == str(self.desktop["handle"]) or e["hwnd"] not in existing
            for e in watch.events
        ):
            raise Halt("ego 窗口进入前台，暂停采集", "paused")
        self.guard()
        budget.remaining()
        if state not in ("ok", "incomplete", "no_preview") or (
            op != "capture" and state != "ok"
        ):
            raise Halt("页面状态未确认，请人工核验", "paused")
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
                    row, shots = evidence(card, result, base)
                    break
            else:
                raise Halt("无法核验完整正文")
        budget.remaining()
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
        return merged, report["issues"]

    def close(self):
        if self.pool:
            self.pool.shutdown(cancel_futures=True)
        if self.sdk is not None:
            import comtypes

            comtypes.CoUninitialize()
        # The explicitly provisioned Space is retained for the next service start.
