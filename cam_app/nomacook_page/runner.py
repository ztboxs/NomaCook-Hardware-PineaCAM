"""应用主循环。屏幕、Harness 和 Bridge 都从外面传入，电脑上可以用假的替换。

先启动摄像头进程，等第一张画面到了再打开屏幕和触摸（Harness 的旧版源码记录过屏幕先占用时摄像头
初始化失败）。摄像头之后一直开着；语音（无界面 Harness）只在做菜进行中或暂停时运行，从摄像头进程拿画面，
启动和停止都不动摄像头和屏幕。
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
from dataclasses import replace
from typing import Any, Callable

from . import preview, tape
from .bridge import BridgeLink
from .controller import Controller
from .harness import BUSY_NOTICE, FEEDER, Busy, Camera, Harness, Notice, Paths, camera_args, digest, preflight
from .logs import LogFollower, remove_log
from .home import Home
from .owner import OwnerRecord, hold_lock, recover
from .recording import Recording
from .screens import CARDS, Button, Page, draw
from .settings import Settings
from .speaker import Speaker
from .viewing import Viewing

FRAME = 0.5  # 至少每 0.5 秒看一次界面内容变没变，变了才重画；倒计时和闪烁另按 next_change 准时看
TICK = 0.03
CAMERA_WAIT = 12.0
# 这么久没有新画面，就不再报「能开始」。
CAMERA_FRESH = 3.0
NOTICE_SECONDS = 60.0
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
        camera: Camera | None = None,
        speaker: Speaker | None = None,
        recording: Recording | None = None,
        viewing: Viewing | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.device = device
        self.paths = paths or Paths()
        self.harness = harness or Harness(self.paths)
        self.camera = camera or Camera(self.paths)
        self.speaker = speaker or Speaker()
        self.recording = recording or Recording(self.paths)
        self.viewing = viewing or Viewing(self.paths)
        self.link = link or BridgeLink()
        self.home = home or Home()
        self.clock = clock
        self.sleep = sleep
        self.busy = Busy(self.paths.busy)
        self.owner = OwnerRecord(self.paths)
        self.controller = Controller(clock())
        self.feeder = digest(FEEDER)  # 打开时的那一份，见 _start_voice
        self.settings = Settings(self.paths.settings, self.paths.config)
        self.controller.levels = dict(self.settings.levels)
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
        self.camera_down = False  # 摄像头进程自己停了
        self.camera_refitted = False  # 已经按 Harness 要的参数重开过一次
        self.lock: int | None = None

    def request_exit(self) -> None:
        """信号处理器只调这个：设退出标记，由主循环收尾，不打断正在进行的清理。"""
        self.exit_requested = True

    def _should_exit(self) -> bool:
        return self.exit_requested or bool(self.device.need_exit())

    # 启动

    def _open_camera(self) -> None:
        """先摄像头后屏幕：启动摄像头进程，等第一张画面，再开屏。只在打开时、摄像头停了以后要启动语音时、
        和 Harness 要别的画面参数时走这里。"""
        if self.device.is_open:
            self.device.close()
        self.link.ready = False
        if self.camera.stop():
            preview.remove(self.paths.preview)
            self.preview = preview.Reader(self.paths.preview)
            self.camera_down = False
            self.camera.start(self.settings.camera or camera_args(self.paths.config))
            self._record()
            deadline = self.clock() + CAMERA_WAIT
            while self.clock() < deadline and not self._should_exit():
                self.preview.poll(self.clock())
                if self.preview.frame is not None or self.camera.exited() is not None:
                    break  # 停了的话由 _check_camera 处理
                self.sleep(0.05)
        else:
            self._camera_lost("上一个摄像头进程没退出")
        self._record()
        if self._should_exit() and self.controller.harness_clean:
            self.request_exit()  # 等摄像头时就要求退出了：不开屏，直接收尾
            return
        if not self._open_screen():
            self.request_exit()  # 屏幕打不开：照常收尾退出
        self.dirty = True

    def _camera_lost(self, why: str) -> None:
        self.camera_down = True
        self._record()
        self._report("摄像头停了", f"{why}。语音照常，下次启动语音时再试一次")

    def _check_camera(self) -> None:
        code = self.camera.exited()
        if self.camera.changed:
            self._record()
        if code is None or self.camera_down:
            return
        args = self.camera.wanted()
        if args is None or self.camera_refitted:
            self._camera_lost(f"退出码 {code}")
            return
        # Harness 要的画面参数和猜的不一样：按它的重开，记住，以后打开就是对的。
        self.camera_refitted = True
        self.settings.camera = args
        self._save_settings()
        self._open_camera()

    def _save_settings(self) -> bool:
        try:
            self.settings.save()
            return True
        except OSError as exc:
            self._report("设置没有保存", type(exc).__name__)
            return False

    # 语音

    def _start_voice(self) -> None:
        """启动 Harness。每次都和刚打开时一样重新检查：别的 Harness、绑定、配置，以及 busy 仍是自己的。"""
        if self._should_exit():
            self.request_exit()  # 重启前的检查要几秒，这期间可能已经要求退出：不再启动
            return
        try:
            preflight(self.paths)
            if not self.busy.owned():
                raise Notice(*BUSY_NOTICE)
            if not self.feeder or digest(FEEDER) != self.feeder:
                # 运行中页面文件被换掉了：旧版 feeder 会自己再开一次摄像头，严重时整机重启。
                raise Notice("NomaCook 已经换了版本", "请退出再打开。")
        except Notice as notice:
            # 不启动，显示原因后退出；别人的进程和标记不动。
            self.controller.notice = (notice.title, notice.detail)
            self.notice_until = self.clock() + NOTICE_SECONDS
            self.dirty = True
            return
        self.speaker.stop()  # 喇叭独占：试听的那一声先放开
        self.viewing.ask()  # 手机预览到这里为止。不等它：语音启动不能变慢
        if self.camera_down:
            self._open_camera()
            if self.exit_requested:
                return
        try:
            self.settings.apply()
        except (OSError, ValueError) as exc:
            self._report("音量和麦克风没有写进语音配置", type(exc).__name__)
            self.controller.say("设置没写进去，这次还是原来的音量", self.clock())
        self.follower = LogFollower(self.paths.log)
        self.harness_started = True
        self.controller.voice_started()
        self.harness.start()
        self._record(log_inode=self.harness.log_inode)
        self.dirty = True

    def _run_voice(self, now: float) -> None:
        """做菜进行中或暂停时运行语音，结束后停掉。停的时候不等，画屏和触摸照常。"""
        controller = self.controller
        if not controller.voice_on:
            if controller.voice_wanted() and controller.notice is None:
                self._start_voice()
            return
        if not controller.harness_clean:
            return  # 没收干净：屏幕上已经如实提示，只能退出
        if self.harness.stopping:
            if not self.harness.settled():
                return
        elif controller.cooking() and not controller.ending() and not controller.switched():
            return
        elif controller.harness_exit is None:
            if controller.switched() or controller.may_stop(now):  # 换了一单：旧对话马上收掉，不等它说完
                self.harness.ask()
            return
        # 让它停的已经停了（或该强制了），或者它在做菜结束后自己退出了。
        if self.harness.stop():
            controller.voice_stopped()
        else:
            controller.harness_exited(controller.harness_exit or 0, False)
        self._record()
        self.dirty = True

    def _check_harness(self) -> int | None:
        """看 Harness 退出没有。退出了就告诉 controller，并把没收干净的进程写进运行记录。"""
        code = self.harness.exited()
        if self.harness.changed:
            self._record()
        if code is not None and self.controller.harness_exit is None:
            self.controller.harness_exited(code, self.harness.clean)
            # 记下没收干净的进程：本应用之后被强杀时，下次启动的恢复按记录核实。
            self._record()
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

    def _record(self, **values) -> None:  # noqa: ANN003
        """把 Harness、摄像头进程、录制进程、手机预览进程和跟踪到的进程写进运行记录，下次启动时用来核实归属。"""
        self.harness.changed = self.camera.changed = self.recording.changed = self.viewing.changed = False
        procs: list = []
        for name, child in (("harness", self.harness), ("camera", self.camera),
                            ("recorder", self.recording.child), ("viewer", self.viewing.child)):  # fmt: skip
            values[name], helpers = child.record()
            procs += helpers
        self.owner.update(**values, procs=procs)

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
        self._check_camera()
        while not self.link.results.empty():
            op, result = self.link.results.get_nowait()
            controller.touch_result(op, result, now)
            self.dirty = True
        status, fetched, failed = self.link.snapshot()
        if status is not controller.status or failed != controller.bridge_failed_since:
            controller.update_status(status, fetched, failed)
            self.dirty = True
        self._run_voice(now)
        self.link.ready = self._ready()
        if self.speaker.failed():
            controller.say("没放出声音，喇叭可能被占着，等一会儿再试", now)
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
        self._check_recording()
        self._check_viewing()
        if not self.dirty and controller.auto_restart_due(now) and not self._should_exit():
            self._restart(auto=True)  # 「正在自动重启」已经上屏

    def _check_recording(self) -> None:
        """录屏开关。没写运行记录（只显示提示就退出）时不管它：不起没有记录的进程。

        录屏引起的写入失败（录像和运行记录在同一张卡上，会一起写满）只影响录屏。"""
        recording = self.recording
        if self.owner.data is None:
            return
        recording.poll()
        self._record_extra(recording)
        if recording.waiting and self.drawn is not None and self.still is not None:
            recording.ui(self.still[1], self.controller.picture)  # 现在屏幕上的这一页
        self._report_extra("录屏", recording)

    def _check_viewing(self) -> None:
        """手机预览。和录屏一样：没写运行记录时不起进程，它的失败不影响做菜。"""
        if self.owner.data is None:
            return
        self.viewing.poll(self.link.preview)
        self._record_extra(self.viewing)
        self._report_extra("手机预览", self.viewing)

    def _record_extra(self, part: Recording | Viewing) -> None:
        if not part.changed:
            return
        others = self.harness.changed, self.camera.changed
        try:
            self._record()
        except Exception as exc:
            self.harness.changed, self.camera.changed = others  # 它们的变化还没写进去，照旧由它们自己写
            part.not_recorded(type(exc).__name__)

    def _report_extra(self, title: str, part: Recording | Viewing) -> None:
        if part.problem:
            with contextlib.suppress(OSError, ValueError):  # 日志也可能在写满的卡上
                self._report(title, part.problem)
            part.problem = ""

    def _ready(self) -> bool:
        """现在在手机上点开始，能不能看、能不能说。"""
        controller = self.controller
        blocked = controller.notice is not None or controller.harness_exit is not None
        filming = self.camera.alive and not self.camera_down and self.preview.recent(self.clock(), CAMERA_FRESH)
        return filming and not blocked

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
        self.recording.ui(canvas, self.controller.picture)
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
        elif action[0] == "level":
            self._set_level(action[1], now)

    def _set_level(self, name: str, now: float) -> None:
        """马上存下来；音量再放一声听听。"""
        if self.settings.levels != self.controller.levels:
            self.settings.levels = dict(self.controller.levels)
            if not self._save_settings():
                self.controller.say("没存下来，这次有效，下次打开还是原来的", now)
        if name != "volume":
            return
        if self.controller.voice_on:
            self.controller.say("语音正在关，等几秒再试听", now)
        elif not self.speaker.play(self.settings.levels["volume"]):
            self.controller.say("放不出声音，请重启板子再试", now)

    def _restart(self, auto: bool = False) -> None:
        """auto：Harness 意外退出后的那一次自动重启，检查和手动的完全一样，只是分开计数。"""
        if not self.harness.stop():
            self._record()
            self.controller.harness_exited(self.controller.harness_exit or 0, False)
            self.dirty = True
            return
        self._start_voice()
        if self.controller.notice is None and not self.exit_requested:
            self.controller.harness_restarted(auto)

    def run(self) -> None:
        try:
            try:
                # 整段启动在运行锁内：两个实例不会交错。锁一直持有到退出。
                self.lock = hold_lock(self.paths.lock)
                # 上次被强杀的摄像头进程留下的取景画面（只放内存，文件名是自己的）：先删，
                # 恢复核实不了、提示「请重启」时也不留在内存里。
                preview.remove(self.paths.preview)
                tape.close(self.paths.record_room)
                tape.close(self.paths.view_room)
                recover(self.paths, self.harness.term_wait, self.harness.GONE_WAIT)
                preflight(self.paths)
                self._claim()
                # 启动摄像头和 Harness 之前先脱离首页服务，否则 Harness 杀首页时 systemd 会把本应用一起清掉。
                self.home.leave_launcher()
            except Notice as notice:
                if notice.occupied:
                    # 别的应用占着设备，屏幕可能也在它手里：不开屏，只记一行（last_run.log 能看到）。
                    self._report(notice.title, notice.detail)
                else:
                    self._notice(notice)
                return
            self.link.start()  # 等摄像头的时候就开始读：打开时已经在做菜，语音马上能启动
            self._open_camera()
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

        正常退出先推一帧纯黑并关屏幕和触摸，再停 Harness 和摄像头进程、删这次的日志（这时仍持有 busy，别的实例起不来）；
        它们和留下的进程都收干净了，才核对归属并归还 busy、删运行记录。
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
        attempt(self.recording.ask)  # 先说一声，停别的时候它就在写结尾
        attempt(self.viewing.ask)
        attempt(self.link.stop)
        attempt(self.speaker.stop)
        clean: list[bool] = []
        for child in (self.harness, self.camera, self.recording, self.viewing):
            attempt(lambda child=child: clean.append(child.stop()))
        attempt(self.device.close)
        if self.harness_started:
            attempt(lambda: remove_log(self.paths.log, self.harness.log_inode))
        if self.camera.args:
            # 摄像头进程被强杀时来不及删自己的取景画面和 socket，这里补删。
            attempt(lambda: preview.remove(self.paths.preview))
            attempt(lambda: preview.remove(self.paths.camera_door))
        released = [False]
        if clean == [True] * 4:
            attempt(lambda: released.__setitem__(0, self.busy.release()))
        if released[0]:
            attempt(self.owner.remove)
        else:
            # 没收干净或 busy 没删掉：留着记录（只有本实例写过才会更新），下次启动按它核实。
            attempt(self._record)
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
