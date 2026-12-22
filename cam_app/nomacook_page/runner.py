"""应用主循环。屏幕、Harness 和 Bridge 都从外面传入，电脑上可以用假的替换。

顺序按真机验证过的组合：先启动无界面 Harness，等它接上摄像头或会话就绪，再打开屏幕和触摸
（Harness 的旧版源码记录过屏幕先占用时摄像头初始化失败）。
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import replace
from typing import Any, Callable

from . import preview
from .bridge import BridgeLink
from .controller import Controller
from .harness import BUSY_NOTICE, Busy, Harness, Notice, Paths, preflight
from .logs import LogFollower, remove_log
from .home import Home
from .owner import OwnerRecord, hold_lock, recover
from .screens import CARDS, Button, Page, draw

FRAME = 0.5  # 至少每 0.5 秒看一次界面内容变没变，变了才重画；倒计时和闪烁另按 next_change 准时看
TICK = 0.03
CAMERA_WAIT = 12.0
NOTICE_SECONDS = 60.0
CAMERA_MARKERS = ("feeder_camera", "摄像头")
BLACK = (0, 0, 0)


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
        # 取景画面：feeder 写进内存文件，有新画面就推到屏幕底层，界面层盖在上面。
        self.preview = preview.Reader(self.paths.preview)
        self.pressed = False
        self.dirty = True
        self.next_frame = 0.0
        self.drawn: Page | None = None  # 屏幕上现在是哪一页；内容没变就不画也不推
        # 画好的那张：(除倒计时和闪烁以外的内容, 画布, 按钮)。只有它们变时，在这张上只重画那张卡。
        self.still: tuple[Page, Any, list[Button]] | None = None
        self.panes: tuple = ()  # 屏幕上的磨砂玻璃：推取景画面时把这几块模糊掉
        self.exit_requested = False
        self.unclean_shown = False  # 「后台还有语音程序没退出」的提示是否已经上过屏
        self.notice_until: float | None = None
        self.harness_started = False
        self.lock: int | None = None

    def request_exit(self) -> None:
        """信号处理器只调这个：设退出标记，由主循环收尾，不打断正在进行的清理。"""
        self.exit_requested = True

    def _should_exit(self) -> bool:
        return self.exit_requested or bool(self.device.need_exit())

    # 启动

    def _launch_harness(self) -> None:
        """启动 Harness 并等摄像头就绪。等的时候屏幕还没打开。"""
        if self._should_exit():
            self.request_exit()  # 重启前的检查要几秒，这期间可能已经要求退出：不再启动
            return
        if self.device.is_open:
            self.device.close()
        self.follower = LogFollower(self.paths.log)
        self.harness_started = True
        self.harness.start()
        self._record_harness(log_inode=self.harness.log_inode)
        deadline = self.clock() + CAMERA_WAIT
        while self.clock() < deadline and not self._should_exit():
            lines = self.follower.lines()
            self._apply(lines)
            if any(marker in line for line in lines for marker in CAMERA_MARKERS):
                break
            if self.controller.voice.link in {"ready", "failed", "closed"}:
                break
            if self._check_harness() is not None:
                break  # 立刻记下退出和有没有收干净：还没画过一帧就要退出时，收尾照样能提示
            self.sleep(0.1)
        if self._should_exit() and self.controller.harness_clean:
            self.request_exit()  # 等摄像头时就要求退出了：不开屏，直接收尾
            return
        if not self._open_screen():
            self.request_exit()  # 屏幕打不开：照常收尾退出
        self.dirty = True

    def _check_harness(self) -> int | None:
        """看 Harness 退出没有。退出了就告诉 controller，并把没收干净的进程写进运行记录。"""
        code = self.harness.exited()
        if self.harness.changed:
            self._record_harness()
        if code is not None and self.controller.harness_exit is None:
            self.controller.harness_exited(code, self.harness.clean)
            # 记下没收干净的进程：本应用之后被强杀时，下次启动的恢复按记录核实。
            self._record_harness()
            self.dirty = True
        return code

    def _open_screen(self) -> bool:
        """打开屏幕和触摸。失败（例如显示被别的程序占着）时记一行，不以未处理异常退出。"""
        self.controller.picture = False  # 刚打开时底层是深色底
        self.drawn = self.still = None
        self.controller.buttons = []
        try:
            self.device.open()
            return True
        except Exception as exc:
            self._report("屏幕打不开", type(exc).__name__)
            return False

    @staticmethod
    def _report(title: str, detail: str) -> None:
        print(f"NomaCook：{title}。{detail}", file=sys.stderr, flush=True)

    def _record_harness(self, **values) -> None:  # noqa: ANN003
        """把 Harness 和跟踪到的进程写进运行记录，下次启动时用来核实归属。"""
        self.harness.changed = False
        self.owner.update(**values, **self.harness.record())

    def _apply(self, lines: list[str]) -> None:
        from .logs import parse_line

        now, wall = self.clock(), time.time()
        voice = self.controller.voice
        for line in lines:
            event = parse_line(line)
            if event is None:
                continue
            if event.kind == "skipped":
                self._report("有工具没有加载", event.text)  # 只进 last_run.log，不弹给用户
                continue
            voice.apply(event, now, wall)
            if event.kind in {"dl", "flush"}:
                continue  # 语音块每秒几十行：不为它马上重画，「在说」的小签等下一次定时检查（最多半秒）
            if event.kind == "tool_done":
                # 语音动作之后马上刷新屏幕上的步骤。
                self.link.refresh()
            self.dirty = True

    # 循环

    def frame(self) -> None:
        now = self.clock()
        controller = self.controller
        self._apply(self.follower.lines())
        self._check_harness()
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
        if self.controller.stop or self.exit_requested:
            return  # 要退出了：这一帧起不再画任何东西（照开源拍学机，点退出后 UI 立刻停）
        if self.preview.poll(now):
            # 新画面，或超过 1 秒没有新画面（退回深色底）。界面层不用跟着重画。
            self._show_picture()
        if self.dirty or now >= self.next_frame:
            self._draw(now)
        if not self.dirty and controller.auto_restart_due(now) and not self._should_exit():
            self._restart(auto=True)  # 「正在自动重启」已经上屏

    def _show_picture(self) -> None:
        """推取景画面。画面有没有真的上屏变了就重画界面：没有画面时要明说。"""
        frame = self.preview.frame
        picture = self.device.show_base(frame, panes=self.panes) is not False and frame is not None
        if picture != self.controller.picture:
            self.controller.picture = picture
            self.dirty = True
        if self.device.single:
            self.drawn = self.still = None  # 画面在界面图里：到下一次定时连界面一起重画

    def _draw(self, now: float, exiting: bool = False) -> None:
        page = self.controller.page(now)
        if page == self.drawn and not exiting:
            self.controller.show(page, self.controller.buttons)  # 屏幕没变，点按仍按最新状态提交
            self.dirty = False
            self.next_frame = min(now + FRAME, self.controller.next_change(now))
            return
        still = replace(page, timer="", flash=False)
        if self.still is not None and self.still[0] == still:
            _, canvas, buttons = self.still
            if page.screen in CARDS and not page.collapsed:
                CARDS[page.screen](canvas, page)
        else:
            canvas = self.device.canvas()
            if canvas.picture is not None:
                self.controller.picture = canvas.picture  # 单层：以这一帧实际并进来没有为准
                page = self.controller.page(now)
                still = replace(page, timer="", flash=False)
            buttons = draw(canvas, page)
            self.still = still, canvas, buttons
        if not exiting and (self.controller.stop or self.exit_requested):
            return  # 画的途中收到退出信号：这一帧已失效，不上屏
        if self.device.show(canvas) is False:
            # 屏幕上还是原来那页：下一帧马上重画，画成之前只能收起和退出，不提交步骤。
            self.drawn = self.still = None
            self.controller.buttons = [b for b in self.controller.buttons or buttons if b.name in {"fold", "exit"}]
            return
        self.controller.show(page, buttons)
        self.drawn = page
        if canvas.panes != self.panes:
            self.panes = canvas.panes
            if self.preview.frame is not None and not self.device.single and not exiting:
                self._show_picture()  # 玻璃的位置变了：马上按新位置模糊，不等下一张画面
        if not self.controller.harness_clean:
            self.unclean_shown = True
        self.dirty = False
        self.next_frame = min(now + FRAME, self.controller.next_change(now))

    def _tap(self, x: int, y: int, now: float) -> None:
        action = self.controller.tap(x, y, now)
        self.dirty = True
        if action is None:
            return
        if action[0] == "touch":
            self.link.touch(action[1], action[2], action[3])
        elif action[0] == "restart":
            self._restart()

    def _restart(self, auto: bool = False) -> None:
        """重启前和第一次打开一样重新检查：别的 Harness、绑定、配置，以及 busy 仍是自己的。

        auto：Harness 意外退出后的那一次自动重启，检查和手动的完全一样，只是分开计数。
        """
        if not self.harness.stop():
            self._record_harness()
            self.controller.harness_exited(self.controller.harness_exit or 0, False)
            self.dirty = True
            return
        try:
            preflight(self.paths)
            if not self.busy.owned():
                raise Notice(*BUSY_NOTICE)
        except Notice as notice:
            # 不启动，显示原因后退出；别人的进程和标记不动。
            self.controller.notice = (notice.title, notice.detail)
            self.notice_until = self.clock() + NOTICE_SECONDS
            self.dirty = True
            return
        self.controller.harness_restarted(auto)
        self._launch_harness()

    def run(self) -> None:
        try:
            try:
                # 整段启动在运行锁内：两个实例不会交错。锁一直持有到退出。
                self.lock = hold_lock(self.paths.lock)
                # 上次被强杀的 feeder 留下的取景画面（只放内存，文件名是自己的）：先删，
                # 恢复核实不了、提示「请重启」时也不留在内存里。
                preview.remove(self.paths.preview)
                recover(self.paths, self.harness.term_wait, self.harness.GONE_WAIT)
                preflight(self.paths)
                self._claim()
                # 启动 Harness 之前先脱离首页服务，否则 Harness 杀首页时 systemd 会把本应用一起清掉。
                self.home.leave_launcher()
            except Notice as notice:
                if notice.occupied:
                    # 别的应用占着设备，屏幕可能也在它手里：不开屏，只记一行（last_run.log 能看到）。
                    self._report(notice.title, notice.detail)
                else:
                    self._notice(notice)
                return
            self._launch_harness()
            if not self.exit_requested:  # 屏幕打不开或已收到退出信号：直接收尾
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

        正常退出先推一帧纯黑并关屏幕和触摸，再停 Harness、删这次的日志（这时仍持有 busy，别的实例起不来）；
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

        # 正常退出：第一件事是推一帧纯黑、关屏幕和触摸，再去停 Harness，收尾期间不再画任何东西。
        # Harness 留下的进程没收干净时，屏幕上的如实提示要留到收尾结束，不先黑屏关屏。
        if self.device.is_open and self.harness.clean and self.controller.harness_clean:
            attempt(self._blank_and_close)
        elif self.device.is_open and not self.controller.harness_clean and not self.unclean_shown:
            # 刚发现没收干净、提示还没画出来就要退出：先补画一次提示，再停 Harness、关屏。
            attempt(lambda: self._draw(self.clock(), exiting=True))
        if self.device.is_open:
            # 没收干净时提示留在界面层上，底层先推黑：关界面层时不露出最后一帧画面。
            attempt(lambda: self.device.show_base(None, BLACK))
        attempt(self.link.stop)
        clean = [False]
        attempt(lambda: clean.__setitem__(0, self.harness.stop()))
        attempt(self.device.close)
        if self.harness_started:
            attempt(lambda: remove_log(self.paths.log, self.harness.log_inode))
            # feeder 被 Harness 强杀时来不及删自己的取景画面，这里补删。
            attempt(lambda: preview.remove(self.paths.preview))
        released = [False]
        if clean[0]:
            attempt(lambda: released.__setitem__(0, self.busy.release()))
        if released[0]:
            attempt(self.owner.remove)
        else:
            # 没收干净或 busy 没删掉：留着记录（只有本实例写过才会更新），下次启动按它核实。
            attempt(self._record_harness)
        if self.lock is not None:
            attempt(lambda: os.close(self.lock))
            self.lock = None
        # 最后一步：只有本实例这次杀过首页，才发后台命令，等本进程退出、放开显示后再拉起首页。
        attempt(self.home.restore)
        if errors:
            raise errors[0]

    def _blank_and_close(self) -> None:
        """底层和界面层都推一帧纯黑再关屏。MaixCAM2 的 Display.close() 只删显示通道，不关 VO 和背光，
        最后一帧可能还留在屏上；先推黑帧，留下的就是黑屏。底层也推黑：关掉界面层时不会露出取景画面。"""
        try:
            self.device.show_base(None, BLACK)
            canvas = self.device.canvas()
            canvas.fill(BLACK)
            self.device.show(canvas)
        finally:
            self.device.close()

    def _notice(self, notice: Notice) -> None:
        """开不了：显示原因，点退出或一分钟后自己退出。不启动 Harness。"""
        self.controller.notice = (notice.title, notice.detail)
        if not self._open_screen():
            self._report(notice.title, notice.detail)
            return
        until = self.clock() + NOTICE_SECONDS
        while not self._should_exit() and not self.controller.stop and self.clock() < until:
            self.frame()
            self.sleep(TICK)
