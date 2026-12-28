"""Event-loop owned admission, with one serial Windows worker for blocking calls."""

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from services.boss_backend import BackendFailure
from utils.settings import settings

from .paging import DETAIL_CAP, Collector
from .schema import Halt
from .session import Session

logger = logging.getLogger(__name__)
WORKER = "boss-ocr-1"
MANUAL = {"paused", "login_required", "account_restricted"}


class Budget:
    def __init__(self, seconds):
        self.end = time.monotonic() + seconds
        self.stop = threading.Event()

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
        return {
            WORKER: {
                "state": "checking" if self.verifying else self.state,
                "can_accept": not reason,
                "in_flight": int(bool(self.operation) and not self.verifying),
                "unavailable_reason": reason,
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
        self.verification = {
            "state": "checking",
            "operation_id": uuid4().hex,
            "checked_at": time.time(),
        }
        self.verifying = True
        self._start(40, self.session.verify)
        if started is not None:
            started.add(WORKER)

    def _start(self, timeout, fn, *args):
        self.budget = Budget(timeout)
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
            self.state = "candidate" if self.verifying else "healthy"
            if not self.verifying:
                self.verification.update(state="healthy", last_success_at=time.time())
            return result
        except TimeoutError:
            self.state = "unverified"
            raise
        except Halt as exc:
            if exc.code in MANUAL:
                self._pause(exc.code)
                raise BackendFailure(str(exc), "boss_workers_" + exc.code) from exc
            raise BackendFailure(
                str(exc), exc.code, exc.code == "boss_page_invalid"
            ) from exc
        except Exception as exc:
            logger.error("BOSS OCR worker paused (%s)", type(exc).__name__)
            self._pause("paused")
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

    def _pause(self, state):
        self.state = state
        try:
            self.session.pause(state)
        except OSError:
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
