"""Parse untrusted files into node data, never executable mihomo configuration."""
from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import yaml
from pydantic import JsonValue

from .types import ControlError, Node, fingerprint


class ImportRejected(ControlError):
    pass


def _bounded_json(value: object) -> None:
    pending = [(value, 0)]
    count = 0
    while pending:
        current, depth = pending.pop()
        count += 1
        if count > 50000 or depth > 16:
            raise ImportRejected("节点结构过大或嵌套过深")
        if isinstance(current, dict):
            if not all(isinstance(key, str) for key in current):
                raise ImportRejected("节点字段名必须是文本")
            pending.extend((child, depth+1) for child in current.values())
        elif isinstance(current, list):
            pending.extend((child, depth+1) for child in current)
        elif not isinstance(current, (str, int, float, bool, type(None))):
            raise ImportRejected("节点包含不支持的数据类型")


def _decode(value: str) -> str:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")


def _link(line: str) -> dict[str, JsonValue]:
    scheme = line.split(":", 1)[0].lower()
    if scheme == "vmess":
        item = json.loads(_decode(line.split("://", 1)[1]))
        result = {"name": item.get("ps", "VMess"), "type": "vmess", "server": item["add"],
                  "port": int(item["port"]), "uuid": item["id"], "alterId": int(item.get("aid", 0)),
                  "cipher": item.get("scy", "auto"), "tls": item.get("tls") == "tls"}
        network = item.get("net", "tcp")
        if network not in {"tcp", "ws", "grpc"}:
            raise ImportRejected("VMess 传输类型暂不支持")
        if network != "tcp":
            result["network"] = network
        if network == "ws":
            result["ws-opts"] = {"path": item.get("path", "/"), "headers": {"Host": item.get("host", "")}}
        if network == "grpc":
            result["grpc-opts"] = {"grpc-service-name": item.get("path", "")}
        if item.get("sni"):
            result["servername"] = item["sni"]
        return result
    if scheme == "ss" and "@" not in line.split("#")[0]:
        raw, _, label = line[5:].partition("#")
        line = "ss://" + _decode(raw) + ("#" + label if label else "")
    uri = urlsplit(line)
    if scheme not in {"vless", "trojan", "ss", "http", "https", "socks5"}:
        raise ImportRejected("不支持的节点链接协议")
    if not uri.hostname or not uri.port:
        raise ImportRejected("节点链接缺少主机或端口")
    result = {"name": unquote(uri.fragment) or f"{scheme} 节点", "type": "http" if scheme == "https" else scheme,
              "server": uri.hostname, "port": uri.port}
    query = {k: v[-1] for k, v in parse_qs(uri.query).items()}
    if scheme == "ss":
        auth = unquote(uri.netloc.rsplit("@", 1)[0])
        if ":" not in auth:
            auth = _decode(auth)
        result["cipher"], result["password"] = auth.split(":", 1)
        if "plugin" in query:
            raise ImportRejected("SS 插件链接请改用完整 YAML 导入")
    elif scheme in {"vless", "trojan"}:
        result["uuid" if scheme == "vless" else "password"] = unquote(uri.username or "")
        if scheme == "vless":
            result["encryption"] = "none"
        security = query.get("security", "tls" if scheme == "trojan" else "none")
        result["tls"] = security in {"tls", "reality"}
        if query.get("sni"):
            result["servername" if scheme == "vless" else "sni"] = query["sni"]
        if query.get("fp"):
            result["client-fingerprint"] = query["fp"]
        if query.get("flow"):
            result["flow"] = query["flow"]
        if security == "reality":
            result["reality-opts"] = {"public-key": query.get("pbk", ""), "short-id": query.get("sid", "")}
        network = query.get("type", "tcp")
        if network not in {"tcp", "ws", "grpc"}:
            raise ImportRejected("链接传输类型暂不支持，请导入完整 YAML")
        if network != "tcp":
            result["network"] = network
        if network == "ws":
            result["ws-opts"] = {"path": query.get("path", "/"), "headers": {"Host": query.get("host", "")}}
        if network == "grpc":
            result["grpc-opts"] = {"grpc-service-name": query.get("serviceName", "")}
    else:
        if uri.username:
            result["username"] = unquote(uri.username)
        if uri.password:
            result["password"] = unquote(uri.password)
        if scheme == "https":
            result["tls"] = True
    return result


