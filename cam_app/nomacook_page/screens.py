"""七个设计稿屏幕和两个提示屏的绘制。只依赖 canvas.Canvas，不依赖 MaixPy。

尺寸按设计稿：640×480，做菜时正文不小于 28px（次要说明 24–26px），
步骤标题 56px，按钮 96px 高。做菜、计时、时间到三屏的字幕有独立区域：30px、最多 3 行。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .canvas import Canvas, Color, mix

INK: Color = (52, 54, 77)
PAPER: Color = (251, 248, 240)
WHITE: Color = (255, 255, 255)
CORAL: Color = (224, 122, 95)
CORAL_DARK: Color = (196, 92, 74)
SAGE: Color = (129, 178, 154)
GREEN: Color = (107, 159, 122)
GREY: Color = (94, 93, 102)
LINE: Color = (228, 221, 207)
TIMEUP: Color = (216, 106, 78)
NIGHT: Color = (42, 44, 63)
FEED: Color = (74, 76, 96)
PEACH: Color = (251, 230, 214)
AMBER: Color = (233, 180, 76)
MUTED: Color = (176, 176, 186)

LEFT, RIGHT = 32, 608
BUTTON_Y, BUTTON_H = 356, 96


@dataclass
class Button:
    name: str
    x: int
    y: int
    w: int
    h: int

    def hit(self, x: int, y: int) -> bool:
        # 按钮四周多留 8px 触摸余量。
        return self.x - 8 <= x < self.x + self.w + 8 and self.y - 8 <= y < self.y + self.h + 8


@dataclass
class Line:
    """一行提示：触摸结果，或在说、在听等语音状态。"""

    text: str
    dot: Color
    kind: str = "hint"  # hint / toast


@dataclass
class Page:
    screen: str
    dish: str = ""
    index: int | None = None
    count: int | None = None
    title: str = ""
    instructions: str = ""
    prompt: str = ""
    paused: bool = False
    timer: str = ""
    line: Line | None = None
    buttons: list[str] = field(default_factory=list)
    pending: str = ""
    exit_armed: bool = False
    chips: list[tuple[str, bool]] = field(default_factory=list)
    heading: str = ""
    detail: str = ""
    variant: str = ""
    status: Line | None = None  # 语音状态（line 是触摸结果时，状态在这里）
    subtitle: str = ""
    subtitle_alpha: float = 0.0
    speaking: bool = False


LABELS = {"pause": "暂停", "resume": "继续", "confirm": "这一步好了", "restart": "重新启动语音", "exit": "退出"}


def step_text(page: Page) -> str:
    if page.index and page.count:
        return f"第 {page.index} / {page.count} 步"
    return ""


# 部件


def exit_pill(c: Canvas, page: Page, dark: bool) -> Button:
    x, y, w, h = 548, 20, 68, 44
    if page.exit_armed:
        c.round_rect(x, y, w, h, h // 2, CORAL)
        color = WHITE
    elif dark:
        bg = TIMEUP if page.screen == "timeup" else INK
        c.outline(x, y, w, h, h // 2, mix(WHITE, bg, 0.5), bg)
        color = WHITE
    else:
        c.outline(x, y, w, h, h // 2, LINE, WHITE, 2)
        color = INK
    c.center_text(x + w // 2, y + 6, "退出", color, 22)
    # 触摸区域比画出来的大，覆盖右上角。
    return Button("exit", 532, 0, 108, 80)


def header(c: Canvas, page: Page, left: str, color: Color, strong: Color) -> None:
    step = step_text(page)
    right = 532
    if step:
        c.right_text(right, 28, step, strong, 24, bold=True)
        right -= c.measure(step, 24) + 24
    c.text(LEFT, 28, c.fit(left, 24, right - LEFT), color, 24)


def progress(
    c: Canvas, y: int, done: int, count: int, on: Color, off: Color, right: int = RIGHT
) -> None:
    count = max(1, min(count, 12))
    gap = 8
    width = (right - LEFT - gap * (count - 1)) / count
    for i in range(count):
        x = round(LEFT + i * (width + gap))
        c.round_rect(x, y, round(width), 6, 3, on if i < done else off)


def dot_line(c: Canvas, line: Line, y: int, color: Color, size: int = 26, lines: int = 2) -> None:
    """圆点加一到两行文字，最后一行贴着 y 往下排。"""
    rows = c.wrap(line.text, size, RIGHT - LEFT - 26, lines)
    height = size + 8
    top = y - (len(rows) - 1) * height
    c.circle(LEFT + 7, top + size // 2 + 3, 7, line.dot)
    for i, row in enumerate(rows):
        c.text(LEFT + 26, top + i * height, row, color, size)


# 字幕区三屏同一个起点。思源黑体 30px 的字形在行顶下 9–40px：三行时第三行下沿在 y=336，
# 离按钮触摸区（按钮 y=356，热区向上多收 8px，从 348 起）还有 12px，点字幕不会点到按钮。
SUBTITLE_SIZE, SUBTITLE_GAP, SUBTITLE_LINES = 30, 40, 3
SUBTITLE_TOP = 216


def said(page: Page) -> Line | None:
    """大字区域里放什么：触摸结果优先，其次是 CAM 最近说的那句。"""
    if page.line is not None and page.line.kind == "toast":
        return page.line
    if page.subtitle:
        return Line(page.subtitle, CORAL if page.speaking else MUTED, "speech")
    return None


def subtitle_block(c: Canvas, page: Page, top: int, color: Color, bg: Color, dot: bool = True) -> None:
    """字幕：30px、最多 3 行，长句保留开头、末行截断加省略号；淡出时按不透明度和底色混合。"""
    shown = said(page)
    if shown is None:
        return
    alpha = 1.0 if shown.kind == "toast" else max(0.0, min(1.0, page.subtitle_alpha))
    rows = c.wrap(shown.text, SUBTITLE_SIZE, RIGHT - LEFT - 26, SUBTITLE_LINES)
    if dot or shown.kind == "toast":
        # 时间到的底色本身是珊瑚色，圆点改用白色才看得见。
        color_dot = WHITE if bg == TIMEUP and shown.kind != "toast" else shown.dot
        c.circle(LEFT + 7, top + SUBTITLE_SIZE // 2 + 3, 7, mix(color_dot, bg, alpha))
    for i, row in enumerate(rows):
        c.text(LEFT + 26, top + i * SUBTITLE_GAP, row, mix(color, bg, alpha), SUBTITLE_SIZE)


def centered_lines(c: Canvas, text: str, y: int, color: Color, size: int, lines: int = 2) -> None:
    rows = c.wrap(text, size, RIGHT - LEFT, lines)
    for i, row in enumerate(rows):
        c.center_text(320, y + i * (size + 8), row, color, size)


def pause_icon(c: Canvas, x: int, y: int, color: Color) -> None:
    c.round_rect(x, y, 6, 26, 3, color)
    c.round_rect(x + 13, y, 6, 26, 3, color)


def play_icon(c: Canvas, x: int, y: int, color: Color) -> None:
    for i in range(22):
        h = round(26 * (1 - i / 22))
        c.rect(x + i, y + (26 - h) // 2, 1, max(h, 1), color)


def action_button(
    c: Canvas, page: Page, name: str, x: int, w: int, style: str, bg: Color
) -> Button:
    """style: fill（实心）、outline（描边）、light（白底深字）。"""
    pending = page.pending == name
    busy = bool(page.pending) and not pending
    label = "提交中…" if pending else LABELS[name]
    h = BUTTON_H
    if style == "fill":
        fill = CORAL_DARK if pending else mix(CORAL, bg, 0.45) if busy else CORAL
        c.round_rect(x, BUTTON_Y, w, h, h // 2, fill)
        color = WHITE
    elif style == "light":
        c.round_rect(x, BUTTON_Y, w, h, h // 2, mix(WHITE, bg, 0.7 if pending else 1.0))
        color = INK
    else:
        border = mix(WHITE, bg, 0.85 if bg == TIMEUP else 0.5)
        inside = mix(WHITE, bg, 0.16) if pending else bg
        c.outline(x, BUTTON_Y, w, h, h // 2, border, inside)
        color = WHITE
    size = 32 if style != "outline" and name == "confirm" else 30
    text_w = c.measure(label, size)
    icon = name in {"pause", "resume"} and not pending
    left = x + (w - text_w - (32 if icon else 0)) // 2
    if icon:
        (pause_icon if name == "pause" else play_icon)(c, left + 2, BUTTON_Y + 35, color)
        left += 32
    c.text(left, BUTTON_Y + (h - size) // 2 - 6, label, color, size, bold=True)
    return Button(name, x, BUTTON_Y, w, h)


def cooking_buttons(c: Canvas, page: Page, bg: Color, confirm_style: str) -> list[Button]:
    if "resume" in page.buttons:
        return [action_button(c, page, "resume", LEFT, RIGHT - LEFT, "fill", bg)]
    found = []
    if "pause" in page.buttons:
        found.append(action_button(c, page, "pause", LEFT, 168, "outline", bg))
    if "confirm" in page.buttons:
        x = LEFT + 184 if found else LEFT
        found.append(action_button(c, page, "confirm", x, RIGHT - x, confirm_style, bg))
    return found


# 图标


def bell(c: Canvas, x: int, y: int, color: Color) -> None:
    """72px 铃铛：半圆顶、钟身、底边和铃舌。"""
    c.circle(x + 36, y + 30, 22, color)
    c.rect(x + 14, y + 30, 44, 20, color)
    c.round_rect(x + 6, y + 48, 60, 8, 4, color)
    c.circle(x + 36, y + 63, 6, color)


def check_badge(c: Canvas, x: int, y: int) -> None:
    c.circle(x + 44, y + 44, 44, SAGE)
    c.thick_line([(x + 24, y + 46), (x + 38, y + 60), (x + 64, y + 30)], WHITE, 3)


def stop_badge(c: Canvas, x: int, y: int) -> None:
    c.circle(x + 44, y + 44, 44, MUTED)
    c.round_rect(x + 30, y + 30, 28, 28, 4, WHITE)


def alert_badge(c: Canvas, x: int, y: int) -> None:
    c.circle(x + 40, y + 40, 40, PEACH)
    c.round_rect(x + 36, y + 18, 8, 30, 4, CORAL_DARK)
    c.circle(x + 40, y + 59, 5, CORAL_DARK)


def logo(c: Canvas, x: int, y: int) -> None:
    c.round_rect(x, y, 44, 44, 14, CORAL)
    c.circle(x + 22, y + 22, 13, WHITE)
    c.rect(x + 8, y + 9, 28, 13, CORAL)
    c.rect(x + 9, y + 21, 26, 3, WHITE)
    for sx in (16, 22, 28):
        c.round_rect(x + sx - 1, y + 9, 3, 7 if sx == 22 else 5, 1, WHITE)


# 屏幕


def draw_main(c: Canvas, page: Page) -> list[Button]:
    c.fill(INK)
    header(c, page, page.dish or "NomaCook", mix(WHITE, INK, 0.78), WHITE)
    buttons = [exit_pill(c, page, True)]
    if page.count:
        progress(c, 74, page.index or 0, page.count, CORAL, mix(WHITE, INK, 0.22))
    title = page.title or "当前没有步骤说明"
    size = 56 if c.measure(title, 56) <= RIGHT - LEFT else 44
    c.text(LEFT, 100, c.fit(title, size, RIGHT - LEFT), WHITE, size, bold=True)
    soft = mix(WHITE, INK, 0.84)
    if said(page) is not None:
        # 有字幕（或触摸结果）：步骤说明让位，留标题、语音状态一行和 3 行大字；字幕淡出后说明回来。
        if page.status is not None:
            dot_line(c, page.status, 176, mix(WHITE, INK, 0.9), 26, 1)
        # 上面一行已有在说/在听的圆点，字幕不再加点，和状态文字对齐。
        subtitle_block(c, page, SUBTITLE_TOP, WHITE, INK, dot=False)
        return buttons + cooking_buttons(c, page, INK, "fill")
    rows = c.wrap(page.instructions, 30, RIGHT - LEFT, 2)
    for i, row in enumerate(rows):
        c.text(LEFT, 184 + i * 42, row, soft, 30)
    if page.line is not None:
        dot_line(c, page.line, 304, mix(WHITE, INK, 0.9))
    return buttons + cooking_buttons(c, page, INK, "fill")


def draw_timer(c: Canvas, page: Page) -> list[Button]:
    c.fill(INK)
    left = f"{page.dish} · {page.title}" if page.dish else page.title
    header(c, page, left, mix(WHITE, INK, 0.78), WHITE)
    buttons = [exit_pill(c, page, True)]
    soft = mix(WHITE, INK, 0.84)
    c.center_text(320, 86, "已暂停" if page.paused else "计时中", soft, 26)
    if said(page) is not None:
        # 有字幕：计时数字缩小，让出 3 行大字。
        c.center_text(320, 104, page.timer, WHITE, 88, bold=True)
        subtitle_block(c, page, SUBTITLE_TOP, WHITE, INK)
    else:
        c.center_text(320, 112, page.timer, WHITE, 132, bold=True)
        c.center_text(320, 296, "时间到了这里会提醒你", soft, 26)
    return buttons + cooking_buttons(c, page, INK, "outline")


def draw_timeup(c: Canvas, page: Page) -> list[Button]:
    c.fill(TIMEUP)
    left = f"{page.dish} · {page.title}" if page.dish else page.title
    header(c, page, left, WHITE, WHITE)
    buttons = [exit_pill(c, page, True)]
    bell(c, LEFT, 114, WHITE)
    c.text(LEFT + 90, 96, "时间到", WHITE, 88, bold=True)
    if said(page) is not None:
        subtitle_block(c, page, SUBTITLE_TOP, WHITE, TIMEUP)
    else:
        prompt = page.prompt or "看看这一步好了没有。"
        c.text(LEFT, 232, c.fit(prompt, 32, RIGHT - LEFT), WHITE, 32)
        c.text(LEFT, 276, "好了就说“好了”，或点下面。", WHITE, 32)
    return buttons + cooking_buttons(c, page, TIMEUP, "light")


def draw_placement(c: Canvas, page: Page) -> list[Button]:
    c.fill(FEED)
    # 摄像头由 Harness 占用，页面拿不到画面，只画摆放范围的示意。
    c.dashed(72, 96, 496, 236, mix(WHITE, FEED, 0.85))
    centered_lines(c, "镜头画面给语音助手看，这里不显示", 198, mix(WHITE, FEED, 0.55), 22, 1)
    top = mix(INK, FEED, 0.86)
    c.rect(0, 0, 640, 76, top)
    c.text(28, 20, c.fit(page.dish or "NomaCook", 30, 300), WHITE, 30, bold=True)
    c.right_text(530, 26, "做菜还没开始", mix(WHITE, top, 0.8), 24)
    buttons = [exit_pill(c, page, True)]
    bottom = mix(INK, FEED, 0.92)
    c.rect(0, 362, 640, 118, bottom)
    c.text(28, 378, "让锅和操作台都在镜头前", WHITE, 30, bold=True)
    shown = said(page)
    if shown is not None:
        c.text(28, 426, c.fit(shown.text, 24, 584), WHITE, 24)
    else:
        c.text(28, 426, "摆好后，在手机做菜页点开始", mix(WHITE, bottom, 0.84), 24)
    return buttons


def chip(c: Canvas, x: int, y: int, label: str, ok: bool) -> int:
    w = 20 + 12 + 10 + c.measure(label, 24) + 20
    c.outline(x, y, w, 52, 26, LINE, WHITE, 2)
    c.circle(x + 26, y + 26, 6, GREEN if ok else MUTED)
    c.text(x + 42, y + 9, label, INK, 24)
    return w


def draw_idle(c: Canvas, page: Page) -> list[Button]:
    c.fill(PAPER)
    logo(c, LEFT, 32)
    c.text(LEFT + 56, 34, "NomaCook", INK, 30, bold=True)
    buttons = [exit_pill(c, page, False)]
    c.text(LEFT, 140, "在手机上选一道菜", INK, 52, bold=True)
    shown = said(page)
    if shown is not None:
        dot_line(c, shown, 256, INK, 28)
    else:
        rows = c.wrap("点“用松果 CAM 做”，这里就会开始陪你做。", 28, RIGHT - LEFT, 2)
        for i, row in enumerate(rows):
            c.text(LEFT, 222 + i * 40, row, GREY, 28)
    x = LEFT
    for label, ok in page.chips:
        x += chip(c, x, 396, label, ok) + 12
    return buttons


def draw_done(c: Canvas, page: Page) -> list[Button]:
    c.fill(PAPER)
    stopped = page.variant != "completed"
    if page.count and not stopped:
        progress(c, 39, page.count, page.count, SAGE, LINE, right=524)
    buttons = [exit_pill(c, page, False)]
    (stop_badge if stopped else check_badge)(c, LEFT, 104)
    if stopped:
        title, sub = "这次做菜已结束", "记得关火。想再做一次，在手机上重新开始。"
    else:
        title = f"{page.dish}做好了" if page.dish else "做好了"
        steps = f"{page.count} 步都完成了。" if page.count else "步骤都完成了。"
        sub = steps + "趁热吃，记得关火。"
    size = 60 if c.measure(title, 60) <= RIGHT - LEFT else 44
    c.text(LEFT, 210, c.fit(title, size, RIGHT - LEFT), INK, size, bold=True)
    rows = c.wrap(sub, 28, RIGHT - LEFT, 2)
    for i, row in enumerate(rows):
        c.text(LEFT, 300 + i * 40, row, GREY, 28)
    shown = said(page)
    if shown is not None:
        dot_line(c, shown, 420, INK, 24, 1)
    elif not stopped:
        c.text(LEFT, 420, "想记下这次的味道，在手机上打个分。", GREY, 24)
    return buttons


def draw_offline(c: Canvas, page: Page) -> list[Button]:
    c.fill(PAPER)
    step = step_text(page)
    where = f"停在{step}" if step else ""
    top = " · ".join(part for part in (page.dish, where) if part)
    if top:
        c.text(LEFT, 30, c.fit(top, 24, 500), GREY, 24)
    buttons = [exit_pill(c, page, False)]
    alert_badge(c, LEFT, 104)
    c.text(LEFT, 202, c.fit(page.heading or "网络断了", 52, RIGHT - LEFT), INK, 52, bold=True)
    detail = page.detail or "先关小火。网络恢复后会回到这一步，\n也可以在手机上继续。"
    rows = c.wrap(detail, 28, RIGHT - LEFT, 2)
    for i, row in enumerate(rows):
        c.text(LEFT, 284 + i * 40, row, GREY, 28)
    footer = page.line or Line("正在重新连接…", CORAL)
    dot_line(c, footer, 420, GREY, 24, 1)
    return buttons


def draw_notice(c: Canvas, page: Page) -> list[Button]:
    """开不了或语音程序停了。只有退出，语音程序意外退出时允许重启一次。"""
    c.fill(PAPER)
    logo(c, LEFT, 32)
    c.text(LEFT + 56, 34, "NomaCook", INK, 30, bold=True)
    alert_badge(c, LEFT, 104)
    size = 44 if c.measure(page.heading, 44) <= RIGHT - LEFT else 32
    rows = c.wrap(page.heading, size, RIGHT - LEFT, 2)
    for i, row in enumerate(rows):
        c.text(LEFT, 200 + i * (size + 12), row, INK, size, bold=True)
    top = 200 + len(rows) * (size + 12) + 8
    for i, row in enumerate(c.wrap(page.detail, 26, RIGHT - LEFT, max(1, (BUTTON_Y - 12 - top) // 36))):
        c.text(LEFT, top + i * 36, row, GREY, 26)
    if "restart" in page.buttons:
        return [
            light_exit(c, page, LEFT, 168),
            action_button(c, page, "restart", LEFT + 184, RIGHT - LEFT - 184, "fill", PAPER),
        ]
    return [light_exit(c, page, LEFT, RIGHT - LEFT)]


def light_exit(c: Canvas, page: Page, x: int, w: int) -> Button:
    c.outline(x, BUTTON_Y, w, BUTTON_H, BUTTON_H // 2, LINE, WHITE, 2)
    c.center_text(x + w // 2, BUTTON_Y + 24, "退出", INK, 30, bold=True)
    return Button("exit", x, BUTTON_Y, w, BUTTON_H)


SCREENS = {
    "main": draw_main,
    "timer": draw_timer,
    "timeup": draw_timeup,
    "placement": draw_placement,
    "idle": draw_idle,
    "done": draw_done,
    "offline": draw_offline,
    "notice": draw_notice,
}


def draw(c: Canvas, page: Page) -> list[Button]:
    """画一屏，返回这一屏可以点的按钮。"""
    return SCREENS[page.screen](c, page)
