import base64
import json

import pytest

from services.boss_control.imports import ImportRejected, parse_upload, reconcile_nodes


def node(name="a", server="example.com"):
    return {"name": name, "type": "ss", "server": server, "port": 443,
            "cipher": "aes-128-gcm", "password": "secret"}


def test_reordering_and_renaming_preserves_identity_and_port():
    original = reconcile_nodes([node(), node("b", "other.example")], [])
    changed = reconcile_nodes([node("renamed", "other.example"), node("renamed-a")], original)
    assert [(n.id, n.port) for n in changed] == [(original[1].id, original[1].port), (original[0].id, original[0].port)]


def test_secret_change_creates_new_identity_and_never_reuses_live_port():
    original = reconcile_nodes([node()], [])
    changed = reconcile_nodes([{**node(), "password": "new"}], original)
    assert changed[0].id != original[0].id
    assert changed[0].port != original[0].port


def test_duplicate_connection_is_collapsed_but_unsupported_item_is_not_silently_dropped():
    assert len(reconcile_nodes([node(), node("alias")], [])) == 1
    with pytest.raises(ImportRejected):
        parse_upload("bad.txt", b"vless://abc@host:443#one\nunsupported://foo")


def test_yaml_only_extracts_nodes():
    parsed = parse_upload("nodes.yaml", b"proxies:\n- {name: A, type: ss, server: host, port: 443, cipher: aes-128-gcm, password: x}\nexternal-controller: 0.0.0.0:9999\ntun: {enable: true}\n")
    assert len(parsed) == 1
    assert "external-controller" not in parsed[0]


def test_base64_links_and_ss_userinfo():
    auth = base64.b64encode(b"aes-128-gcm:secret").decode()
    content = base64.b64encode(f"ss://{auth}@example.com:443#test".encode())
    parsed = parse_upload("nodes.txt", content)
    assert parsed[0]["password"] == "secret"
    assert parsed[0]["server"] == "example.com"


def test_legacy_mapping_requires_known_upstream():
    with pytest.raises(ImportRejected, match="上游"):
        parse_upload("pool.json", json.dumps([{"proxy_id": "old", "local_proxy_url": "http://127.0.0.1:18081"}]).encode())


def test_empty_replacement_rejected():
    with pytest.raises(ImportRejected):
        parse_upload("empty.yaml", b"proxies: []")


def test_public_node_does_not_contain_credentials_or_endpoint():
    public = reconcile_nodes([node()], [])[0].public()
    assert "secret" not in json.dumps(public)
    assert "example.com" not in json.dumps(public)
