"""在电脑上把 CAM 页面渲染成 PNG，供审查布局。不需要 MaixPy。

数据走和板上相同的路径：/status 样例 + Harness 日志样例 → Controller → 绘制。
画面是示意厨房（sample_kitchen.py，Pillow 画的，不是照片）；名字带 -no-picture 的是没有取景画面时的样子。
light-counter、dark-counter、glare 三组是 CAM 说话时和计时中两屏在浅色台面、深色台面、强光下的样子，
zoom- 开头的是按钮端部和进度条端部放大 4 倍。
需要 Pillow 和思源黑体 SourceHanSansCN-Regular.otf（板上自带，电脑上用 --font 指定）。

    python scripts/render_cam_pages.py --font /path/SourceHanSansCN-Regular.otf --out docs/cam-page
"""

from __future__ import annotations

import argparse
import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))

from nomacook_page.canvas import PillowCanvas  # noqa: E402
from nomacook_page.controller import FLASH_HALF, FLASH_SECONDS, Controller  # noqa: E402
from nomacook_page.logs import parse_line  # noqa: E402
from nomacook_page.screens import draw  # noqa: E402

NOW = 1000.0

STEP = {
    "index": 2,
    "count": 5,
    "title": "炒鸡蛋并盛出",
    "instructions": ["把鸡蛋炒成块后盛入备用盘。"],
    "completion_prompt": "鸡蛋凝固成块就可以盛出。",
    "awaiting_confirmation": True,
}
SESSION = {
    "state": "in_progress",
    "backend_status": "cooking",
    "dish_name": "番茄炒蛋",
    "dish_id": "tomato_egg",
    "step": STEP,
    "timer": None,
    "buttons": ["previous", "pause", "confirm"],
    "view_ref": "view-sample",
}
STATUS = {
    "ok": True,
    "version": "0.5.0",
    "backend_reachable": True,
    "refresh_age_seconds": 0.4,
    "active": True,
    "session": SESSION,
    "ended": None,
}
READY = [
    "10:00:01 INFO o5.session: 连接 wss://example.invalid/v1/realtime（mode=omni, protocol=5）",
    "10:00:03 INFO o5.session: session.created: id=sample",
    "10:00:03 INFO o5.session: state -> Ready (会话就绪)",
]


FAILED = "这次确认步骤没有提交，做菜状态已经变了。我已重新读取，现在是第3步。"


def _seconds(line: str) -> int:
    hours, minutes, seconds = (int(part) for part in line.split()[0].split(":"))
    return hours * 3600 + minutes * 60 + seconds


def status(**changes: object) -> dict:
    value = copy.deepcopy(STATUS)
    session = value["session"]
    for key, item in changes.items():
        if key == "step":
            session["step"].update(item)  # type: ignore[arg-type]
        elif key in session:
            session[key] = item
        else:
            value[key] = item
    return value


def controller(value: dict | None, log: list[str] = READY, **extra: object) -> Controller:
    c = Controller(NOW - 60)
    # 日志里每行相隔的秒数按行首时间算，最后一行在 NOW - 0.5 读到。
    stamps = [_seconds(line) for line in log]
    for line, stamp in zip(log, stamps):
        event = parse_line(line)
        if event is not None:
            c.voice.apply(event, NOW - 0.5 - (stamps[-1] - stamp))
    c.fresh = True  # 这次打开后已经成功读到过
    c.update_status(value, NOW, None)
    c.picture = True
    for key, item in extra.items():
        setattr(c, key, item)
    c.voice_on = c.cooking()  # 语音只在做菜时运行
    return c


def after_cooking(value: dict) -> Controller:
    """做完屏：这次打开见过它在做。"""
    c = controller(status())
    c.update_status(value, NOW, None)
    return c


def opened(c: Controller, **levels: int) -> Controller:
    """打开了设置，调到这些值。"""
    c.settings = True
    c.levels |= levels
    return c


