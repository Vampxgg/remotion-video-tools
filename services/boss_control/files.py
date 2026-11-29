"""Private runtime artifacts and generated configs; no public static paths."""
from __future__ import annotations

import json
import hashlib
import os
import secrets
from pathlib import Path

import yaml

from .types import ControlError, Node, fingerprint

ROOT = Path(__file__).resolve().parents[2]
PRIVATE = ROOT / "secrets" / "boss-control"
RUNTIME = ROOT / "runtime" / "boss-control"
MIHOMO = PRIVATE / "mihomo"
ACTIVE = PRIVATE / "active.json"


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def service_secret() -> str:
    path = PRIVATE / "service-key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass
    return path.read_text(encoding="utf-8").strip()


def legacy_snapshot() -> dict:
    from utils.settings import settings
    def configured(path: str | None, fallback: list) -> list:
        if not path:
            return fallback
        return read_json(ROOT / path, [])
    pool = configured(settings.BOSS_ZHIPIN_PROXY_POOL_FILE, settings.BOSS_ZHIPIN_PROXY_POOL)
    workers = configured(settings.BOSS_ZHIPIN_WORKERS_FILE, settings.BOSS_ZHIPIN_WORKERS)
    config_path = ROOT / "static/proxy/mihomo-boss/config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8-sig")) if config_path.exists() else {}
    proxies = {p["name"]: p for p in config.get("proxies", [])}
    listeners = {item["port"]: item for item in config.get("listeners", [])}
    nodes = []
    from urllib.parse import urlsplit
    for entry in pool:
        port = urlsplit(entry["local_proxy_url"]).port
        upstream = proxies.get(listeners.get(port, {}).get("proxy"))
        if not upstream:
            raise ControlError("现有代理库存缺少匹配的 mihomo 上游，请先修复配置")
        nodes.append(Node(entry["proxy_id"], str(upstream["name"]), port, fingerprint(upstream), upstream,
                          entry.get("enabled", True), "现有配置").document())
    return {"nodes": nodes, "workers": workers, "strategy": settings.BOSS_ZHIPIN_PROXY_SELECTION_STRATEGY}


def mihomo_config(nodes: list[Node], *, controller_port: int = 19090) -> dict:
    return {"allow-lan": False, "mode": "rule", "ipv6": False, "log-level": "warning",
            "external-controller": f"127.0.0.1:{controller_port}", "secret": service_secret(),
            "listeners": [{"name": n.id, "type": "mixed", "listen": "127.0.0.1", "port": n.port, "proxy": n.id} for n in nodes],
            "proxies": [{**n.upstream, "name": n.id} for n in nodes], "rules": ["MATCH,REJECT"]}


def write_mihomo(nodes: list[Node], directory: Path, *, controller_port: int = 19090) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "config.yaml"
    path.write_text(yaml.safe_dump(mihomo_config(nodes, controller_port=controller_port), allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def pool_entries(snapshot: dict) -> list[dict]:
    return [{"proxy_id": n["id"], "enabled": n["enabled"], "kind": "local_http",
             "local_proxy_url": f"http://127.0.0.1:{n['port']}",
             "chrome_proxy_server": f"http=127.0.0.1:{n['port']};https=127.0.0.1:{n['port']}",
             "upstream_label": n["name"], "fingerprint": n["fingerprint"]} for n in snapshot["nodes"]]


def active_document(revision: str, snapshot: dict) -> dict:
    return {"revision": revision, "snapshot": snapshot,
            "mihomo_sha256": hashlib.sha256((MIHOMO / "config.yaml").read_bytes()).hexdigest()}


def configuration_drift(revision: str, snapshot: dict) -> bool:
    active = read_json(ACTIVE, {})
    if not active:
        return False
    if active.get("revision") != revision or active.get("snapshot") != snapshot:
        return True
    path = MIHOMO / "config.yaml"
    return not path.exists() or active.get("mihomo_sha256") != hashlib.sha256(path.read_bytes()).hexdigest()
