"""应用主循环。屏幕、Harness 和 Bridge 都从外面传入，电脑上可以用假的替换。

顺序按真机验证过的组合：先启动无界面 Harness，等它接上摄像头或会话就绪，再打开屏幕和触摸
（Harness 的旧版源码记录过屏幕先占用时摄像头初始化失败）。
"""

from __future__ import annotations

import time
from typing import Any, Callable

from .bridge import BridgeLink
from .controller import Controller
from .harness import Busy, Harness, Notice, Paths, preflight
from .logs import LogFollower, remove_log
from .home import Home
from .owner import OwnerRecord, recover
from .screens import draw

FRAME = 0.5  # 没有变化时每 0.5 秒重画一次（计时每秒变）
TICK = 0.03
CAMERA_WAIT = 12.0
NOTICE_SECONDS = 60.0
CAMERA_MARKERS = ("feeder_camera", "摄像头")


class App:
    def __init__(
        self,
        device: Any,
        paths: Paths | None = None,
        *,
        harness: Harness | None = None,
        link: BridgeLink | None = None,
        home: Home | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.device = device
        self.paths = paths or Paths()
        self.harness = harness or Harness(self.paths)
        self.link = link or BridgeLink()
        self.home = home or Home()
        self.clock = clock
        self.sleep = sleep
        self.busy = Busy(self.paths.busy)
        self.owner = OwnerRecord(self.paths)
        self.controller = Controller(clock())
        self.follower = LogFollower(self.paths.log)
        self.pressed = False
        self.dirty = True
        self.next_frame = 0.0
        self.exit_requested = False
        self.notice_until: float | None = None
        self.harness_started = False

    def request_exit(self) -> None:
        """信号处理器只调这个：设退出标记，由主循环收尾，不打断正在进行的清理。"""
        self.exit_requested = True

    def _should_exit(self) -> bool:
        return self.exit_requested or bool(self.device.need_exit())

    # 启动

    def _launch_harness(self) -> None:
        """启动 Harness 并等摄像头就绪。等的时候屏幕还没打开。"""
        if self.device.is_open:
            self.device.close()
        self.follower = LogFollower(self.paths.log)
        self.harness_started = True
        self.harness.start()
        self.owner.update(log_inode=self.harness.log_inode, **self.harness.record())
        deadline = self.clock() + CAMERA_WAIT
        while self.clock() < deadline and not self._should_exit():
            lines = self.follower.lines()
            self._apply(lines)
            if any(marker in line for line in lines for marker in CAMERA_MARKERS):
                break
            if self.controller.voice.link in {"ready", "failed", "closed"}:
                break
            if self.harness.exited() is not None:
                break
            self.sleep(0.1)
        self.device.open()
        self.dirty = True

    def _apply(self, lines: list[str]) -> None:
        from .logs import parse_line

        now = self.clock()
        for line in lines:
            event = parse_line(line)
            if event is None:
                continue
            self.controller.voice.apply(event, now)
            if event.kind == "tool_done":
                # 语音动作之后马上刷新屏幕上的步骤。
                self.link.refresh()
            self.dirty = True

    # 循环

    def frame(self) -> None:
        now = self.clock()
        controller = self.controller
        self._apply(self.follower.lines())
        code = self.harness.exited()
        if code is not None and controller.harness_exit is None:
            controller.harness_exited(code, self.harness.clean)
            if not self.harness.clean:
                # 记下没收干净的进程：本应用之后被强杀时，下次启动的恢复会接手。
                self.owner.update(**self.harness.record())
            self.dirty = True
        while not self.link.results.empty():
            op, result = self.link.results.get_nowait()
            controller.touch_result(op, result, now)
            self.dirty = True
        status, fetched, failed = self.link.snapshot()
        if status is not controller.status or failed != controller.bridge_failed_since:
            controller.update_status(status, fetched, failed)
            self.dirty = True
        x, y, down = self.device.read_touch()
        tap = down and not self.pressed
        self.pressed = down
        if tap:
            self._tap(x, y, now)
        if self.dirty or now >= self.next_frame:
            canvas = self.device.canvas()
            page = controller.page(now)
            controller.show(page, draw(canvas, page))
            self.device.show(canvas)
            self.dirty = False
            self.next_frame = now + FRAME

    def _tap(self, x: int, y: int, now: float) -> None:
        action = self.controller.tap(x, y, now)
        self.dirty = True
        if action is None:
            return
        if action[0] == "touch":
            self.link.touch(action[1], action[2], action[3])
        elif action[0] == "restart":
            self._restart()

    def _restart(self) -> None:
        """重启前和第一次打开一样重新检查：别的 Harness、绑定、配置，以及 busy 仍是自己的。"""
        if not self.harness.stop():
            self.owner.update(**self.harness.record())
            self.controller.harness_exited(self.controller.harness_exit or 0, False)
            self.dirty = True
            return
        try:
            preflight(self.paths)
            if not self.busy.owned():
                raise Notice("设备正忙", "另一个应用正在使用摄像头或麦克风，请先退出它。")
        except Notice as notice:
            # 不启动，显示原因后退出；别人的进程和标记不动。
            self.controller.notice = (notice.title, notice.detail)
            self.notice_until = self.clock() + NOTICE_SECONDS
            self.dirty = True
            return
        self.controller.harness_restarted()
        self._launch_harness()

    def run(self) -> None:
        try:
            try:
                recover(self.paths, self.harness.term_wait, self.harness.GONE_WAIT)
                preflight(self.paths)
                self._claim()
                # 启动 Harness 之前先脱离首页服务，否则 Harness 杀首页时 systemd 会把本应用一起清掉。
                self.home.leave_launcher()
            except Notice as notice:
                self._notice(notice)
                return
            self._launch_harness()
            self.link.start()
            while not self._should_exit() and not self.controller.stop:
                self.frame()
                if self.notice_until is not None and self.clock() >= self.notice_until:
                    break
                self.sleep(TICK)
        finally:
            self._shutdown()

    def _claim(self) -> None:
        """先写运行记录，再占 busy：被强杀在两步之间也能核实。占不到就删掉自己的记录。"""
        self.owner.write(self.busy.pid)
        try:
            self.busy.claim()
        except Notice:
            self.owner.remove()
            raise
        if self.busy.skipped:
            self.owner.update(busy=None)

    def _shutdown(self) -> None:
        """收尾。每一项各自执行，前一项出错不影响后面。

        先停 Harness、关屏幕和触摸、删这次的日志（这时仍持有 busy，别的实例起不来）；
        Harness 和它留下的进程都收干净了，才核对归属并归还 busy、删运行记录。
        没收干净（或停的时候出错）就留着 busy 和记录，屏幕上已经如实提示，下次启动的恢复接手。
        """
        errors: list[Exception] = []

        def attempt(step) -> bool:  # noqa: ANN001
            try:
                step()
                return True
            except Exception as exc:
                errors.append(exc)
                return False

        attempt(self.link.stop)
        clean = [False]
        attempt(lambda: clean.__setitem__(0, self.harness.stop()))
        attempt(self.device.close)
        if self.harness_started:
            attempt(lambda: remove_log(self.paths.log, self.harness.log_inode))
        if clean[0]:
            attempt(self.busy.release)
            attempt(self.owner.remove)
        else:
            attempt(lambda: self.owner.update(**self.harness.record()))
        # 最后把首页拉回来（本次杀过它，或它不在运行）。后台执行，不等。
        attempt(self.home.restore)
        if errors:
            raise errors[0]

    def _notice(self, notice: Notice) -> None:
        """开不了：显示原因，点退出或一分钟后自己退出。不启动 Harness。"""
        self.controller.notice = (notice.title, notice.detail)
        self.device.open()
        until = self.clock() + NOTICE_SECONDS
        while not self._should_exit() and not self.controller.stop and self.clock() < until:
            self.frame()
            self.sleep(TICK)
