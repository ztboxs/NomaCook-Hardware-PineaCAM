"""手机预览：替 CAM 领预览任务、回报，并管着页面起的那个预览进程什么时候开、什么时候停。

契约是 CONTRACT-PINEACAM-TOOL-001「增量 2026-12-27」加 CONTRACT-CALIBRATION-001-v3 第 7、10、14 节。分工：

- **Bridge（这里）** 有设备令牌，领任务、报 ready / failed / closed。它不碰画面，也不起进程。
- **页面** 从 /status 的 preview 字段看到一个编号，就起一个预览进程（cam_app/nomacook_page/viewer.py）。
- **预览进程** 开临时地址、送画面。它先连上 Bridge 报到（POST /preview/hello），之后才开端口，再在同一条连接上
  报地址（/preview/ready）。这条连接是两边的「命」：Bridge 不要了就关掉自己这半边，它看到就停；它没了，不管是
  正常退出还是被强杀，连接都会断，Bridge 才报 closed。没报到过的进程一定没开过端口。

预览进程从开端口前到全部断开后还握着一把文件锁（VIEW_LOCK）。Bridge 重启后看不到以前那条连接，所以报 closed 之前
一律先看这把锁放开了没有。

线程：poller 只管长轮询，agent 只管处理，报 ready 另起一个。预览开着的时候 agent 不碰网络，要停马上就停。都不和心跳、
状态、工具调用共用连接或锁。
日志只写发生了什么，不写租约编号、地址、路径。
"""

from __future__ import annotations

import fcntl
import ipaddress
import logging
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .config import Config
from .errors import BridgeError
from .status import PAGE_GONE, StatusMonitor
from .transport import call

LOG = logging.getLogger("nomacook.cam_bridge")

CONTRACT = "calibration.contract.v3"
LONG_POLL = 10
# 页面没开、或正在做菜时，隔这么久看一眼：只为收掉遗留的停止任务。
IDLE_POLL = 15.0
RETRY = 2.0
# /status 最多压住这么久再回，和页面原来的读取间隔一样；要开、要停预览时马上回。
HOLD = 0.7
# 从领到任务算起。Backend 给整个启动 10 秒，留点时间回报。
START_WAIT = 8.0
# 这么久没有成功领过任务（204 也算），就当联系不上 Backend。
CONTACT_LOST = 60.0
TICK = 0.25

# 预览进程握着的锁，就是页面的交接目录名加 .lock（见 cam_app/nomacook_page/viewer.py）。
VIEW_LOCK = "/dev/shm/nomacook_view.lock"

STREAM = "CALIBRATION_STREAM_UNAVAILABLE"
CONTROL = "CALIBRATION_CONTROL_UNAVAILABLE"

LEASE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
FIELDS = {
    "start": {"contract_version", "lease_id", "generation", "operation", "start_deadline", "limits"},
    "stop": {"contract_version", "lease_id", "generation", "operation", "stop_reason", "stop_deadline"},
}
LIMITS = {"max_clients": 1, "min_path_entropy_bits": 128, "control_watchdog_ms": 60000}
STOP_REASONS = ("app_close", "app_cancel", "lease_expired", "start_timeout", "stream_failed", "control_timeout")
MOMENT = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d{1,9})?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)", re.ASCII)
PRIVATE = [ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]


def lan_address(backend_url: str) -> str | None:
    """现在访问 Backend 走的那个局域网 IPv4。UDP 的 connect 只查路由，不发任何数据。"""
    origin = urlsplit(backend_url)
    port = origin.port or (443 if origin.scheme == "https" else 80)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((origin.hostname, port))
            address = ipaddress.ip_address(probe.getsockname()[0])
    except (OSError, ValueError):
        return None
    return str(address) if any(address in net for net in PRIVATE) else None


