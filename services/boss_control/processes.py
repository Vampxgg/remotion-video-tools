from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import socket
import sys
import time

import httpx
import psutil

from .files import ROOT, MIHOMO, RUNTIME, atomic_json, service_secret
from .types import ControlError


class Processes:
    def __init__(self):
        self.exe = ROOT / "static/proxy/mihomo-boss/mihomo.exe"

    def _matches(self, process: psutil.Process, name: str, directory: Path | None = None) -> bool:
        try:
            args = process.cmdline()
            if name == "boss":
                server = ("boss_server:app" in args and "2926" in args) or any(Path(a).name == "boss_server.py" for a in args[1:])
                return (Path(process.cwd()).resolve() == ROOT.resolve() and server
                        and Path(process.exe()).name.lower().startswith("python"))
            return (Path(process.exe()).resolve() == self.exe.resolve() and "-d" in args
                    and Path(args[args.index("-d") + 1]).resolve() == (directory or MIHOMO).resolve())
        except (psutil.Error, ValueError, IndexError, OSError):
            return False

    def find(self, name: str, directory: Path | None = None) -> psutil.Process | None:
        for process in psutil.process_iter(["name"]):
            executable = (process.info.get("name") or "").lower()
            relevant = executable.startswith("python") if name == "boss" else executable in {"mihomo", "mihomo.exe"}
            if relevant and self._matches(process, name, directory):
                return process
        return None

    def info(self, name: str) -> dict:
        process = self.find(name)
        try:
            return {"running": bool(process), "pid": process.pid if process else None,
                    "started_at": process.create_time() if process else None}
        except psutil.Error:
            return {"running": False, "pid": None}

    def spawn(self, name: str, directory: Path | None = None) -> psutil.Process:
        existing = self.find(name, directory)
        if existing:
            return existing
        command = ([sys.executable, "-m", "uvicorn", "boss_server:app", "--host", "127.0.0.1", "--port", "2926", "--workers", "1"]
                   if name == "boss" else [str(self.exe), "-d", str(directory or MIHOMO)])
        RUNTIME.mkdir(parents=True, exist_ok=True)
        with (RUNTIME / f"{name}-process.log").open("ab") as log:
            environment = dict(os.environ)
            if name == "boss":
                environment["BOSS_ZHIPIN_MANAGE_CHROME_WORKERS"] = "true"
            child = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     env=environment,
                                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        process = psutil.Process(child.pid)
        if not directory:
            atomic_json(RUNTIME / f"{name}-process.json", {"pid": child.pid, "created_at": process.create_time()})
        return process

    def stop(self, name: str, directory: Path | None = None) -> None:
        process = self.find(name, directory)
        if not process:
            return
        created = process.create_time()
        if not self._matches(process, name, directory) or psutil.Process(process.pid).create_time() != created:
            raise ControlError("进程归属无法验证")
        process.terminate()
        try:
            process.wait(timeout=15)
        except psutil.TimeoutExpired as exc:
            raise ControlError("进程未正常退出，未强制终止") from exc

    async def validate(self, directory: Path) -> None:
        def check():
            return subprocess.run([str(self.exe), "-t", "-d", str(directory)], cwd=ROOT, capture_output=True, timeout=20,
                                  creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        result = await asyncio.to_thread(check)
        if result.returncode:
            raise ControlError("mihomo 配置校验失败，请检查协议必填参数；原配置未修改")

    async def ready(self, name: str, timeout: float = 30, controller_port: int = 19090) -> None:
        url = "http://127.0.0.1:2926/health" if name == "boss" else f"http://127.0.0.1:{controller_port}/version"
        deadline = time.monotonic() + timeout
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            while time.monotonic() < deadline:
                try:
                    response = await client.get(url, headers={"Authorization": "Bearer " + service_secret()})
                    if response.status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(.5)
        raise ControlError(f"{name} 未能在限定时间内就绪")

    async def reload_mihomo(self) -> None:
        if not self.find("mihomo"):
            await asyncio.to_thread(self.spawn, "mihomo")
            await self.ready("mihomo")
            return
        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            result = await client.put("http://127.0.0.1:19090/configs?force=true",
                                      headers={"Authorization": "Bearer " + service_secret()},
                                      json={"payload": (MIHOMO / "config.yaml").read_text(encoding="utf-8")})
        if result.status_code != 204:
            raise ControlError("mihomo 配置重载失败")

    async def boss(self, action: str = "status", payload: dict | None = None) -> dict | None:
        def listening() -> bool:
            with socket.socket() as sock:
                sock.settimeout(.2)
                return sock.connect_ex(("127.0.0.1", 2926)) == 0
        if not await asyncio.to_thread(listening):
            if await asyncio.to_thread(self.find, "boss"):
                raise ControlError("BOSS 正在启动或管理接口不可达，无法确认占用状态")
            return None
        async with httpx.AsyncClient(trust_env=False, timeout=180 if action in {"reload", "worker-command"} else 5) as client:
            try:
                response = await client.request("GET" if payload is None else "POST", f"http://127.0.0.1:2926/internal/control/{action}",
                                                headers={"x-control-key": service_secret()}, json=payload)
            except httpx.ConnectError:
                if await asyncio.to_thread(self.find, "boss"):
                    raise ControlError("BOSS 进程存在但管理接口不可达，不能确认占用状态")
                return None
        if response.status_code == 409:
            raise ControlError(response.json().get("detail", "操作被拒绝"))
        if response.status_code != 200:
            raise ControlError("BOSS 管理接口不可用或操作被拒绝，请确认服务已升级")
        return response.json()
