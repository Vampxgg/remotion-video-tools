"""Operator actions, separate from collection and upstream business recovery."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from uuid import uuid4

import httpx

from .client import WORKER
from .ego_sdk import SDK
from .managed import ManagedService, read_json, save_json
from .schema import Halt
from .session import ROOT, SECURITY, VERIFY_MESSAGE, Session, exclusive
from .setup import provision, verify

SPACE = "ego-space.json"
DESKTOP = "desktop.json"
MESSAGES = {
    "missing": "原专属 Space 已丢失，可重建。其他 Space 保持不变",
    "present": "Space 编号和归属相符，运行中未接管或检查 p1",
    "matched": "已核对原专属 Space 及 p1 标签",
    "handoff": "专属页面已交给你，请在原页登录",
    "user": "Space 归属已变化，请人工核对",
    "conflict": "Space 编号或名称冲突，已保留原绑定",
    "replaced": "原始 p1 标签缺失或被替换，请人工核对",
    "unknown": "无法确认页面状态，请检查 ego 和原采集页",
    "off_site": "原标签不在 BOSS 站内，请人工核对",
    "blocked": "页面显示访问限制，请本人处理，未恢复接单",
    "login": "请在指定 Space 登录，完成后核验窗口",
    "ok": "已确认登录，等待绑定和验证",
    "verified": "验证通过，本机可接单，派单由 data_server 决定",
    "started": "2936 已启动，请核对 Worker 验证状态",
    "stopped": "2936 已正常退出",
    "archived": "原绑定已归档，个人 Space 保持不变",
    "minimized": "已绑定专属窗口",
    "placed": "已绑定独立桌面",
    "reviewed": "已记录人工核查，登录和窗口核验成功后才会归档旧标记",
    "launched": "已请求打开 ego，请等待浏览器就绪后检查绑定",
}


class Control(ManagedService):
    def __init__(self, root: Path = ROOT):
        super().__init__(root)
        self.mutex = threading.Lock()
        self.active = None
        self.inspection = None
        self.reviewed_revision = None
        self.log = root / "control.jsonl"
        self.flow = root / "control-flow.json"
        self.events = deque(maxlen=60)
        if self.log.exists():
            with self.log.open("rb") as f:
                f.seek(max(0, self.log.stat().st_size - 65536))
                for line in f:
                    try:
                        self.events.append(json.loads(line))
                    except ValueError:
                        continue

    def windows(self) -> dict:
        from .ego_watch import windows

        return windows()

    def revision(self, health: dict | None) -> str:
        digest = hashlib.sha256()
        for name in (SPACE, DESKTOP, "PAUSED", "STOP", self.flow.name):
            path = self.root / name
            if path.is_file():
                digest.update(name.encode())
                digest.update(path.read_bytes())
        if health:
            digest.update(
                str(
                    (
                        health.get("service"),
                        health.get("instance_id"),
                        health.get("control_id"),
                    )
                ).encode()
            )
        return digest.hexdigest()

    def inspect(self) -> dict:
        sdk = SDK(self.root, existing_only=True)
        if "id" not in sdk.meta or not sdk.meta.get("target"):
            raise Halt("绑定不完整，请核查上次创建的专属 Space")
        return sdk.call("inspect", {"inventoryOnly": self.health() is not None})

    def pause(self) -> tuple[str | None, dict]:
        if not (self.root / "PAUSED").exists() and not (self.root / "STOP").exists():
            return None, {}
        session = Session(self.root)
        code = session.blocked()
        return code, session.pause_detail or {}

    def status(self) -> dict:
        live = self.health()
        revision = self.revision(live)
        binding, desktop = read_json(self.root / SPACE), read_json(self.root / DESKTOP)
        code, detail = self.pause()
        windows = self.windows()
        service = live or {}
        worker = service.get("workers", {}).get(WORKER, {})
        inspection = self.inspection
        flow = read_json(self.flow)
        events = list(reversed(self.events))
        pause_detail = worker.get("pause_detail") or detail
        if pause_detail.get("operation_id"):
            events.append(
                {
                    "time": pause_detail.get("occurred_at"),
                    "id": pause_detail["operation_id"],
                    "code": "error",
                    "stage": pause_detail.get("failure_stage") or "Worker",
                    "message": pause_detail["message"],
                }
            )
            events.sort(key=lambda event: event["time"] or 0, reverse=True)
        return {
            "revision": revision,
            "time": time.time(),
            "active": self.active,
            "service": service.get("service", "offline"),
            "owned": self.owned(live),
            "drained": service.get("drained"),
            "interval": service.get("detail_interval_seconds"),
            "worker": {
                key: worker.get(key)
                for key in (
                    "state",
                    "can_accept",
                    "in_flight",
                    "unavailable_reason",
                    "pause_detail",
                    "verification",
                )
            },
            "binding": {
                "id": binding.get("id"),
                "name": binding.get("name"),
                "exists": (self.root / SPACE).exists(),
            },
            "desktop": {
                "handle": desktop.get("handle"),
                "mode": desktop.get("mode", "dedicated") if desktop else None,
            },
            "windows": windows,
            "stopped": (self.root / "STOP").exists(),
            "pause": code,
            "detail": detail,
            "legacy": self.legacy(),
            "reviewed": self.reviewed_revision == revision,
            "flow": flow,
            "inspection": inspection
            if inspection and inspection["revision"] == revision
            else None,
            "events": events,
        }

    def legacy(self) -> bool:
        flag = self.root / "PAUSED"
        return flag.exists() and flag.read_bytes().strip() == b"paused"

    def record(self, stage: str, message: str, code: str = "progress") -> None:
        event = {
            **self.active,
            "stage": stage,
            "message": message[:360],
            "code": code,
            "time": time.time(),
        }
        self.active = event
        self.events.append(event)
        self.root.mkdir(parents=True, exist_ok=True)
        with self.log.open("a", encoding="utf8") as log:
            log.write(json.dumps(event, ensure_ascii=False) + "\n")

    def run(
        self, action: str, revision: str, confirm: bool = False, hwnd: int | None = None
    ) -> dict:
        if not self.mutex.acquire(blocking=False):
            raise Halt("已有操作进行中，请等待完成")
        self.active = {"action": action, "id": uuid4().hex[:12], "time": time.time()}
        try:
            if action != "inspect" and not confirm:
                raise Halt("请先确认操作")
            live = self.health()
            if revision != self.revision(live):
                raise Halt("绑定或服务已变化，请刷新后重试")
            self.record("check", "核对服务和绑定")
            # pyvda/COM state belongs to the FastAPI worker thread handling this action.
            if os.name == "nt" and action in ("finish", "minimized", "place"):
                import comtypes

                comtypes.CoInitialize()
                try:
                    result = self.execute(action, live, hwnd)
                finally:
                    comtypes.CoUninitialize()
            else:
                result = self.execute(action, live, hwnd)
            message = MESSAGES.get(result, MESSAGES["unknown"])
            self.record("result", message, result)
            return {"status": result, "message": message}
        except Halt as exc:
            self.record(self.active.get("stage", "check"), str(exc), "error")
            raise
        except Exception as exc:
            message = "操作失败，请核对服务、文件权限和窗口状态"
            if (
                isinstance(exc, RuntimeError)
                and str(exc) == "已有服务或绑定工具占用此 Space"
            ):
                message = str(exc)
            if isinstance(exc, httpx.HTTPError):
                message = "2936 验证接口不可用，请核对服务和鉴权配置"
            self.record(
                self.active.get("stage", "check"),
                message + " (" + type(exc).__name__ + ")",
                "error",
            )
            raise Halt(message) from exc
        finally:
            self.active = None
            self.mutex.release()

    def execute(self, action: str, live: dict | None, hwnd: int | None) -> str:
        if live and live.get("service") != "boss_ocr":
            raise Halt("2936 响应异常，已停止所有维护动作")
        if action == "restart" and (self.root / "STOP").exists():
            raise Halt("STOP 仍存在，已取消重启")
        if action in ("stop", "restart"):
            if not live:
                raise Halt("2936 未运行")
            self.record("drain", "等待当前任务结束并正常退出")
            self.stop(live)
            if action == "stop":
                return "stopped"
            live = None
        if (self.root / "STOP").exists() and action != "inspect":
            raise Halt("STOP 停采标记仍在，请先人工核查")
        if action == "inspect":
            if live and not live.get("drained"):
                raise Halt("任务正在执行，暂不检查浏览器")
            self.inspection = None
            self.record("inspect", "核对专属 Space 的编号、名称和归属")
            result = self.inspect()
            self.inspection = {
                **result,
                "time": time.time(),
                "revision": self.revision(live),
            }
            return result["status"]
        if action == "launch":
            return self.launch()
        if action == "verify":
            if not live or not live.get("drained"):
                raise Halt("请先启动 2936 并等待空闲")
            self.record("verify", "验证 boss-ocr-1")
            verify()
            return "verified"
        if action in ("start", "restart"):
            if live:
                raise Halt("2936 已运行")
            self.record("start", "启动受管的 2936")
            self.start()
            return "started"
        code, _ = self.pause()
        if code == SECURITY:
            raise Halt(VERIFY_MESSAGE)
        if code == "account_restricted":
            raise Halt("账号受限，已保留暂停和绑定，请本人处理")
        if action == "finish" and not self.recoverable():
            raise Halt("暂停原因未核实，保留原标记。请先人工核查")
        original = self.revision(None)
        if live:
            if not self.owned(live) or action not in ("rebuild", "finish", "login"):
                raise Halt("请先在原终端正常停止外部 2936 服务")
            self.record("drain", "停止新接单，等待已有任务结束并释放会话锁")
            self.stop(live)
        with exclusive(self.root):
            if (
                self.health()
                or original != self.revision(None)
                or (self.root / "STOP").exists()
                or self.pause()[0] in {"account_restricted", SECURITY}
            ):
                raise Halt("服务或停采状态已变化，操作中止")
            self.inspection = None
            if action == "review":
                if not self.legacy():
                    raise Halt("仅可人工核查原始 paused 标记")
                if self.inspect()["status"] not in ("matched", "handoff"):
                    raise Halt("请先核对或重建受管的专属页面")
                self.record("review", "操作人已确认旧暂停原因已人工排查并解决")
                self.reviewed_revision = self.revision(None)
                return "reviewed"
            if action in ("rebuild", "archive"):
                self.record("inspect", "持锁复核原 Space 是否确实丢失")
                if self.inspect()["status"] != "missing" or original != self.revision(
                    None
                ):
                    raise Halt("未确认原 Space 丢失，保留绑定")
                self.archive()
                if action == "archive":
                    return "archived"
                action = "open"
            if action == "open":
                meta = read_json(self.root / SPACE)
                if (self.root / SPACE).exists() and (
                    "id" in meta or not meta.get("name")
                ):
                    raise Halt("已有绑定，请核对原 Space")
                self.record("open", "创建专属 Space，在 p1 打开 BOSS 首页")
                result = provision("open", self.root, clear_pause=False)
                self.update_flow(result)
                return result
            if action == "login":
                self.record("login", "将指定的原始 p1 标签交给本人操作")
                sdk = SDK(self.root, existing_only=True)
                if "id" not in sdk.meta or not sdk.meta.get("target"):
                    raise Halt("缺少有效绑定")
                result = sdk.call("login")["status"]
                self.update_flow(result)
                return result
            if action in ("resume", "minimized", "place"):
                if action == "place" and not hwnd:
                    raise Halt("请指定新建的专用窗口")
                self.record("bind", "核验原始标签及窗口")
                result = provision(action, self.root, hwnd, clear_pause=False)
                self.update_flow(result)
                return result
            if action != "finish":
                raise Halt("未知操作")
            result = self.finish(hwnd)
            if result != "ok":
                return result
        self.record("start", "绑定已完成，正在启动 2936")
        archived = self.root / "archive" / self.active["id"] / "PAUSED"
        try:
            self.start()
            self.record("verify", "正在验证 boss-ocr-1")
            verify()
        except Exception:
            if archived.exists():
                flag = self.root / "PAUSED"
                try:
                    # Never replace a newer pause (including login / account restrictions).
                    os.link(archived, flag)
                except FileExistsError:
                    pass
                self.record("check", "验证未完成，已保留暂停保护")
            raise
        return "verified"

    def update_flow(self, state: str) -> None:
        data = read_json(self.flow)
        data.update(
            state=state, time=time.time(), space=read_json(self.root / SPACE).get("id")
        )
        save_json(self.flow, data)

    def archive(self) -> None:
        self.record("archive", "备份原 Space 和窗口绑定")
        dest = self.root / "archive" / self.active["id"]
        dest.mkdir(parents=True)
        desktop = read_json(self.root / DESKTOP)
        mode = desktop.get("mode", "dedicated") if desktop else "minimized"
        for name in (SPACE, DESKTOP, "PAUSED"):
            if (self.root / name).exists():
                shutil.copy2(self.root / name, dest / name)
        save_json(self.flow, {"mode": mode, "state": "archived", "archive": dest.name})
        (self.root / DESKTOP).unlink(missing_ok=True)
        (self.root / SPACE).unlink()

    def archive_pause(self) -> None:
        dest = self.root / "archive" / self.active["id"]
        dest.mkdir(parents=True, exist_ok=True)
        (self.root / "PAUSED").replace(dest / "PAUSED")

    def recoverable(self) -> bool:
        code, detail = self.pause()
        if code is None or code == "login_required":
            return True
        if self.legacy():
            return self.reviewed_revision == self.revision(None)
        stage = detail.get("failure_stage", "")
        if stage == "capture.evidence":
            return code == "paused" and detail.get("message") in {
                "同岗字段发生变化 " + field for field in
                ("title","salary","city","degree","experience","company","company_url")
            }
        return (
            code == "paused"
            and stage.endswith((".before", ".focus", ".after", ".sdk", ".page"))
            and not detail.get("message", "").startswith("采集运行异常")
        )

    def finish(self, hwnd: int | None) -> str:
        if not self.recoverable():
            raise Halt("暂停原因尚未核实，保留原标记")
        before = self.revision(None)
        flag = self.root / "PAUSED"
        old_pause = flag.read_bytes() if flag.exists() else None
        self.record("resume", "检查原始 p1 标签和登录状态")
        result = provision("resume", self.root, clear_pause=False)
        if result != "ok":
            self.update_flow(result)
            return result
        if before != self.revision(None):
            raise Halt("登录期间绑定或暂停标记已变化")
        self.record("bind", "检查采集窗口和桌面模式")
        desktop = read_json(self.root / DESKTOP)
        if (
            desktop
            and desktop.get("mode") == "minimized"
            and str(desktop.get("handle")) not in self.windows()
        ):
            self._rebind_single_window()
        elif desktop:
            from .ego_desktop import check_window

            check_window(desktop)
        elif read_json(self.flow).get("mode") == "dedicated":
            if not hwnd:
                raise Halt("原为独立桌面模式，请确认新专用窗口的句柄")
            provision("place", self.root, hwnd, clear_pause=False)
        else:
            provision("minimized", self.root, clear_pause=False)
        if (
            old_pause != (flag.read_bytes() if flag.exists() else None)
            or (self.root / "STOP").exists()
        ):
            raise Halt("暂停状态已变化，已中止启动")
        if (self.root / "PAUSED").exists():
            self.archive_pause()
        self.update_flow("ok")
        self.reviewed_revision = None
        return "ok"

    def _rebind_single_window(self) -> None:
        visible = self.windows()
        if len(visible) != 1:
            raise Halt("原采集窗口已丢失，请仅保留一个专属 ego 采集窗口")
        self.record("bind", "原窗口已失效，备份后重新绑定专属窗口")
        backup = self.root / "archive" / self.active["id"] / DESKTOP
        backup.parent.mkdir(parents=True, exist_ok=True)
        path = self.root / DESKTOP
        path.replace(backup)
        try:
            provision("minimized", self.root, clear_pause=False)
        except Exception:
            shutil.copy2(backup, path)
            raise

    def launch(self) -> str:
        if self.windows():
            raise Halt("已有 ego 窗口，请使用现有浏览器")
        exe = (
            Path(os.environ["ProgramFiles"]) / "Citro Labs/ego lite/Application/ego.exe"
        )
        if not exe.is_file():
            raise Halt("未找到本机 ego lite")
        subprocess.Popen([str(exe)])
        return "launched"