def viewer_gone() -> bool:
    """没有预览进程还握着锁：端口都关了，连接都断了。锁文件不在，就是开机以来没开过预览。"""
    try:
        fd = os.open(VIEW_LOCK, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except FileNotFoundError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def _moment(value: Any) -> bool:
    found = MOMENT.fullmatch(value) if isinstance(value, str) else None
    try:
        return found is not None and bool(datetime.fromisoformat(found[1]))
    except ValueError:
        return False


@dataclass(frozen=True)
class Assignment:
    lease_id: str
    generation: int
    operation: str


def _limits(value: Any) -> bool:
    return isinstance(value, dict) and value == LIMITS and all(type(number) is int for number in value.values())


def parse(value: dict[str, Any]) -> Assignment:
    """不合契约的任务当作没有联系上，不猜。"""
    operation = value.get("operation")
    lease_id, generation = value.get("lease_id"), value.get("generation")
    if (
        operation not in ("start", "stop")
        or set(value) != FIELDS[operation]
        or value["contract_version"] != CONTRACT
        or not isinstance(lease_id, str)
        or not LEASE_ID.fullmatch(lease_id)
        or type(generation) is not int
        or not 1 <= generation < 2**64
        or not _moment(value[f"{operation}_deadline"])
        or (operation == "stop" and value["stop_reason"] not in STOP_REASONS)
        or (operation == "start" and not _limits(value["limits"]))
    ):
        raise BridgeError("RESPONSE_INVALID", "预览任务无法识别。", 502, True)
    return Assignment(lease_id, generation, operation)


@dataclass
class Job:
    """正在处理的一次预览。number 是给页面看的编号，0 表示一开始就没答应，没有起过进程。"""

    lease_id: str
    generation: int
    number: int = 0
    since: float = field(default_factory=time.monotonic)
    conn: socket.socket | None = None  # 预览进程报到的那条连接
    gone: bool = False  # 那条连接断了
    endpoint: str = ""
    ready: bool = False  # Backend 收下了 ready
    ending: str | None = None  # 要收尾了：报 failed 用的错误码；空的是 Backend 让停的，不用报 failed
    superseded: bool = False  # Backend 已经给了更新的任务：收掉就行，不用再报
    retry_at: float = 0.0


class PreviewAgent:
    def __init__(self, config: Config, monitor: StatusMonitor) -> None:
        self.config = config
        self.monitor = monitor
        self._cv = threading.Condition()
        self._stop = False
        self._job: Job | None = None
        self._found: Assignment | None = None
        self._released = ""  # 最近一次 Backend 收下了 closed 的租约
        self._sent: dict[tuple[str, int, str], dict[str, Any]] = {}  # 报过的内容：重试时原样再报，时间不变
        self._settled = False  # 上次领到的任务办好了，poller 不用等，马上再去领
        self._asked_at = float("-inf")  # 会开预览的页面最近一次来读状态
        self._contact = time.monotonic()
        self._trouble = ""
        self._threads = [
            threading.Thread(target=self._guard, args=(step,), name=name, daemon=True)
            for name, step in (("preview-poll", self._poll), ("preview", self._work))
        ]

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        """Bridge 要退出：让预览进程停。没报完的由下次启动收掉 Backend 给的停止任务。"""
        with self._cv:
            self._stop = True
            if self._job is not None:
                self._hang_up(self._job)
            self._cv.notify_all()

    def _guard(self, step) -> None:  # noqa: ANN001
        while not self._stop:
            try:
                step()
            except Exception as exc:  # 任何意外都不能让它停下；文字可能带路径，只记类型
                self._note(type(exc).__name__)
                self._pause(RETRY)

    def _note(self, trouble: str) -> None:
        if trouble != self._trouble:
            if trouble:
                LOG.warning("preview trouble: %s", trouble)
            self._trouble = trouble

    def _pause(self, seconds: float) -> None:
        with self._cv:
            self._cv.wait_for(lambda: self._stop, seconds)

    # 页面和预览进程

    @property
    def wanted(self) -> int:
        """页面现在该开着的那个预览的编号，0 是不要。"""
        job = self._job
        return job.number if job is not None and job.ending is None else 0

    def page_asks(self, known: int) -> None:
        """会开预览的页面来读状态，它手上的编号是 known。没变就压住一会儿再回：要开的时候它马上知道。
        做菜时不压，和以前一样快。"""
        with self._cv:
            self._asked_at = time.monotonic()
            if not self.monitor.cooking():
                self._cv.wait_for(lambda: self._stop or self.wanted != known, HOLD)

    def hello(self, number: int, conn: socket.socket) -> str | None:
        """预览进程报到。还要它就给它监听的地址；不要了、或没有局域网地址，返回 None，它不会开端口。"""
        if not number or number != self.wanted:
            return None
        address = lan_address(self.config.backend_url)
        with self._cv:
            job = self._job
            if job is None or number != self.wanted or job.conn is not None:
                return None
            if address is None:
                LOG.warning("preview refused: no private IPv4 address")
                job.ending = STREAM
                self._cv.notify_all()
                return None
            job.conn = conn
            return address

    def offer(self, number: int, endpoint: str, conn: socket.socket) -> None:
        with self._cv:
            job = self._job
            if job is None or job.number != number or job.conn is not conn or job.endpoint:
                return
            job.endpoint = endpoint
        threading.Thread(target=self._say_ready, args=(job,), name="preview-ready", daemon=True).start()

    def left(self, conn: socket.socket) -> None:
        with self._cv:
            job = self._job
            if job is not None and job.conn is conn:
                job.gone = True
                self._cv.notify_all()

    @staticmethod
    def _hang_up(job: Job) -> None:
        if job.conn is not None and not job.gone:
            try:
                job.conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    # 能不能给

    def _blocked(self) -> str:
        """现在为什么不能提供预览；能提供是空的。"""
        if self.monitor.page_ready() is not True:
            return "page not ready"
        if time.monotonic() - self._asked_at >= PAGE_GONE:
            return "page cannot preview"
        return "cooking" if self.monitor.cooking() else ""

    def _live(self) -> bool:
        """要不要一直长轮询。"""
        opened = time.monotonic() - self._asked_at < PAGE_GONE
        return self._job is not None or (opened and not self.monitor.cooking())

    # Backend

    def _call(
        self, method: str, path: str, body: dict[str, Any] | None = None, wait: float = 0.0
    ) -> dict[str, Any] | None:
        return call(
            self.config.backend_url, method, "/api/hardware/v1/" + path, body,
            authorization=f"Bearer {self.config.read_token()}",
            timeout=self.config.timeout_seconds + wait, empty_ok=True,
        )  # fmt: skip

    def _current(self, wait: int = 0) -> Assignment | None:
        value = self._call("GET", f"calibration-assignments/current?wait_seconds={wait}", wait=wait)
        found = None if value is None else parse(value)
        self._contact = time.monotonic()
        return found

    def _report(self, lease: Job | Assignment, what: str, **values: Any) -> bool:
        """报一次，同一件事重试时内容和第一次一样。收下了返回 True，明确不收（状态已经变了）返回 False；没送到就抛，之后再报。"""
        body = {"contract_version": CONTRACT, "generation": lease.generation, **values}
        body = self._sent.setdefault((lease.lease_id, lease.generation, what), body)
        try:
            self._call("POST", f"calibration-leases/{lease.lease_id}:{what}", body)
        except BridgeError as exc:
            if exc.status in {400, 404, 409, 410}:
                return False
            raise
        return True

    def _closed(self, lease: Job | Assignment) -> bool:
        """先确认 viewer_gone 再调。"""
        accepted = self._report(lease, "closed", preview_server_stopped=True, camera_owner_released=True, closed_at=_now())
        if accepted:
            self._released = lease.lease_id
        self._sent = {}
        return accepted

    def _say_ready(self, job: Job) -> None:
        """单独的线程：回应慢的时候不耽误停。已经要停了，晚到的回应不算数。"""
        again = False
        while job.ending is None and not self._stop:
            try:
                accepted = self._report(job, "ready", started_at=_now(), stream_endpoint=job.endpoint)
                if not accepted and again:
                    # 上一次可能收下了、只是回应丢了：没有待办的任务，就是已经 ready。
                    accepted = self._current() is None
            except Exception as exc:  # 文字可能带地址，只记错误码或类型
                self._note(exc.code if isinstance(exc, BridgeError) else type(exc).__name__)
                again = True
                self._pause(TICK)
                continue
            with self._cv:
                if job.ending is not None:
                    return
                job.ready = accepted
            if accepted:
                LOG.info("preview ready after %.1f s", time.monotonic() - job.since)
                self._settle()
            else:
                self._end(job, STREAM, "backend no longer wants it")
            return

    # 领任务

    def _poll(self) -> None:
        live = self._live()
        try:
            found = self._current(LONG_POLL if live else 0)
        except BridgeError as exc:
            self._note(exc.code)
            self._pause(RETRY)
            return
        self._note("")
        with self._cv:
            if found is not None:
                self._found, self._settled = found, False
                self._cv.notify_all()
                # 没办好之前 Backend 会一直马上返回同一个任务：办好了再去领，最多等 1 秒。
                self._cv.wait_for(lambda: self._stop or self._settled, 1.0)
                return
        until = time.monotonic() + (0 if live else IDLE_POLL)
        while time.monotonic() < until and not self._live() and not self._stop:
            self._pause(min(1.0, IDLE_POLL))  # 页面开了，最多 1 秒后就开始长轮询

    # 处理

    def _work(self) -> None:
        with self._cv:
            # 没有预览时一直睡着。有的时候隔一会儿看一眼页面还在不在、做菜开始没有。
            self._cv.wait_for(self._due, TICK if self._job is not None else None)
            if self._stop:
                return
            found, self._found = self._found, None
        if found is not None:
            self._take(found)
        job = self._job
        if job is None:
            return
        if job.ending is None:
            self._watch(job)
        if job.ending is not None and time.monotonic() >= job.retry_at:
            self._finish(job)

    def _due(self) -> bool:
        """有没有事要马上做。"""
        if self._stop or self._found is not None:
            return True
        job = self._job
        if job is None or time.monotonic() < job.retry_at:
            return False
        return job.gone or (job.ending is not None and job.conn is None)

    def _take(self, found: Assignment) -> None:
        if found.lease_id == self._released:
            self._settle()  # 报 failed 后长轮询又送来它的停止任务，而 closed 已经收下了
            return
        job = self._job
        if job is not None and (job.lease_id, job.generation) != (found.lease_id, found.generation):
            if found.generation < job.generation:
                return  # 迟到的旧任务
            job.superseded = True
            self._end(job, "", "superseded")
            self._finish(job)
            if self._job is not None:
                return  # 旧的还没停：poller 会再把这个任务送来
            job = None
        if found.operation == "stop":
            if job is None:
                # 上次遗留的。Bridge 重启过的话，那个预览进程可能还没停：不报，poller 会再把这个任务送来。
                if viewer_gone() and self._closed(found):
                    LOG.info("preview leftover closed")
                    self._settle()
                return
            self._end(job, "", "asked by backend")
            return
        if job is not None:
            return  # 正在开
        why = self._blocked()
        with self._cv:
            self._sent = {}  # 以前那次没报完的不用再报了
            self._job = Job(found.lease_id, found.generation, 0 if why else secrets.randbelow(2**31 - 1) + 1)
            if why:
                self._job.ending = STREAM
            self._cv.notify_all()
        LOG.info("preview %s", f"refused: {why}" if why else "starting")

    def _watch(self, job: Job) -> None:
        now = time.monotonic()
        if job.gone:
            self._end(job, STREAM, "preview process ended")
        elif why := self._blocked():
            self._end(job, STREAM, why)
        elif now - self._contact > CONTACT_LOST:
            self._end(job, CONTROL, "backend unreachable")
        elif not job.ready and now - job.since > START_WAIT:
            self._end(job, STREAM, "no picture in time")

    def _end(self, job: Job, code: str, why: str) -> None:
        """让预览进程停，不等，也不碰网络。"""
        with self._cv:
            if job.ending is None:
                LOG.info("preview stopping: %s", why)
            if job.ending is None or not code:
                job.ending = code
            self._hang_up(job)
            self._cv.notify_all()

    def _finish(self, job: Job) -> None:
        """预览进程真的没了，才报。"""
        self._hang_up(job)
        if job.conn is not None and not job.gone:
            return
        if not viewer_gone():
            job.retry_at = time.monotonic() + TICK
            return
        try:
            accepted = job.superseded or self._report_end(job)
        except BridgeError as exc:
            self._note(exc.code)
            job.retry_at = time.monotonic() + RETRY
            return
        if not job.superseded:
            LOG.info("preview closed" if accepted else "preview already released")
        with self._cv:
            self._job = None
        self._settle()

    def _report_end(self, job: Job) -> bool:
        if job.ending:
            current = self._current()
            if current is not None and current.lease_id != job.lease_id:
                return True  # 已经是下一次了
            if current is None or current.operation == "start":
                # 还没有人让它停（ready 或 starting）：先说明原因。已经在关或到了终态的，直接报 closed。
                self._report(job, "failed", code=job.ending)
        return self._closed(job)

    def _settle(self) -> None:
        with self._cv:
            self._settled = True
            self._cv.notify_all()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