def parse_upload(filename: str, content: bytes, known: list[Node] | None = None) -> list[dict[str, JsonValue]]:
    if len(content) > 5 * 1024 * 1024:
        raise ImportRejected("文件超过 5 MB")
    try:
        text = content.decode("utf-8-sig").strip()
        suffix = filename.lower().rsplit(".", 1)[-1]
        if suffix == "txt":
            if "://" not in text:
                text = _decode(text)
            items = []
            for number, line in enumerate(text.splitlines(), 1):
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                try:
                    items.append(_link(line.strip()))
                except Exception as exc:
                    raise ImportRejected(f"第 {number} 行节点链接无效或协议不支持") from exc
        elif suffix in {"yaml", "yml", "json"}:
            value = json.loads(text) if suffix == "json" else yaml.safe_load(text)
            items = value.get("proxies", value.get("nodes", [])) if isinstance(value, dict) else value
        else:
            raise ImportRejected("仅支持 YAML、JSON 和 TXT 文件")
        if not isinstance(items, list) or not items or len(items) > 1000:
            raise ImportRejected("代理清单必须包含 1～1000 个节点")
        result = []
        known_by_id = {n.id: n for n in known or []}
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise ImportRejected(f"第 {index} 项不是节点对象")
            if "local_proxy_url" in item or "proxy_url" in item:
                existing = known_by_id.get(str(item.get("proxy_id", "")))
                if not existing:
                    raise ImportRejected(f"第 {index} 项缺少可关联的上游节点参数")
                item = {**existing.upstream, "name": item.get("upstream_label") or existing.name}
            elif "upstream" in item:
                item = item["upstream"]
            node = dict(item)
            if not isinstance(node.get("server"), str) or not node["server"] or not node.get("type"):
                raise ImportRejected(f"第 {index} 项缺少协议或上游主机")
            node["port"] = int(node["port"])
            if not 1 <= node["port"] <= 65535:
                raise ImportRejected(f"第 {index} 项端口不合法")
            if any(k in node for k in ("dialer-proxy", "interface-name", "routing-mark")):
                raise ImportRejected(f"第 {index} 项含依赖外部配置的路由字段，请使用独立节点")
            node["name"] = str(node.get("name") or f"节点 {index}")[:200]
            if node["type"] == "vless":
                node.setdefault("encryption", "none")
            # Reject aliases/recursive or non-JSON YAML values before storing them.
            _bounded_json(node)
            json.dumps(node, allow_nan=False)
            result.append(node)
        return result
    except ImportRejected:
        raise
    except Exception as exc:
        raise ImportRejected("文件解析失败：请检查编码、格式和节点必填字段") from exc


def reconcile_nodes(incoming: list[dict[str, JsonValue]], existing: list[Node], *, source: str = "", merge: bool = False) -> list[Node]:
    previous = {n.fingerprint: n for n in existing}
    used_ports = {n.port for n in existing}
    result: dict[str, Node] = {n.fingerprint: n for n in existing} if merge else {}
    for upstream in incoming:
        key = fingerprint(upstream)
        if key in previous:
            old = previous[key]
            result[key] = Node(old.id, str(upstream["name"]), old.port, key, upstream, old.enabled, source)
        elif key not in result:
            port = next((p for p in range(20000, 25000) if p not in used_ports), None)
            if port is None:
                raise ImportRejected("生产代理端口范围已用尽")
            used_ports.add(port)
            result[key] = Node("node-" + uuid4().hex[:16], str(upstream["name"]), port, key, upstream, source=source)
    return list(result.values())
