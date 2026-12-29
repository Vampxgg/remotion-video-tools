"""Event-loop owned admission, with one serial Windows worker for blocking calls."""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from services.boss_backend import BackendFailure
from utils.logger import setup_module_logger
from utils.settings import settings

from .paging import DETAIL_CAP, Collector
from .schema import Halt, PauseDetail, WindowSnapshot
from .session import SECURITY, Session

logger = setup_module_logger(__name__, "boss_ocr/worker.log")
WORKER = "boss-ocr-1"
MANUAL = {"paused", "login_required", "account_restricted", SECURITY}


class Budget:
    def __init__(self, seconds: float, operation_id: str | None = None):
        self.started = time.perf_counter()
        self.end = time.monotonic() + seconds
        self.operation_id = operation_id or uuid4().hex
        self.stage = "verify" if operation_id else "collect"
        self.window: WindowSnapshot = {}
        self.diagnostic: dict[str, object] = {}
        self.stop = threading.Event()
        self.handoff: bytes | None = None

    def elapsed_ms(self) -> float:
        return round((time.perf_counter() - self.started) * 1000, 3)

    def remaining(self):
        left = self.end - time.monotonic()
        if left <= 0 or self.stop.is_set():
            raise TimeoutError("采集预算耗尽")
        return left

    def wait(self, seconds):
        if seconds > 0:
            self.stop.wait(min(self.remaining(), seconds))
        self.remaining()


