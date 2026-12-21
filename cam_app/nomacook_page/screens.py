"""各屏幕的绘制。只依赖 canvas.Canvas，不依赖 MaixPy。

取景式（docs/cam-page/viewfinder/）：摄像头画面全屏打底，做菜、计时、时间到、断网、摆放确认五屏
画成盖在上面的半透明层，透明的地方露出画面。做菜和计时可以收起，只留左上角步骤角标和「展开」；
摆放确认是取景器：四角的取景角标贴着屏幕边缘，就是实际拍摄范围，收起后只留角标和「展开」。
开始计时自动弹出，时间到、断网、提示屏不能收起。待机、做完和提示屏仍是不透明的整屏。

尺寸：640×480，按钮 84px 高，字幕 30px、最多 3 行，次要文字不小于 22px。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .canvas import CLEAR, Canvas, Color, glass, mix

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
BUTTON_Y, BUTTON_H = 384, 84
# 半透明层的不透明度（0–255）。
BAR, PANEL, CHIP, PILL, SCRIM = 176, 168, 190, 150, 205
BAR_H = 110
FOLD_X, FOLD_Y, FOLD_W, FOLD_H = 412, 18, 100, 44
TITLE_W = FOLD_X - 12 - LEFT
# 右上角只有「退出」的屏：顶部文字到 512 为止，离「退出」的热区（从 524 起）还有 12px。
TOP_W = 512 - LEFT
SOFT: Color = (225, 225, 232)
OFFLINE_TEXT = "先关小火。网络恢复后会回到这一步，\n也可以在手机上继续。"
FOLDABLE = {"main", "timer"}  # 收起成步骤角标的屏；摆放页也能收起，由 draw_placement 自己画
# 摆放页的取景角标：每边长、粗细、深色衬边。
MARK, MARK_T, MARK_EDGE = 56, 6, 2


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
    blocked: str = ""  # 时间到屏：断网或语音停了的原因；有它就不能提交
    variant: str = ""
    status: Line | None = None  # 语音状态（line 是触摸结果时，状态在这里）
    subtitle: str = ""
    subtitle_alpha: float = 0.0
    speaking: bool = False
    flash: bool = False  # 时间到：这半秒整屏铺满珊瑚色
    picture: bool = False  # 取景画面在不在屏幕上；只有摆放页用
    collapsed: bool = False  # 用户点了收起；只有做菜中、计时、摆放确认照此收起


LABELS = {"pause": "暂停", "resume": "继续", "confirm": "这一步好了", "restart": "重新启动语音", "exit": "退出"}


def step_text(page: Page) -> str:
    if page.index and page.count:
        return f"第 {page.index} / {page.count} 步"
    return ""


# 部件


def exit_pill(c: Canvas, page: Page) -> Button:
    """不透明的浅色屏（待机、做完）上的退出。"""
    x, y, w, h = 548, 20, 68, 44
    if page.exit_armed:
        c.round_rect(x, y, w, h, h // 2, CORAL)
        color = WHITE
    else:
        c.outline(x, y, w, h, h // 2, LINE, WHITE, 2)
        color = INK
    c.center_text(x + w // 2, y + 6, "退出", color, 22)
    # 触摸区域比画出来的大，覆盖右上角。
    return Button("exit", 532, 0, 108, 80)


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


# 字幕底板三屏同一个起点。思源黑体 30px 的字形在行顶下 9–40px：三行时第三行行顶 318、字形下沿 358，
# 底板下沿 364，离按钮触摸区（按钮 y=384，热区向上多收 8px，从 376 起）还有 18px，点字幕不会点到按钮。
SUBTITLE_SIZE, SUBTITLE_GAP, SUBTITLE_LINES = 30, 40, 3
PANEL_TOP = 228
SUBTITLE_TOP = PANEL_TOP + 10  # 第一行字幕的行顶


def said(page: Page) -> Line | None:
    """大字区域里放什么：触摸结果优先，其次是 CAM 最近说的那句。"""
    if page.line is not None and page.line.kind == "toast":
        return page.line
    if page.subtitle:
        return Line(page.subtitle, CORAL if page.speaking else MUTED, "speech")
    return None


def panel(c: Canvas, rows: list[str], top: int, bg: Color, alpha: int, fade: float = 1.0, dot: Color | None = None) -> None:
    """半透明底板加 30px 大字。淡出时底板和文字一起变透明。"""
    if not rows:
        return
    c.round_rect(LEFT - 8, top, RIGHT - LEFT + 16, 16 + len(rows) * SUBTITLE_GAP, 18, glass(bg, alpha * fade))
    indent = 0
    if dot is not None:
        c.circle(LEFT + 7, top + 10 + SUBTITLE_SIZE // 2 + 3, 7, glass(dot, 255 * fade))
        indent = 26
    for i, row in enumerate(rows):
        c.text(LEFT + indent, top + 10 + i * SUBTITLE_GAP, row, glass(WHITE, 255 * fade), SUBTITLE_SIZE)


def subtitle_panel(c: Canvas, page: Page, bg: Color = INK, alpha: int = PANEL, dot: bool = False) -> None:
    """字幕：30px、最多 3 行，长句保留开头、末行截断加省略号。"""
    shown = said(page)
    if shown is None:
        return
    toast = shown.kind == "toast"
    fade = 1.0 if toast else max(0.0, min(1.0, page.subtitle_alpha))
    rows = c.wrap(shown.text, SUBTITLE_SIZE, RIGHT - LEFT - 26, SUBTITLE_LINES)
    color = None
    if dot or toast:
        # 时间到的底色本身是珊瑚色，圆点改用白色才看得见。
        color = WHITE if bg == TIMEUP and not toast else shown.dot
    panel(c, rows, PANEL_TOP, bg, alpha, fade, color)


def status_chip(c: Canvas, line: Line, y: int) -> None:
    """在说、在听等语音状态：一枚半透明小签。"""
    text = c.fit(line.text, 24, RIGHT - LEFT - 46)
    c.round_rect(LEFT, y, 28 + c.measure(text, 24) + 18, 38, 19, glass(INK, CHIP))
    c.circle(LEFT + 16, y + 19, 6, line.dot)
    c.text(LEFT + 28, y + 5, text, WHITE, 24)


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
    return button_label(c, page, name, x, w, style, color)


def button_label(c: Canvas, page: Page, name: str, x: int, w: int, style: str, color: Color) -> Button:
    pending = page.pending == name
    label = "提交中…" if pending else LABELS[name]
    h = BUTTON_H
    size = 32 if style != "outline" and name == "confirm" else 30
    text_w = c.measure(label, size)
    icon = name in {"pause", "resume"} and not pending
    left = x + (w - text_w - (32 if icon else 0)) // 2
    if icon:
        (pause_icon if name == "pause" else play_icon)(c, left + 2, BUTTON_Y + (h - 26) // 2, color)
        left += 32
    c.text(left, BUTTON_Y + (h - size) // 2 - 6, label, color, size, bold=True)
    return Button(name, x, BUTTON_Y, w, h)


def glass_button(c: Canvas, page: Page, name: str, x: int, w: int, style: str, bg: Color) -> Button:
    """盖在画面上的按钮。style: fill（珊瑚色）、outline（半透明底加白边）、light（白底深字）。"""
    pending = page.pending == name
    busy = bool(page.pending) and not pending
    h = BUTTON_H
    if style == "fill":
        c.round_rect(x, BUTTON_Y, w, h, h // 2, CORAL_DARK if pending else glass(CORAL, 110 if busy else 232))
        color = WHITE
    elif style == "light":
        c.round_rect(x, BUTTON_Y, w, h, h // 2, glass(WHITE, 170 if pending else 240))
        color = INK
    else:
        c.outline(x, BUTTON_Y, w, h, h // 2, glass(WHITE, 170), glass(bg, 230 if pending else BAR))
        color = WHITE
    return button_label(c, page, name, x, w, style, color)


def cooking_buttons(c: Canvas, page: Page, confirm_style: str, bg: Color = INK) -> list[Button]:
    if "resume" in page.buttons:
        return [glass_button(c, page, "resume", LEFT, RIGHT - LEFT, "fill", bg)]
    found = []
    if "pause" in page.buttons:
        found.append(glass_button(c, page, "pause", LEFT, 168, "outline", bg))
    if "confirm" in page.buttons:
        x = LEFT + 184 if found else LEFT
        found.append(glass_button(c, page, "confirm", x, RIGHT - x, confirm_style, bg))
    return found


def glass_exit(c: Canvas, page: Page) -> Button:
    x, y, w, h = 548, 18, 68, 44
    if page.exit_armed:
        c.round_rect(x, y, w, h, h // 2, CORAL)
    else:
        c.outline(x, y, w, h, h // 2, glass(WHITE, 140), glass(INK, PILL))
    c.center_text(x + w // 2, y + 6, "退出", WHITE, 22)
    # 触摸区域比画出来的大，覆盖右上角；左边到 524 为止，和「收起」的热区（到 520）不重叠。
    return Button("exit", 532, 0, 108, 80)


def fold_button(c: Canvas, collapsed: bool) -> Button:
    """收起 / 展开，放在退出左边。"""
    x, y, w, h = FOLD_X, FOLD_Y, FOLD_W, FOLD_H
    c.outline(x, y, w, h, h // 2, glass(WHITE, 140), glass(INK, PILL))
    cx, cy, d = x + 26, y + h // 2, -5 if collapsed else 5
    c.thick_line([(cx - 10, cy + d), (cx, cy - d), (cx + 10, cy + d)], WHITE, 2)
    c.text(x + 46, y + 6, "展开" if collapsed else "收起", WHITE, 22)
    return Button("fold", x, y, w, h)


def top_bar(c: Canvas, page: Page) -> None:
    """顶部半透明步骤条：第几步 · 菜名、步骤名、进度。"""
    c.rect(0, 0, 640, BAR_H, glass(INK, BAR))
    top = " · ".join(part for part in (step_text(page), page.dish) if part)
    c.text(LEFT, 12, c.fit(top, 22, TITLE_W), WHITE, 22)
    title = page.title or "当前没有步骤说明"
    size = 36 if c.measure(title, 36) <= TITLE_W else 30
    c.text(LEFT, 40, c.fit(title, size, TITLE_W), WHITE, size, bold=True)
    if page.count:
        progress(c, 98, page.index or 0, page.count, CORAL, glass(WHITE, 70))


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


def draw_collapsed(c: Canvas, page: Page) -> list[Button]:
    """收起：左上角步骤角标（圆点：珊瑚色在说，绿色在听），计时中加上剩余时间；右上角「展开」。"""
    c.fill(CLEAR)
    parts = [f"{page.index} / {page.count}"] if page.index and page.count else []
    if page.screen == "timer":
        parts.append(("已暂停 " if page.paused else "计时 ") + page.timer)
    text = " · ".join(parts) or "NomaCook"
    c.round_rect(16, 18, 18 + 14 + c.measure(text, 26) + 18, 44, 22, glass(INK, PILL))
    c.circle(36, 40, 7, CORAL if page.speaking else GREEN)
    c.text(50, 22, text, WHITE, 26, bold=True)
    return [fold_button(c, True)]


def draw_main(c: Canvas, page: Page) -> list[Button]:
    c.fill(CLEAR)
    top_bar(c, page)
    buttons = [fold_button(c, False), glass_exit(c, page)]
    if said(page) is not None:
        # 有字幕（或触摸结果）：状态签在字幕上方，字幕在底板上。
        if page.status is not None:
            status_chip(c, page.status, PANEL_TOP - 46)
        subtitle_panel(c, page)
    elif page.status is not None:
        # 没有字幕：只有一行状态贴着按钮，中间全是画面。
        status_chip(c, page.status, BUTTON_Y - 56)
    return buttons + cooking_buttons(c, page, "fill")


def draw_timer(c: Canvas, page: Page) -> list[Button]:
    c.fill(CLEAR)
    top_bar(c, page)
    buttons = [fold_button(c, False), glass_exit(c, page)]
    c.round_rect(200, 118, 240, 94, 22, glass(INK, CHIP))
    c.center_text(320, 122, "已暂停" if page.paused else "计时中", WHITE, 22)
    c.center_text(320, 140, page.timer, WHITE, 56, bold=True)
    if said(page) is not None:
        subtitle_panel(c, page, dot=True)
    elif page.status is not None:
        status_chip(c, page.status, BUTTON_Y - 56)
    return buttons + cooking_buttons(c, page, "light")


def draw_timeup(c: Canvas, page: Page) -> list[Button]:
    c.fill(CLEAR)
    c.rect(0, 0, 640, 480 if page.flash else 196, glass(TIMEUP, 222))
    top = " · ".join(part for part in (step_text(page), page.title or page.dish) if part)
    c.text(LEFT, 18, c.fit(top, 22, TOP_W), WHITE, 22)
    buttons = [glass_exit(c, page)]
    bell(c, LEFT, 72, WHITE)
    c.text(LEFT + 90, 54, "时间到", WHITE, 88, bold=True)
    if page.blocked:
        return buttons + blocked_reason(c, page)
    toast = page.line is not None and page.line.kind == "toast"
    if page.paused and not page.speaking and not toast:
        # 暂停时只有「继续」：点它只是恢复会话，不是确认这一步。
        panel(c, ["现在已暂停", "先点继续，再确认这一步"], PANEL_TOP, TIMEUP, 200)
    elif said(page) is not None:
        subtitle_panel(c, page, TIMEUP, 200, dot=True)
    else:
        prompt = page.prompt or "看看这一步好了没有。"
        rows = [c.fit(prompt, SUBTITLE_SIZE, RIGHT - LEFT), "好了就说“好了”，或点下面。"]
        panel(c, rows, PANEL_TOP, TIMEUP, 200)
    return buttons + cooking_buttons(c, page, "light", TIMEUP)


def blocked_reason(c: Canvas, page: Page) -> list[Button]:
    """时间到，但断网或语音停了：说明原因，最多只有「重新启动语音」，不能提交步骤。"""
    if page.line is not None:
        subtitle_panel(c, page, TIMEUP, 200)  # 「再点一次退出」等提示
    else:
        rows = c.wrap(page.detail, 26, RIGHT - LEFT, 3)
        c.round_rect(LEFT - 8, 206, RIGHT - LEFT + 16, 56 + 36 * len(rows), 18, glass(INK, SCRIM))
        size = 30 if c.measure(page.blocked, 30) <= RIGHT - LEFT else 26
        c.text(LEFT, 212, c.fit(page.blocked, size, RIGHT - LEFT), WHITE, size, bold=True)
        for i, row in enumerate(rows):
            c.text(LEFT, 254 + i * 36, row, SOFT, 26)
    if "restart" in page.buttons:
        return [glass_button(c, page, "restart", LEFT, RIGHT - LEFT, "light", TIMEUP)]
    return []


def corner_marks(c: Canvas) -> None:
    """四角的取景角标，外沿就是屏幕边缘：画面全屏显示、不裁边，屏幕四角就是拍到的四角。"""
    for size, thick, color in ((MARK + MARK_EDGE, MARK_T + MARK_EDGE, glass(INK, PILL)), (MARK, MARK_T, WHITE)):
        for right in (False, True):
            for bottom in (False, True):
                c.rect(640 - size if right else 0, 480 - thick if bottom else 0, size, thick, color)
                c.rect(640 - thick if right else 0, 480 - size if bottom else 0, thick, size, color)


def small_line(c: Canvas, text: str) -> None:
    """底部居中一小行，两头让开角标。"""
    text = c.fit(text, 22, 640 - 2 * (MARK + 6) - 32)
    w = c.measure(text, 22) + 32
    c.round_rect((640 - w) // 2, 428, w, 38, 19, glass(INK, PANEL))
    c.center_text(320, 432, text, WHITE, 22)


def draw_placement(c: Canvas, page: Page) -> list[Button]:
    """取景器：看四个角有没有框住锅和操作台。没有画面时不画角标、不能收起，明说还不能对准。"""
    c.fill(CLEAR)
    shown = said(page)
    if not page.picture:
        panel(c, ["没有摄像头画面，还不能对准", "等画面出来再摆；一直没有就退出重开"], 190, INK, SCRIM)
        if shown is not None:
            small_line(c, shown.text)
        return [glass_exit(c, page)]
    corner_marks(c)
    if page.collapsed:
        return [fold_button(c, True)]
    small_line(c, shown.text if shown is not None else "锅和操作台都要在画面里，摆好后在手机上点开始")
    return [fold_button(c, False), glass_exit(c, page)]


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
    buttons = [exit_pill(c, page)]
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
    buttons = [exit_pill(c, page)]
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
    """断网：整屏压暗，画面隐约可见。"""
    c.fill(CLEAR)
    c.rect(0, 0, 640, 480, glass(INK, SCRIM))
    step = step_text(page)
    where = f"停在{step}" if step else ""
    top = " · ".join(part for part in (page.dish, where) if part)
    if top:
        c.text(LEFT, 28, c.fit(top, 24, TOP_W), SOFT, 24)
    buttons = [glass_exit(c, page)]
    alert_badge(c, LEFT, 104)
    c.text(LEFT, 202, c.fit(page.heading or "网络断了", 52, RIGHT - LEFT), WHITE, 52, bold=True)
    detail = page.detail or OFFLINE_TEXT
    rows = c.wrap(detail, 28, RIGHT - LEFT, 2)
    for i, row in enumerate(rows):
        c.text(LEFT, 284 + i * 40, row, SOFT, 28)
    footer = page.line or Line("正在重新连接…", CORAL)
    dot_line(c, footer, 420, SOFT, 24, 1)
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
    if page.collapsed and page.screen in FOLDABLE:
        return draw_collapsed(c, page)
    return SCREENS[page.screen](c, page)
