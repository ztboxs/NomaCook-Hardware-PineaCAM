"""各屏幕的绘制。只依赖 canvas.Canvas，不依赖 MaixPy。

摄像头画面全屏打底，做菜、计时、时间到、断网、摆放确认盖在上面，没画到的地方露出画面。做菜、计时和
摆放确认能收起：收起只有画面和右上角的「展开」（摆放确认另有四角的取景角标，外沿就是实际拍摄范围）。
时间到、断网、提示屏不能收起。待机、设置、做完和提示屏是浅色整屏。

外观以负责人 2026-12-22 的定稿为准（做菜 v3，计时 v5）：顶栏没有背景，白字描深边；按钮一律实心珊瑚色；
字幕、状态签、计时卡、断网和提示的文字底是磨砂玻璃（c.glass：底下的画面模糊，再盖一层均匀的白），字用
深色。计时和时间到两屏正中一张卡，不显示字幕和语音状态，只留必要的提示；刚到点时只有那张卡在闪。
尺寸：640×480，按钮 84px 高，字幕最多 3 行，次要文字不小于 22px。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations

from . import settings
from .canvas import Canvas, Color, middle

INK: Color = (52, 54, 77)
PAPER: Color = (251, 248, 240)
WHITE: Color = (255, 255, 255)
CORAL: Color = (224, 122, 95)
CORAL_DARK: Color = (196, 92, 74)
CORAL_LIGHT: Color = (240, 196, 180)  # 现在不能点的按钮
SAGE: Color = (129, 178, 154)
GREEN: Color = (107, 159, 122)
GREY: Color = (94, 93, 102)
LINE: Color = (228, 221, 207)
TIMEUP: Color = (216, 106, 78)
PEACH: Color = (251, 230, 214)
AMBER: Color = (233, 180, 76)
MUTED: Color = (176, 176, 186)

LEFT, RIGHT = 32, 608
WIDE_L, WIDE_R = 24, 616  # 盖在画面上的文字、进度条、玻璃底和按钮
BUTTON_Y, BUTTON_H = 384, 84
BAR_Y = 96
SMALL_Y, SMALL_H = 18, 44
FOLD_X, FOLD_W = 436, 100
EXIT_X, EXIT_W = 548, 68
TITLE_W = FOLD_X - 12 - WIDE_L
# 断网屏顶部文字到 512 为止，离「退出」的热区（从 524 起）还有 12px。
TOP_W = 512 - LEFT
EXIT_AREA = (524, 0, 640, 88)
OFFLINE_TEXT = "先关小火。网络恢复后会回到这一步，也可以在手机上继续。"
FOLDABLE = {"main", "timer", "placement"}
# 摆放页的取景角标：每边长、粗细、深色衬边。
MARK, MARK_T, MARK_EDGE = 56, 6, 2


@dataclass
class Button:
    name: str
    x: int
    y: int
    w: int
    h: int
    area: tuple[int, int, int, int] = ()  # type: ignore[assignment]  # 热区：左、上、右、下（不含右下）

    def __post_init__(self) -> None:
        # 按钮四周多留 8px 触摸余量；相邻按钮之间由 apart 分开。
        self.area = self.area or (self.x - 8, self.y - 8, self.x + self.w + 8, self.y + self.h + 8)

    def hit(self, x: int, y: int) -> bool:
        left, top, right, bottom = self.area
        return left <= x < right and top <= y < bottom


def apart(buttons: list[Button]) -> list[Button]:
    """相邻按钮的热区从间隙中线分开，一个点最多算一个按钮。

    「上一步」会退回做菜进度，右边不多收：点在它和「暂停」之间，宁可不响应也不误退。
    """
    for a, b in combinations(sorted(buttons, key=lambda each: each.x), 2):
        if a.name == "previous":
            a.area = (*a.area[:2], a.x + a.w, a.area[3])
        if a.area[1] < b.area[3] and b.area[1] < a.area[3] and a.area[2] > b.area[0]:
            half = (a.x + a.w + b.x) // 2
            a.area = (*a.area[:2], min(a.area[2], half), a.area[3])
            b.area = (max(b.area[0], half), *b.area[1:])
    return buttons


@dataclass
class Line:
    """一行提示：触摸结果、CAM 说的话，或在说、在听等语音状态。dot 是圆点颜色，None 不画。"""

    text: str
    dot: Color | None
    kind: str = "hint"  # hint / toast / speech


@dataclass
class Page:
    screen: str
    dish: str = ""
    index: int | None = None
    count: int | None = None
    title: str = ""
    paused: bool = False
    timer: str = ""
    line: Line | None = None  # 大字：触摸结果，或 CAM 最近说的那句
    buttons: list[str] = field(default_factory=list)
    pending: str = ""
    chips: list[tuple[str, bool]] = field(default_factory=list)
    heading: str = ""
    detail: str = ""
    blocked: str = ""  # 时间到屏：断网或语音停了的原因；有它就不能提交
    variant: str = ""
    status: Line | None = None  # 语音状态，只在没有 line 时显示
    flash: bool = False  # 时间到：这半秒大卡换成白底珊瑚字
    picture: bool = False  # 取景画面在不在屏幕上
    levels: dict[str, int] = field(default_factory=dict)  # 设置屏：音量、麦克风
    collapsed: bool = False  # 用户点了收起；只有 FOLDABLE 里的屏照此收起


LABELS = {"previous": "上一步", "pause": "暂停", "resume": "继续", "confirm": "下一步", "restart": "重新启动语音"}
# 一排三个，一样大、等距，任何状态下位置都不变；中间那个是「暂停」或「继续」。
SPOTS = {"previous": 24, "pause": 228, "confirm": 432}
SPOT_W = 184


def step_text(page: Page) -> str:
    if page.index and page.count:
        return f"第 {page.index} / {page.count} 步"
    return ""


# 部件


def exit_pill(c: Canvas) -> Button:
    x, y, w, h = EXIT_X, SMALL_Y, EXIT_W, SMALL_H
    c.round_rect(x, y, w, h, h // 2, CORAL)
    c.center_text(x + w // 2, y + h // 2 - middle(22), "退出", WHITE, 22, bold=True)
    # 触摸区域比画出来的大，覆盖右上角。
    return Button("exit", x, y, w, h, EXIT_AREA)


def progress(c: Canvas, y: int, done: int, count: int, on: Color, off: Color, left: int, right: int) -> None:
    """8px 高的细条，每段一样宽，四角半径 4。超过 12 步时画 12 段，按完成比例向下取整，不提前全亮。"""
    shown = min(count, 12)
    done = done * shown // count
    width = (right - left + 6) / shown
    for i in range(shown):
        x = round(left + i * width)
        c.round_rect(x, y, round(left + (i + 1) * width) - 6 - x, 8, 4, on if i < done else off)


def dot_line(c: Canvas, line: Line, y: int, color: Color, size: int = 26, lines: int = 2) -> None:
    """圆点加一到两行文字，最后一行贴着 y 往下排。"""
    rows = c.wrap(line.text, size, RIGHT - LEFT - 26, lines)
    height = size + 8
    top = y - (len(rows) - 1) * height
    c.circle(LEFT + 7, top + size // 2 + 3, 7, line.dot or MUTED)
    for i, row in enumerate(rows):
        c.text(LEFT + 26, top + i * height, row, color, size)


# 大字底板：28px、每行 40px、最多 3 行。下沿固定在 372（按钮热区从 376 起，点字幕不会点到按钮），
# 行数少时上沿往下收，多露画面。
TEXT_SIZE, TEXT_LINE, TEXT_BOTTOM = 28, 40, 372
TIMEUP_CARD = 104, 165, 432, 150  # 「时间到」大卡，左、上、宽、高
NOTE_Y, NOTE_H = 322, 50  # 计时和时间到屏的提示行，在卡片和按钮之间


def panel(c: Canvas, rows: list[str], bottom: int, dot: Color | None = None) -> None:
    h = 8 + len(rows) * TEXT_LINE
    x, top = WIDE_L, bottom - h
    c.glass(x, top, WIDE_R - WIDE_L, h, 16)
    if dot is not None:
        c.circle(x + 25, top + 4 + TEXT_LINE // 2, 7, dot)
    for i, row in enumerate(rows):
        y = top + 4 + i * TEXT_LINE + TEXT_LINE // 2 - middle(TEXT_SIZE)
        c.text(x + 18 + (26 if dot else 0), y, row, INK, TEXT_SIZE)


def line_panel(c: Canvas, line: Line) -> None:
    """触摸结果或字幕：长句保留开头、末行截断加省略号。"""
    width = WIDE_R - WIDE_L - 36 - (26 if line.dot else 0)
    panel(c, c.wrap(line.text, TEXT_SIZE, width, 3), TEXT_BOTTOM, line.dot)


def status_chip(c: Canvas, line: Line) -> None:
    """在说、在听等语音状态：贴着按钮的一枚小签。"""
    x, y, h = WIDE_L, BUTTON_Y - 54, 40
    text = c.fit(line.text, 24, WIDE_R - WIDE_L - 48)
    c.glass(x, y, 30 + c.measure(text, 24) + 18, h, h // 2)
    c.circle(x + 18, y + h // 2, 6, line.dot or MUTED)
    c.text(x + 30, y + h // 2 - middle(24), text, INK, 24)


def pause_icon(c: Canvas, x: int, y: int, color: Color) -> None:
    c.rect(x, y, 6, 26, color)
    c.rect(x + 13, y, 6, 26, color)


def play_icon(c: Canvas, x: int, y: int, color: Color) -> None:
    for i in range(22):
        h = round(26 * (1 - i / 22))
        c.rect(x + i, y + (26 - h) // 2, 1, max(h, 1), color)


def big_button(c: Canvas, name: str, label: str, x: int, w: int, color: Color) -> Button:
    """84px 高的实心按钮，白字；「暂停」「继续」带图标。"""
    y, h, size = BUTTON_Y, BUTTON_H, 30
    c.round_rect(x, y, w, h, h // 2, color)
    icon = {"暂停": pause_icon, "继续": play_icon}.get(label)
    left = x + (w - c.measure(label, size) - (32 if icon else 0)) // 2
    if icon:
        icon(c, left + 2, y + (h - 26) // 2, WHITE)
        left += 32
    c.text(left, y + h // 2 - middle(size), label, WHITE, size, bold=True)
    return Button(name, x, y, w, h)


def cooking_buttons(c: Canvas, page: Page) -> list[Button]:
    """「上一步」「暂停 / 继续」「下一步」。现在不能点的照画，浅一档，不返回，所以点了没有反应。"""
    found = []
    for spot, x in SPOTS.items():
        name = "resume" if spot == "pause" and "resume" in page.buttons else spot
        waiting = page.pending == name
        usable = name in page.buttons and not page.pending
        color = CORAL_DARK if waiting else CORAL if usable else CORAL_LIGHT
        made = big_button(c, name, "提交中…" if waiting else LABELS[name], x, SPOT_W, color)
        if usable:
            found.append(made)
    return found


def restart_button(c: Canvas, page: Page, x: int, w: int) -> list[Button]:
    return [big_button(c, "restart", LABELS["restart"], x, w, CORAL)] if "restart" in page.buttons else []


def settings_pill(c: Canvas, x: int) -> Button:
    """「设置」：只在待机和摆放确认屏，和「收起」「退出」一排。热区一直到屏幕上沿。"""
    y, w, h = SMALL_Y, FOLD_W, SMALL_H
    c.round_rect(x, y, w, h, h // 2, CORAL)
    c.center_text(x + w // 2, y + h // 2 - middle(22), "设置", WHITE, 22, bold=True)
    return Button("settings", x, y, w, h, (x - 12, 0, x + w + 12, EXIT_AREA[3]))


def fold_button(c: Canvas, collapsed: bool) -> Button:
    """「收起」在「退出」左边；收起后没有「退出」，「展开」靠到右上角。"""
    x, y, w, h = WIDE_R - FOLD_W if collapsed else FOLD_X, SMALL_Y, FOLD_W, SMALL_H
    c.round_rect(x, y, w, h, h // 2, CORAL)
    cx, cy, d = x + 28, y + h // 2, -4 if collapsed else 4
    c.thick_line([(cx - 9, cy + d), (cx, cy - d), (cx + 9, cy + d)], WHITE, 1)
    c.text(x + 46, y + h // 2 - middle(22), "展开" if collapsed else "收起", WHITE, 22, bold=True)
    return Button("fold", x, y, w, h)


def top_bar(c: Canvas, page: Page) -> None:
    """第几步 · 菜名、步骤名、进度，直接浮在画面上：白字描深边，亮背景也看得清。"""
    top = " · ".join(part for part in (step_text(page), page.dish) if part)
    c.edged_text(WIDE_L, 12, c.fit(top, 22, TITLE_W), WHITE, INK, 22)
    title = page.title or "当前没有步骤说明"
    size = 36 if c.measure(title, 36) <= TITLE_W else 30
    c.edged_text(WIDE_L, 41, c.fit(title, size, TITLE_W), WHITE, INK, size, bold=True)
    if page.count:
        progress(c, BAR_Y, page.index or 0, page.count, CORAL, WHITE, WIDE_L, WIDE_R)


def no_picture(c: Canvas) -> None:
    text = "没有摄像头画面"
    w = c.measure(text, 22) + 32
    c.glass((640 - w) // 2, 214, w, 28, 14)
    c.center_text(320, 228 - middle(22), text, INK, 22)


# 图标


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
    """收起：只有画面和「展开」。"""
    if not page.picture:
        no_picture(c)
    elif page.screen == "placement":
        corner_marks(c)
    return [fold_button(c, True)]


def draw_main(c: Canvas, page: Page) -> list[Button]:
    top_bar(c, page)
    if not page.picture:
        no_picture(c)
    if page.line is not None:
        line_panel(c, page.line)
    elif page.status is not None:
        status_chip(c, page.status)
    return [fold_button(c, False), exit_pill(c)] + cooking_buttons(c, page)


def timer_card(c: Canvas, page: Page) -> None:
    c.glass(160, 165, 320, 150, 28)
    c.center_text(320, 195 - middle(24), "已暂停" if page.paused else "计时中", INK, 24)
    size = next((size for size in (88, 60) if c.measure(page.timer, size) <= 288), 44)
    c.center_text(320, 262 - middle(size), page.timer, INK, size, bold=True)


def timeup_card(c: Canvas, page: Page) -> None:
    c.round_rect(*TIMEUP_CARD, 28, WHITE if page.flash else TIMEUP)
    c.center_text(320, 240 - middle(88), "时间到", TIMEUP if page.flash else WHITE, 88, bold=True)


# 每秒变的倒计时、每半秒闪一次的「时间到」：只在画好的那张上重画这一块，不整屏重画。
CARDS = {"timer": timer_card, "timeup": timeup_card}


def note(c: Canvas, page: Page) -> None:
    """计时和时间到两屏不显示字幕和语音状态，只有必须让人知道的提示：按钮上方一行，写不下时换小字排两行。"""
    line = page.line or (None if page.picture else Line("没有摄像头画面", None))
    if line is None:
        return
    x, width = WIDE_L + 18 + (26 if line.dot else 0), WIDE_R - WIDE_L - 36 - (26 if line.dot else 0)
    size = TEXT_SIZE if c.measure(line.text, TEXT_SIZE) <= width else 22
    c.glass(WIDE_L, NOTE_Y, WIDE_R - WIDE_L, NOTE_H, 16)
    if line.dot:
        c.circle(WIDE_L + 25, NOTE_Y + NOTE_H // 2, 7, line.dot)
    small_rows(c, x, c.wrap(line.text, size, width, 2 if size == 22 else 1), size)


def small_rows(c: Canvas, x: int, rows: list[str], size: int = 22) -> None:
    """提示行里的一到两行字，上下居中。"""
    for i, row in enumerate(rows):
        c.text(x, NOTE_Y + NOTE_H // 2 - 12 * (len(rows) - 1) + 24 * i - middle(size), row, INK, size)


def draw_timer(c: Canvas, page: Page) -> list[Button]:
    top_bar(c, page)
    timer_card(c, page)
    note(c, page)
    return [fold_button(c, False), exit_pill(c)] + cooking_buttons(c, page)


def draw_timeup(c: Canvas, page: Page) -> list[Button]:
    """时间到：顶部和做菜屏一样，中间一张大卡，点它就关掉。不能收起。"""
    top_bar(c, page)
    timeup_card(c, page)
    x, y, w, h = TIMEUP_CARD
    close = Button("close", x, y, w, h, (x, y, x + w, y + h))  # 热区就是卡片本身，不往按钮那边多收
    if page.blocked:
        return [close, exit_pill(c)] + blocked_reason(c, page)
    note(c, page)
    return [close, exit_pill(c)] + cooking_buttons(c, page)


def blocked_reason(c: Canvas, page: Page) -> list[Button]:
    """时间到，但断网或语音停了：说明原因，最多只有「重新启动语音」，不能提交步骤。

    触摸结果、「再点一次退出」先占说明那几行，原因一直在。
    """
    x, width = WIDE_L + 18, WIDE_R - WIDE_L - 36
    text = page.line.text if page.line else page.detail
    if page.buttons:  # 下面是按钮，只有提示行那么高
        c.glass(WIDE_L, NOTE_Y, WIDE_R - WIDE_L, NOTE_H, 16)
        small_rows(c, x, [c.fit(page.blocked, 22, width), c.fit(text, 22, width)])
        return restart_button(c, page, WIDE_L, WIDE_R - WIDE_L)
    rows = c.wrap(text, 26, width, 2)
    c.glass(WIDE_L, NOTE_Y, WIDE_R - WIDE_L, 48 + 36 * len(rows), 16)
    size = 30 if c.measure(page.blocked, 30) <= width else 26
    c.text(x, NOTE_Y + 26 - middle(size), c.fit(page.blocked, size, width), INK, size, bold=True)
    for i, row in enumerate(rows):
        c.text(x, NOTE_Y + 62 + i * 36 - middle(26), row, INK, 26)
    return []


def corner_marks(c: Canvas) -> None:
    """四角的取景角标，外沿就是屏幕边缘：画面全屏显示、不裁边，屏幕四角就是拍到的四角。"""
    for size, thick, color in ((MARK + MARK_EDGE, MARK_T + MARK_EDGE, INK), (MARK, MARK_T, WHITE)):
        for right in (False, True):
            for bottom in (False, True):
                c.rect(640 - size if right else 0, 480 - thick if bottom else 0, size, thick, color)
                c.rect(640 - thick if right else 0, 480 - size if bottom else 0, thick, size, color)


def small_line(c: Canvas, text: str) -> None:
    """底部居中一小行，两头让开角标。"""
    text = c.fit(text, 22, 640 - 2 * (MARK + 6) - 32)
    w = c.measure(text, 22) + 32
    c.glass((640 - w) // 2, 428, w, 38, 19)
    c.center_text(320, 447 - middle(22), text, INK, 22)


def draw_placement(c: Canvas, page: Page) -> list[Button]:
    """取景器：看四个角有没有框住锅和操作台。没有画面时不画角标，明说还不能对准。"""
    if page.picture:
        corner_marks(c)
        small_line(c, page.line.text if page.line else "锅和操作台都要在画面里，摆好后在手机上点开始")
    else:
        panel(c, ["没有摄像头画面，还不能对准", "等画面出来再摆；一直没有就退出重开"], 278)
        if page.line is not None:
            small_line(c, page.line.text)
    return [settings_pill(c, FOLD_X - 12 - FOLD_W), fold_button(c, False), exit_pill(c)]


def chip(c: Canvas, x: int, y: int, label: str, ok: bool) -> int:
    w = 20 + 12 + 10 + c.measure(label, 24) + 20
    c.outline(x, y, w, 52, 26, LINE, WHITE, 2)
    c.circle(x + 26, y + 26, 6, GREEN if ok else MUTED)
    c.text(x + 42, y + 26 - middle(24), label, INK, 24)
    return w


def draw_idle(c: Canvas, page: Page) -> list[Button]:
    c.fill(PAPER)
    logo(c, LEFT, 32)
    c.text(LEFT + 56, 34, "NomaCook", INK, 30, bold=True)
    buttons = [settings_pill(c, FOLD_X), exit_pill(c)]
    c.text(LEFT, 140, "在手机上选一道菜", INK, 52, bold=True)
    if page.line is not None:
        dot_line(c, page.line, 256, INK, 28)
    else:
        rows = c.wrap("点“用松果 CAM 做”，这里就会开始陪你做。", 28, RIGHT - LEFT, 2)
        for i, row in enumerate(rows):
            c.text(LEFT, 222 + i * 40, row, GREY, 28)
    x = LEFT
    for label, ok in page.chips:
        x += chip(c, x, 396, label, ok) + 12
    return buttons


def draw_settings(c: Canvas, page: Page) -> list[Button]:
    """设置：音量、麦克风。按钮大、离得开，湿手也点得准；调音量马上放一声，听着调。"""
    c.fill(PAPER)
    c.text(LEFT, 30, "设置", INK, 44, bold=True)
    x, y, w, h = 468, 12, 140, BUTTON_H
    c.round_rect(x, y, w, h, h // 2, CORAL)
    c.center_text(x + w // 2, y + h // 2 - middle(30), "完成", WHITE, 30, bold=True)
    buttons = [Button("settings_done", x, y, w, h, (x - 16, 0, 640, y + h + 8))]
    for i, (name, value) in enumerate(page.levels.items()):
        buttons += level(c, name, 108 + i * 154, value)
    if page.line is not None:
        dot_line(c, page.line, 426, INK, 24, 1)
    else:
        c.text(LEFT, 426, "调完就记住了，下次开始做菜时生效。", GREY, 24)
    return buttons


LEVELS = {"volume": ("音量", "CAM 说话和提醒的声音"), "mic": ("麦克风", "CAM 听不清你说话就调大")}


def level(c: Canvas, name: str, y: int, value: int) -> list[Button]:
    """一项调节：左减右加，中间是数值和十格条；音量右边多一个「试听」。到头了按钮变浅。"""
    label, hint = LEVELS[name]
    c.text(LEFT, y, label, INK, 28, bold=True)
    c.text(LEFT + c.measure(label, 28) + 16, y + 3, hint, GREY, 24)
    y, w, h = y + 42, 128, 92
    found = []

    def button(move: str, x: int, color: Color) -> None:
        c.round_rect(x, y, w, h, 32, color)
        found.append(Button(f"{name}_{move}", x, y, w, h, (x - 16, y - 12, x + w + 16, y + h + 12)))

    for move, x, end in (("down", LEFT, settings.LOWEST), ("up", 324, settings.HIGHEST)):
        button(move, x, CORAL_LIGHT if value == end else CORAL)
        cx, cy = x + w // 2, y + h // 2
        c.rect(cx - 20, cy - 4, 40, 8, WHITE)
        if move == "up":
            c.rect(cx - 4, cy - 20, 8, 40, WHITE)
    if name == "volume":
        button("test", RIGHT - w, CORAL)
        c.center_text(RIGHT - w // 2, y + h // 2 - middle(30), "试听", WHITE, 30, bold=True)
    c.center_text(242, y + 36 - middle(60), str(value), INK, 60, bold=True)
    progress(c, y + h - 12, value // 10, 10, CORAL, LINE, 176, 308)
    return found


def draw_done(c: Canvas, page: Page) -> list[Button]:
    c.fill(PAPER)
    stopped = page.variant != "completed"
    if page.count and not stopped:
        progress(c, 39, page.count, page.count, SAGE, LINE, LEFT, 524)
    buttons = [exit_pill(c)]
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
    if page.line is not None:
        dot_line(c, page.line, 420, INK, 24, 1)
    elif not stopped:
        c.text(LEFT, 420, "想记下这次的味道，在手机上打个分。", GREY, 24)
    return buttons


def draw_offline(c: Canvas, page: Page) -> list[Button]:
    """断网：整屏磨砂玻璃，画面隐约可见。"""
    c.glass(0, 0, 640, 480, 0)
    step = step_text(page)
    where = f"停在{step}" if step else ""
    top = " · ".join(part for part in (page.dish, where) if part)
    if top:
        c.text(LEFT, 28, c.fit(top, 24, TOP_W), INK, 24)
    buttons = [exit_pill(c)]
    alert_badge(c, LEFT, 104)
    c.text(LEFT, 202, c.fit(page.heading or "网络断了", 52, RIGHT - LEFT), INK, 52, bold=True)
    detail = page.detail or OFFLINE_TEXT
    rows = c.wrap(detail, 28, RIGHT - LEFT, 2)
    for i, row in enumerate(rows):
        c.text(LEFT, 284 + i * 40, row, INK, 28)
    footer = page.line or Line("正在重新连接…", CORAL)
    dot_line(c, footer, 420, INK, 24, 1)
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
    restart = restart_button(c, page, LEFT + 184, RIGHT - LEFT - 184)
    return [light_exit(c, LEFT, 168 if restart else RIGHT - LEFT), *restart]


def light_exit(c: Canvas, x: int, w: int) -> Button:
    c.outline(x, BUTTON_Y, w, BUTTON_H, BUTTON_H // 2, LINE, WHITE, 2)
    c.center_text(x + w // 2, BUTTON_Y + BUTTON_H // 2 - middle(30), "退出", INK, 30, bold=True)
    return Button("exit", x, BUTTON_Y, w, BUTTON_H)


SCREENS = {
    "main": draw_main,
    "timer": draw_timer,
    "timeup": draw_timeup,
    "placement": draw_placement,
    "idle": draw_idle,
    "settings": draw_settings,
    "done": draw_done,
    "offline": draw_offline,
    "notice": draw_notice,
}


def draw(c: Canvas, page: Page) -> list[Button]:
    """画一屏，返回这一屏可以点的按钮。"""
    return apart((draw_collapsed if page.collapsed else SCREENS[page.screen])(c, page))
