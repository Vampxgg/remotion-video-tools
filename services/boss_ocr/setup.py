"""Provision a dedicated Space from an interactive Windows login."""

import argparse
import time

import httpx

from utils.settings import settings

from .client import WORKER
from .ego_sdk import SDK
from .schema import Halt
from .session import ROOT, exclusive


def verify():
    """Verify the running local service via the same authenticated contract as 2906."""
    url = "http://127.0.0.1:2936/api/jobs/sources/boss_zhipin/health"
    key = settings.BOSS_SERVICE_API_KEY or settings.REGION_JOBS_API_KEY
    with httpx.Client(
        trust_env=False, timeout=10, headers={"x-api-key": key} if key else {}
    ) as http:

        def sample(response):
            response.raise_for_status()
            data = response.json()["data"]
            if (
                data.get("service", {}).get("backend") != "boss_ocr"
                or WORKER not in data["workers"]
            ):
                raise Halt("2936 不是本项目的 OCR 后端")
            return data

        sample(http.get(url))
        data = sample(http.post(url, json={"manual": True, "worker_id": WORKER}))
        op = data["verification_operations"][WORKER]
        if not op["accepted"]:
            raise Halt(
                "未启动验证，请检查绑定、暂停标记与当前任务 " + str(op["reason"])
            )
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            data = sample(http.get(url))
            worker = data["workers"][WORKER]
            verification = worker["verification"]
            if verification.get("operation_id") != op["operation_id"]:
                raise Halt("验证操作已变化")
            if verification["state"] != "checking":
                if worker["can_accept"] and data["dispatchable_workers"] == 1:
                    print("2936 已核验，可接单", WORKER)
                    return
                raise Halt("验证未通过 " + str(worker["unavailable_reason"]))
            time.sleep(0.5)
        raise Halt("验证尚未完成，请检查健康状态")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["open", "resume", "place", "minimized", "verify"]
    )
    parser.add_argument("--hwnd", type=int)
    args = parser.parse_args()
    if args.action == "verify":
        return verify()
    with exclusive():
        if (ROOT / "STOP").exists():
            raise Halt("STOP 仍存在")
        if args.action != "open" and not (ROOT / "ego-space.json").exists():
            raise Halt("请先运行 open")
        sdk = SDK(ROOT)
        if args.action == "open":
            if "id" in sdk.meta:
                raise Halt("已绑定，请核对专用 Space 后使用 resume")
            from .ego_watch import windows

            # Only a newly created, explicitly confirmed window may be moved.
            sdk.meta["preexisting"] = list(windows())
            sdk.call("open")
            print("专属 Space", sdk.meta["name"])
            result = sdk.call("home")
        elif args.action == "resume":
            result = sdk.call("resume")
        elif args.action == "minimized":
            from .ego_desktop import bind_minimized

            if sdk.call("check").get("status") != "ok":
                raise Halt("请先完成登录及 resume")
            bind_minimized(ROOT)
            print("已绑定唯一最小化窗口，不移动桌面")
            return
        else:
            from .ego_desktop import place, windows

            if not args.hwnd:
                print(
                    "请核实这是专用窗口，最小化后使用 place --hwnd 指定句柄",
                    {
                        h: v
                        for h, v in windows().items()
                        if h not in sdk.meta["preexisting"]
                    },
                )
                return
            if sdk.call("check").get("status") != "ok":
                raise Halt("请先完成登录及 resume")
            place(ROOT, args.hwnd)
            print("已绑定独立桌面")
            return
        print("页面状态", result["status"])
        if result["status"] == "ok":
            (ROOT / "PAUSED").unlink(missing_ok=True)
        else:
            print("请在专属 Space 人工核验后运行 resume")


if __name__ == "__main__":
    try:
        main()
    except (Halt, httpx.HTTPError) as exc:
        raise SystemExit(str(exc))
