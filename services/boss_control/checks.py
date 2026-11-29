from __future__ import annotations

import asyncio
from dataclasses import replace
import ipaddress
import json
from pathlib import Path
import socket
import time

import httpx

from .files import PRIVATE, write_mihomo
from .processes import Processes
from .types import ControlError, Node

IP_ENDPOINTS = ("https://httpbin.org/ip", "https://api.ipify.org?format=json")


def parse_ip(body: str) -> str | None:
    try:
        value = json.loads(body)
        candidate = (value.get("ip") or value.get("origin")) if isinstance(value, dict) else None
        return str(ipaddress.ip_address(candidate.strip())) if isinstance(candidate, str) else None
    except (ValueError, TypeError):
        return None


def classify_target(status: int, location: str, body: str) -> str:
    content = (location + " " + body[:200000]).lower()
    if any(word in content for word in ("captcha", "安全验证", "人机验证", "verify-slider")):
        return "verification"
    if any(word in location.lower() for word in ("login", "passport")):
        return "login"
    if status in {403, 429}:
        return "denied"
    if status == 200 and ("boss直聘" in content or "boss 直聘" in content):
        return "page_response"
    return "unknown"


def free_ports(start: int, end: int, count: int) -> list[int]:
    result = []
    for port in range(start, end):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        result.append(port)
        if len(result) == count:
            return result
    raise ControlError("检测端口不足")


class Checker:
    def __init__(self, processes: Processes):
        self.processes = processes
        self.target_lock = asyncio.Lock()
        self.last_target = 0.0

    async def inspect(self, node: Node, *, target: bool = False) -> dict:
        result = {"network": "failed", "egress_ip": None, "latency_ms": None, "target": "not_tested", "error": None}
        started = time.monotonic()
        async with httpx.AsyncClient(proxy=f"http://127.0.0.1:{node.port}", trust_env=False, timeout=8, follow_redirects=False) as client:
            for endpoint in IP_ENDPOINTS:
                try:
                    response = await client.get(endpoint)
                    ip = parse_ip(response.text) if response.status_code == 200 else None
                    if ip:
                        result.update(network="ok", egress_ip=ip, latency_ms=round((time.monotonic()-started)*1000), error=None)
                        break
                    result["error"] = "invalid_ip_response"
                except httpx.TimeoutException:
                    result["error"] = "timeout"
                except httpx.ProxyError:
                    result["error"] = "proxy_error"
                except httpx.HTTPError:
                    result["error"] = "connection_or_tls_error"
            if target and result["network"] == "ok":
                async with self.target_lock:
                    await asyncio.sleep(max(0, 3-(time.monotonic()-self.last_target)))
                    try:
                        response = await client.get("https://www.zhipin.com/web/geek/jobs")
                        result["target"] = classify_target(response.status_code, response.headers.get("location", ""), response.text)
                        result["target_status"] = response.status_code
                    except httpx.TimeoutException:
                        result["target"] = "timeout"
                    except httpx.HTTPError:
                        result["target"] = "connection_error"
                    finally:
                        self.last_target = time.monotonic()
        return result

    async def endpoints_available(self) -> bool:
        async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
            for endpoint in IP_ENDPOINTS:
                try:
                    response = await client.get(endpoint)
                    if response.status_code == 200 and parse_ip(response.text):
                        return True
                except httpx.HTTPError:
                    pass
        return False

    async def stage(self, key: str, nodes: list[Node]) -> tuple[list[Node], Path]:
        directory = PRIVATE / "checks" / key
        ports = free_ports(25000, 29999, len(nodes) + 1)
        staged = [replace(node, port=ports[index]) for index, node in enumerate(nodes)]
        write_mihomo(staged, directory, controller_port=ports[-1])
        await self.processes.validate(directory)
        try:
            await asyncio.to_thread(self.processes.spawn, "mihomo", directory)
            await self.processes.ready("mihomo", controller_port=ports[-1])
        except BaseException:
            await asyncio.to_thread(self.processes.stop, "mihomo", directory)
            raise
        return staged, directory
