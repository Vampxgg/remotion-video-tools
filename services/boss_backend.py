"""请求范围的 BOSS 后端。默认不干预主服务转发或原 2926 单例。"""

from contextvars import ContextVar
from typing import Any

local_backend: ContextVar[Any | None] = ContextVar("boss_backend", default=None)


class BackendFailure(RuntimeError):
    def __init__(self, message: str, code: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
