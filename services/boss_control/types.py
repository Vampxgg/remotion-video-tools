from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Literal, TypedDict

from pydantic import BaseModel, Field, JsonValue


class ControlError(Exception):
    """An actionable, safe-to-display control-plane error."""


@dataclass
class Node:
    id: str
    name: str
    port: int
    fingerprint: str
    upstream: dict[str, JsonValue]
    enabled: bool = True
    source: str = ""

    def document(self) -> dict[str, JsonValue]:
        return asdict(self)

    @classmethod
    def restore(cls, value: dict) -> Node:
        return cls(**value)

    def public(self) -> dict[str, JsonValue]:
        return {"id": self.id, "name": self.name, "port": self.port,
                "protocol": str(self.upstream.get("type", "")), "enabled": self.enabled,
                "source": self.source, "fingerprint": self.fingerprint}


def fingerprint(upstream: dict[str, JsonValue]) -> str:
    connection = {key: value for key, value in upstream.items() if key != "name"}
    return hashlib.sha256(json.dumps(connection, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


class WorkerConfig(TypedDict):
    worker_id: str
    browser_host_port: str
    profile_id: str
    proxy_id: str
    per_worker_concurrency: int


class ApplyRequest(BaseModel):
    expected_version: str
    bindings: dict[str, str] = Field(default_factory=dict)
    accept_drift: bool = False


class CheckRequest(BaseModel):
    node_ids: list[str] = Field(default_factory=list, max_length=1000)
    revision_id: str | None = None
    target: bool = False


class ActionRequest(BaseModel):
    action: Literal["start", "stop", "restart", "pause", "resume", "switch", "verify", "check_exit"]
    proxy_id: str | None = None
    expected_version: str = ""
    preview_token: str = ""
    idempotency_key: str = Field(default="", max_length=100)


class BindingRequest(BaseModel):
    worker_id: str
    expected_version: str
    preview_token: str = ""


class EditRequest(BaseModel):
    expected_version: str
    node_ids: list[str] = Field(default_factory=list, max_length=1000)
    enabled: bool | None = None
    strategy: Literal["ordered", "random", "round_robin"] | None = None