class BossOcrClient:
    detail_cap = DETAIL_CAP

    def __init__(self, session=None):
        self.session = session or Session()
        self.collector = Collector(self.session)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="boss-ocr")
        self.instance = uuid4().hex
        self.seq = 0
        self.state = "unverified"
        self.operation = None
        self.budget = None
        self.closing = False
        self.verifying = False
        self.unsaved_pause: PauseDetail | None = None
        self.verification = {
            "state": self.state,
            "checked_at": None,
            "operation_id": None,
        }

    def _reason(self):
        if self.closing:
            return "maintenance"
        if self.operation:
            return (
                "recovering" if self.verifying or self.budget.stop.is_set() else "busy"
            )
        blocked = self.session.blocked()
        if blocked:
            self.state = blocked
        return None if self.state in {"healthy", "candidate"} else self.state

    def worker_status(self):
        reason = self._reason()
        detail = None
        if reason in MANUAL:
            detail = (
                self.unsaved_pause.model_dump()
                if self.unsaved_pause
                else self.session.pause_detail
            )
        return {
            WORKER: {
                "state": "checking" if self.verifying else self.state,
                "can_accept": not reason,
                "in_flight": int(bool(self.operation) and not self.verifying),
                "unavailable_reason": reason,
                "pause_detail": detail,
                "blockers": [reason] if reason else [],
                "verification": dict(self.verification),
            }
        }

    def health_sample(self):
        self.seq += 1
        return {
            "snapshot_id": f"{self.instance}:{self.seq}",
            "observed_at": time.time(),
            "service": {
                "status": "online",
                "maintenance": self.closing,
                "backend": "boss_ocr",
                "instance_id": self.instance,
            },
            "workers": self.worker_status(),
        }

    def verification_in_progress(self, worker_id=None):
        return self.verifying and worker_id in (None, WORKER)

    def begin_verification(
        self, *, manual=False, worker_id=None, started=None, allow_paused=False
    ):
        if worker_id not in (None, WORKER):
            raise ValueError("未知 worker")
        reason = self._reason()
        if self.operation or self.closing or self.session.blocked():
            return
        if not manual and reason != "unverified":
            return
        if reason == "paused" and not allow_paused:
            return
        self._start_verification()
        if started is not None:
            started.add(WORKER)

    def _start_verification(self, handoff=None):
        self.verification = {
            "state": "checking",
            "operation_id": uuid4().hex,
            "checked_at": time.time(),
        }
        self.verifying = True
        self._start(40, self.session.verify, handoff=handoff)

    async def check_handoff(self):
        if (
            self.closing
            or self.operation
            or self.unsaved_pause
            or self._reason() != SECURITY
        ):
            return
        raw = await asyncio.get_running_loop().run_in_executor(
            self.executor, self.session.returned_handoff
        )
        if (
            raw
            and not self.closing
            and not self.operation
            and self.session.pending_handoff() == raw
        ):
            self._start_verification(raw)

    async def watch_handoffs(self):
        while True:
            try:
                await self.check_handoff()
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                logger.warning(
                    "检查 Ego 交还状态失败，保持暂停 (%s)", type(exc).__name__
                )
                await asyncio.sleep(25)
            await asyncio.sleep(5)

    def _start(self, timeout, fn, *args, handoff=None):
        self.budget = Budget(
            timeout, self.verification["operation_id"] if self.verifying else None
        )
        self.budget.handoff = handoff
        logger.info(
            "worker_id=%s operation_id=%s start=%s",
            WORKER,
            self.budget.operation_id,
            self.budget.stage,
        )
        task = asyncio.create_task(self._run(fn, args))
        self.operation = task
        # A cancelled HTTP caller may never retrieve the eventual exception.
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        return task

    async def _run(self, fn, args):
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                self.executor, fn, self.budget, *args
            )
            self.budget.remaining()
            if self.budget.handoff:
                if self.closing:
                    raise TimeoutError("服务正在停止")
                self.session.complete_handoff(self.budget.handoff)
            self.state = "candidate" if self.verifying else "healthy"
            self.unsaved_pause = None
            logger.info(
                "worker_id=%s operation_id=%s state=%s elapsed_ms=%s",
                WORKER,
                self.budget.operation_id,
                self.state,
                self.budget.elapsed_ms(),
            )
            if not self.verifying:
                logger.info(
                    "operation_id=%s jobs=%d pages=%s has_more=%s",
                    self.budget.operation_id,
                    len(result.get("jobs", [])),
                    result["summary"].get("pages_fetched"),
                    result["summary"].get("has_more"),
                )
                self.verification.update(state="healthy", last_success_at=time.time())
            return result
        except TimeoutError:
            if self.budget.handoff and not self.closing:
                self._pause("paused", "交还后验证超时，请人工核查原页面")
            else:
                self.state = "unverified"
                self._log_failure("timeout", "操作超时，节点需重新验证")
            raise
        except Halt as exc:
            if exc.code in MANUAL:
                self._pause(exc.code, str(exc))
                raise BackendFailure(str(exc), "boss_workers_" + exc.code) from exc
            self._log_failure(exc.code, str(exc))
            raise BackendFailure(
                str(exc), exc.code, exc.code == "boss_page_invalid"
            ) from exc
        except Exception as exc:
            self._pause(
                "paused", f"采集运行异常（{type(exc).__name__}），请核查运行环境"
            )
            raise BackendFailure(
                "采集异常，需核验窗口及运行环境", "boss_workers_paused"
            ) from exc
        finally:
            if self.verifying:
                self.verification.update(
                    state="candidate" if self.state == "candidate" else "failed",
                    checked_at=time.time(),
                    instance_id=self.instance,
                )
                self.verification["last_verification"] = dict(self.verification)
            self.operation = None
            self.verifying = False

    def _log_failure(self, code: str, message: str) -> dict[str, str | float]:
        budget = self.budget
        fields = {
            "operation_id": budget.operation_id,
            "failure_stage": budget.stage,
            "error_code": code,
            "message": message[:300] or code,
            "elapsed_ms": budget.elapsed_ms(),
            "occurred_at": time.time(),
        }
        logger.warning(
            "%s",
            json.dumps(
                {
                    "worker_id": WORKER,
                    "instance_id": self.instance,
                    "operation": "verify" if self.verifying else "collect",
                    **fields,
                    **budget.window,
                    **budget.diagnostic,
                },
                ensure_ascii=False,
            ),
        )
        return fields

    def _pause(self, state: str, message: str) -> None:
        self.state = state
        fields = self._log_failure(state, message)
        if state == SECURITY:
            fields["challenge_page"] = self.budget.diagnostic.get("challenge_page")
        detail = PauseDetail.model_validate(fields)
        try:
            if (
                self.budget.handoff
                and self.session.pending_handoff() != self.budget.handoff
            ):
                self.state = self.session.blocked() or "paused"
                return
            self.session.pause(state, detail)
        except (OSError, ValueError):
            self.unsaved_pause = detail
            logger.error("无法保存暂停标记，重启前请人工核验")

    async def scrape_many(
        self,
        keywords,
        city_codes,
        max_pages,
        max_items_per_query=None,
        include_raw=False,
        include_description=False,
        start_page=1,
        page_size=None,
        filters=None,
        *,
        timeout_seconds=None,
        boss_seen: list[str] | None = None,
    ):
        reason = self._reason()
        if reason:
            raise BackendFailure(
                "BOSS OCR 暂不可接单 " + reason,
                "boss_workers_" + reason,
                reason not in MANUAL,
            )
        timeout = timeout_seconds or settings.BOSS_ZHIPIN_SYNC_TIMEOUT_SEC
        task = self._start(
            timeout,
            self.collector.collect,
            keywords,
            city_codes,
            max_pages,
            max_items_per_query,
            include_raw,
            include_description,
            start_page,
            page_size,
            filters or {},
            boss_seen,
        )
        budget = self.budget
        try:
            result = await asyncio.wait_for(asyncio.shield(task), timeout)
        except (asyncio.CancelledError, TimeoutError):
            budget.stop.set()
            raise
        result["summary"].update(worker_id=WORKER, worker_status=self.worker_status())
        return result

    async def shutdown(self):
        self.closing = True
        if self.operation:
            self.budget.stop.set()
            await asyncio.gather(self.operation, return_exceptions=True)
        try:
            await asyncio.get_running_loop().run_in_executor(
                self.executor, self.session.close
            )
        finally:
            self.executor.shutdown()
