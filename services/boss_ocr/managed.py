"""Local handoff between the operator console and one explicitly launched worker.

Only a managed server watches its own per-instance stop file. Neither the gateway
nor a process listening on 2936 gets a public shutdown endpoint.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx

from .client import WORKER
from .schema import Halt
from .session import exclusive

BASE = Path(__file__).resolve().parents[2]
URL = "http://127.0.0.1:2936/health"
ENV = "BOSS_OCR_CONTROL_ID"
DRAIN_SECONDS = 120


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text("utf8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix("." + uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), "utf8")
    tmp.replace(path)


async def watch_stop(client, server, root: Path, control_id: str) -> None:
    request = root / f"stop-{client.instance}.json"
    while True:
        await asyncio.sleep(0.25)
        if not request.is_file():
            continue
        data = read_json(request)
        if data.get("owner") != control_id or not isinstance(
            data.get("until"), (float, int)
        ):
            continue
        # Admission and operation are owned by this same event loop.
        client.closing = True
        while client.operation is not None and time.time() < data["until"]:
            await asyncio.sleep(0.25)
        request.unlink(missing_ok=True)
        if time.time() >= data["until"]:
            client.closing = False
            continue
        server.should_exit = True
        return


class ManagedService:
    def __init__(self, root: Path):
        self.root = root
        self.owner = root / "control-owner.json"

    def health(self) -> dict | None:
        try:
            # Windows loopback takes about two seconds to report WSAECONNREFUSED.
            response = httpx.get(
                URL, timeout=httpx.Timeout(1.5, connect=4), trust_env=False
            )
            response.raise_for_status()
            data = response.json()
            if (
                isinstance(data, dict)
                and data.get("service") == "boss_ocr"
                and data.get("version") == 2
                and isinstance(data.get("workers"), dict)
                and isinstance(data["workers"].get(WORKER), dict)
            ):
                return data
        except httpx.ConnectError:
            return None
        except (httpx.HTTPError, ValueError):
            pass
        return {"service": "unknown"}

    def owned(self, health: dict | None) -> bool:
        if not health or health.get("service") != "boss_ocr":
            return False
        owner = read_json(self.owner)
        return bool(
            owner.get("id")
            and owner["id"] == health.get("control_id")
            and owner.get("instance")
            and owner["instance"] == health.get("instance_id")
        )

    def start(self) -> None:
        with exclusive(self.root):
            if self.health() is not None:
                raise Halt("2936 已被占用，请刷新服务状态")
            if (self.root / "STOP").exists():
                raise Halt("检测到 STOP，已保留停采状态")
            launch_id = uuid4().hex
            env = dict(os.environ, **{ENV: launch_id, "PYTHONUTF8": "1"})
            with (self.root / "service-console.log").open("ab") as log:
                process = subprocess.Popen(
                    [sys.executable, str(BASE / "boss_ocr_server.py")],
                    cwd=BASE,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and process.poll() is None:
            health = self.health()
            if (
                health
                and health.get("control_id") == launch_id
                and health.get("instance_id")
            ):
                save_json(
                    self.owner, {"id": launch_id, "instance": health["instance_id"]}
                )
                return
            time.sleep(0.4)
        raise Halt(
            "未能确认新实例，请检查 2936 和 runtime/boss-ocr/service-console.log"
        )

    def stop(self, health: dict) -> None:
        if not self.owned(health):
            raise Halt("外部实例请在原终端按 Ctrl+C 停止，管理台不会接管")
        instance = health["instance_id"]
        if len(instance) != 32 or not instance.isalnum():
            raise Halt("无法确认服务实例")
        request = self.root / f"stop-{instance}.json"
        until = time.time() + DRAIN_SECONDS
        save_json(request, {"owner": health["control_id"], "until": until})
        while time.time() < until + 10:
            time.sleep(0.5)
            live = self.health()
            if live is None and not request.exists():
                try:
                    with exclusive(self.root):
                        self.owner.unlink(missing_ok=True)
                        return
                except RuntimeError:
                    continue
            if live and live.get("instance_id") != instance:
                raise Halt("2936 的实例身份已变化，已中止维护")
        raise Halt("等待排空或退出超时，未强制结束进程，请检查当前任务")
