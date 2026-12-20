import secrets

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from services.boss_control.files import service_secret
from services.boss_control.types import ControlError

router = APIRouter(prefix="/internal/control")


class RuntimeCommand(BaseModel):
    owner: str = ""
    revision: str = ""
    worker_id: str = ""
    action: str = ""
    command: dict = Field(default_factory=dict)
    evidence: dict = Field(default_factory=dict)


@router.post("/{action}", include_in_schema=False)
async def manage(action: str, payload: RuntimeCommand | None = None, x_control_key: str = Header("")):
    if not secrets.compare_digest(x_control_key, service_secret()):
        raise HTTPException(401, "Invalid control key")
    from services.boss_control.boss_runtime import runtime
    command = payload or RuntimeCommand()
    try:
        if action == "worker-command":
            from services.boss_control.worker_commands import runtime_command
            return await runtime_command(runtime, command.owner, command.action, command.command)
        async with runtime.action_lock:
            if action == "status":
                return runtime.status()
            if action == "pause":
                return runtime.pause(command.owner)
            if action == "resume":
                return runtime.resume(command.owner)
            if action == "reload":
                return await runtime.reload(command.owner, command.revision)
            if action == "worker":
                return await runtime.worker_action(command.worker_id, command.action)
            if action == "stop-workers":
                return await runtime.stop_workers(command.owner)
            if action == "evidence":
                pool = runtime.client()._proxy_pool
                if pool:
                    pool.update_evidence(command.evidence)
                return {"ok": True}
            raise HTTPException(404, "Unknown action")
    except ControlError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/status", include_in_schema=False)
async def read_status(x_control_key: str = Header("")):
    return await manage("status", None, x_control_key)