def collapse(c: Controller) -> Controller:
    c.collapsed = True
    return c


def settled(c: Controller) -> Controller:
    """时间到屏闪过之后静止的样子。"""
    return shown_for(c, FLASH_SECONDS)


def shown_for(c: Controller, seconds: float) -> Controller:
    """时间到屏已经弹出这么久。"""
    c.page(NOW - seconds)
    return c


def samples() -> dict[str, Controller]:
    timer = {"status": "scheduled", "remaining_seconds": 150, "elapsed": False, "for_current_step": True}
    elapsed = {**timer, "remaining_seconds": 0, "elapsed": True}
    waiting = status(state="not_started", buttons=[], backend_status="ready")
    third = {"index": 3, "title": "炒番茄", "instructions": ["番茄下锅，中火炒到变软、出汁。"], "completion_prompt": "看看番茄软了没有。"}
    # 预装 Harness 的日志顺序：播放通道就绪（开始出声）→ 一句话收齐后才写口播回合。
    playback = ["10:00:05 INFO o5.audio_io: 播放通道就绪: 24000 Hz"]
    speaking = READY + playback + ["10:00:09 INFO o5.main: [口播回合] 好的，鸡蛋已经盛出来了，放在旁边备用。下一步是炒番茄，先把番茄切成小块。"]
    long_turn = READY + playback + [
        "10:00:09 INFO o5.main: [口播回合] 好的，鸡蛋已经盛出来了，放在旁边的盘子里备用。下一步是炒番茄，"
        "先把两个番茄切成小块，锅里留一点底油，中火把番茄炒到出汁，再把鸡蛋倒回去一起翻炒，最后加一小勺盐和一点点糖。"
    ]
    return {
        "1-placement": controller(waiting),
        "1-placement-collapsed": collapse(controller(waiting)),
        "1-placement-no-picture": controller(waiting, picture=False),
        "2-main": controller(status()),
        "2-main-speaking": controller(status(), speaking),
        "2-main-speaking-long": controller(status(), long_turn),
        "2-main-first-step": controller(status(buttons=["pause", "confirm"], step={"index": 1, "title": "准备食材", "instructions": ["鸡蛋打散，番茄切块。"]})),
        "2-main-submitting": controller(status(), pending="confirm", pending_since=NOW),
        "2-main-no-picture": controller(status(), speaking, picture=False),
        "2-main-collapsed-no-picture": collapse(controller(status(), picture=False)),
        "2-main-collapsed": collapse(controller(status(), speaking)),
        "2-main-paused": controller(status(state="paused", buttons=["resume"], backend_status="paused")),
        "2-main-touch-failed": controller(
            status(),
            toast=(FAILED, False, NOW + 5),
        ),
        "3-timer": controller(status(timer=timer, step=third)),
        "3-timer-paused": controller(
            status(timer={**timer, "remaining_seconds": 80}, step=third, state="paused", buttons=["resume"], backend_status="paused")
        ),
        "3-timer-touch-failed": controller(status(timer=timer, step=third), toast=(FAILED, False, NOW + 5)),
        "3-timer-exit-asked": controller(status(timer=timer, step=third), toast=("再点一次“退出”就关闭 NomaCook", False, NOW + 3)),
        "3-timer-no-picture": controller(status(timer=timer, step=third), picture=False),
        "3-timer-over-an-hour": controller(status(timer={**timer, "remaining_seconds": 4500}, step=third)),
        "4-timeup": settled(controller(status(timer=elapsed, step=third))),
        "4-timeup-flash": shown_for(controller(status(timer=elapsed, step=third)), FLASH_HALF),
        "4-timeup-paused": settled(controller(
            status(timer=elapsed, step=third, state="paused", buttons=["resume"], backend_status="paused")
        )),
        "4-timeup-offline": settled(controller(
            status(timer=elapsed, step=third, backend_reachable=False, refresh_age_seconds=12)
        )),
        "4-timeup-offline-exit-asked": settled(controller(
            status(timer=elapsed, step=third, backend_reachable=False, refresh_age_seconds=12),
            toast=("再点一次“退出”就关闭 NomaCook", False, NOW + 3),
        )),
        "4-timeup-bridge-down": settled(controller(status(timer=elapsed, step=third), bridge_failed_since=NOW - 60)),
        "4-timeup-waiting-restart": settled(controller(
            status(timer=elapsed, step=third, backend_reachable=False, refresh_age_seconds=12), harness_exit=1
        )),
        "4-timeup-unclean": settled(controller(status(timer=elapsed, step=third), harness_exit=1, harness_clean=False)),
        "5-idle": controller({**STATUS, "active": False, "session": None}),
        "5-idle-settings": opened(controller({**STATUS, "active": False, "session": None})),
        "5-idle-settings-loudest": opened(
            controller({**STATUS, "active": False, "session": None}, toast=("没放出声音，喇叭可能被占着，等一会儿再试", False, NOW + 5)),
            volume=100,
        ),
        "6-done": after_cooking(
            {**STATUS, "active": False, "session": None, "ended": {"state": "completed", "stage_count": 5}}
        ),
        "6-done-stopped": after_cooking(
            {**STATUS, "active": False, "session": None, "ended": {"state": "stopped", "stage_count": 5}}
        ),
        "7-offline": controller(status(backend_reachable=False, refresh_age_seconds=12, step=third)),
        "8-notice-harness-running": controller(
            None, [], notice=("请先退出 O5 Harness", "首页的 O5 Harness 正在运行，两个不能同时开。")
        ),
        "9-harness-exited": controller(status(), harness_exit=1),
        "9-harness-exited-again": controller(status(), harness_exit=1, auto_restart_used=True),
    }


def icon(font: str, path: Path) -> None:
    from PIL import Image, ImageDraw

    del font
    size = 110
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    pen = ImageDraw.Draw(image)
    pen.rounded_rectangle((0, 0, size - 1, size - 1), radius=32, fill=(224, 122, 95, 255))
    pen.pieslice((22, 26, 88, 92), 0, 180, fill=(255, 255, 255, 255))
    pen.rounded_rectangle((18, 55, 92, 63), radius=4, fill=(255, 255, 255, 255))
    for x, top in ((40, 26), (55, 20), (70, 26)):
        pen.rounded_rectangle((x - 3, top, x + 3, top + 18), radius=3, fill=(255, 255, 255, 255))
    image.save(path, optimize=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--font", required=True, help="SourceHanSansCN-Regular.otf 的路径")
    parser.add_argument("--out", default=str(ROOT / "docs" / "cam-page"))
    parser.add_argument("--icon", help="同时生成应用图标到这个路径")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT / "scripts"))
    from sample_kitchen import kitchen

    def save(name: str, c: Controller, picture) -> PillowCanvas:  # noqa: ANN001
        canvas = PillowCanvas(args.font)
        page = c.page(NOW)
        draw(canvas, page)
        canvas.save(str(out / f"{name}.png"), picture)
        print(f"{name}.png  {page.screen}")
        return canvas

    picture = kitchen()
    pages = samples()
    for name, c in pages.items():
        save(name, c, None if name.endswith("-no-picture") else picture)
    for look in ("light-counter", "dark-counter", "glare"):
        save(f"{look}-speaking", pages["2-main-speaking"], kitchen(look))
        canvas = save(f"{look}-timer", pages["3-timer"], kitchen(look))
    whole = canvas.composite(picture)
    for name, box in {"zoom-button-ends": (150, 380, 290, 472), "zoom-progress-ends": (74, 80, 214, 120)}.items():
        part = whole.crop(box)
        part.resize((part.width * 4, part.height * 4), 0).save(out / f"{name}.png", optimize=True)
    if args.icon:
        icon(args.font, Path(args.icon))


if __name__ == "__main__":
    main()
