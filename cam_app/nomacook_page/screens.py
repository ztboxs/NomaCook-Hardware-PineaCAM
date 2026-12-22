"""各屏幕的绘制。只依赖 canvas.Canvas，不依赖 MaixPy。

摄像头画面全屏打底，做菜、时间到、断网、摆放确认盖在画面上，只有两种状态：
- 收起：整屏画面，只有一个「展开」；摆放确认另有四角取景角标，标出实际拍摄范围；
- 展开：上边是步骤卡片、计时和「收起」「退出」，下边是这一步要做什么（或 CAM 刚说的话）和按钮，
  中间留给画面。卡片只包住文字，没有内容就不画。
时间到、断网不能收起。待机、做完和提示屏不看画面，是浅色整屏。

所有颜色都是实心的；没画到的地方露出画面。尺寸：640×480，大按钮 84px 高，文字不小于 22px。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations

from .canvas import Canvas, Color, middle

INK: Color = (52, 54, 77)
PAPER: Color = (251, 248, 240)
WHITE: Color = (255, 255, 255)
WHITE_DARK: Color = (206, 206, 214)
CORAL: Color = (224, 122, 95)
CORAL_DARK: Color = (196, 92, 74)
SAGE: Color = (129, 178, 154)
GREEN: Color = (107, 159, 122)
GREY: Color = (94, 93, 102)
LINE: Color = (228, 221, 207)
TIMEUP: Color = (216, 106, 78)
PEACH: Color = (251, 230, 214)
MUTED: Color = (176, 176, 186)
TODO: Color = (122, 124, 142)  # 进度条没做到的段

LEFT, RIGHT = 32, 608  # 浅色整屏的左右边
EDGE_L, EDGE_R = 24, 616  # 画面上的卡片和按钮的左右边
BUTTON_Y, BUTTON_H = 384, 84
SMALL_Y, SMALL_W, SMALL_H = 16, 88, 44  # 「收起 / 展开」「退出」
FOLD_X, EXIT_X = 424, 528
PAD = 16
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
class Page:
    screen: str
    dish: str = ""
    index: int | None = None
    count: int | None = None
    title: str = ""
    todo: str = ""  # 这一步要做什么
    prompt: str = ""
    paused: bool = False
    timer: str = ""
    toast: str = ""  # 触摸结果、「再点一次退出」等提示
    buttons: list[str] = field(default_factory=list)
    pending: str = ""
    chips: list[tuple[str, bool]] = field(default_factory=list)
    heading: str = ""
    detail: str = ""
    blocked: str = ""  # 时间到屏：断网或语音停了的原因；有它就不能提交
    variant: str = ""
    subtitle: str = ""
    speaking: bool = False
    flash: bool = False  # 时间到：这半秒整屏铺满珊瑚色
    picture: bool = False  # 取景画面在不在屏幕上
    collapsed: bool = False  # 用户点了收起；时间到、断网等照样整屏显示


# 名字、x、宽：位置固定，「下一步」总在同一处。
STEP_BUTTONS = {
    "previous": ("上一步", 24, 160),
    "pause": ("暂停", 196, 160),
    "resume": ("继续", 196, 160),
    "confirm": ("下一步", 368, 248),
    "restart": ("重新启动语音", 24, 592),
}


# 部件


def button(
    c: Canvas, name: str, label: str, x: int, y: int, w: int, h: int, color: Color = WHITE, size: int = 30
) -> Button:
    c.round_rect(x, y, w, h, h // 2, color)
    ink = INK if color in (WHITE, WHITE_DARK) else WHITE
    c.center_text(x + w // 2, y + h // 2 - middle(size), label, ink, size, bold=True)
    return Button(name, x, y, w, h)


def small_buttons(c: Canvas, *names: str) -> list[Button]:
    spots = {"收起": ("fold", FOLD_X), "展开": ("fold", FOLD_X), "退出": ("exit", EXIT_X)}
    return [button(c, spots[n][0], n, spots[n][1], SMALL_Y, SMALL_W, SMALL_H, size=24) for n in names]


def step_buttons(c: Canvas, page: Page) -> list[Button]:
    """「下一步」是主色，其余白色；等结果时深一档。"""
    found = []
    for name in page.buttons:
        label, x, w = STEP_BUTTONS[name]
        light, dark = (CORAL, CORAL_DARK) if name == "confirm" else (WHITE, WHITE_DARK)
        waiting = page.pending == name
        found.append(
            button(c, name, "提交中…" if waiting else label, x, BUTTON_Y, w, BUTTON_H, dark if waiting else light)
        )
    return found


def card(
    c: Canvas, rows: list[tuple[str, int]], x: int, y: int, color: Color = INK, at: str = "left", foot: int = 0
) -> tuple[int, int, int]:
    """包住几行白字的实心卡片。rows 是 (文字, 字号)。返回左边、下边和宽。

    at="left"：x、y 是左上角；"right"：右上角；"bottom"：左下角；"middle"：上边中点。foot：下边多留的空。
    """
    w = max(c.measure(text, size) for text, size in rows) + 2 * PAD
    h = sum(size * 5 // 4 for _, size in rows) + 20 + foot
    x -= {"right": w, "middle": w // 2}.get(at, 0)
    y -= h if at == "bottom" else 0
    c.round_rect(x, y, w, h, 14, color)
    top = y + 10
    for text, size in rows:
        line = size * 5 // 4
        c.text(x + PAD, top + line // 2 - middle(size), text, WHITE, size)
        top += line
    return x, y + h, w


def step_card(c: Canvas, page: Page) -> None:
    """左上角：第几步、步骤名、进度条。"""
    limit = FOLD_X - 12 - EDGE_L - 2 * PAD
    rows = [(c.fit(page.title or "当前没有步骤说明", 30, limit), 30)]
    bar = bool(page.index and page.count)
    if bar:
        rows.insert(0, (f"第 {page.index} / {page.count} 步" + (" · 已暂停" if page.paused else ""), 22))
    x, bottom, w = card(c, rows, EDGE_L, SMALL_Y, foot=12 if bar else 0)
    if bar:
        shown = min(page.count, 12)  # 超过 12 步时画 12 段，按完成比例向下取整，不提前全亮
        progress(c, x + PAD, bottom - 16, w - 2 * PAD, (page.index - 1) * shown // page.count, shown)


def progress(c: Canvas, x: int, y: int, w: int, done: int, count: int) -> None:
    """平头细条，每段一样宽、一样高。"""
    each = (w - 4 * (count - 1)) // count
    for i in range(count):
        c.rect(x + i * (each + 4), y, each, 6, CORAL if i < done else TODO)


def text_card(c: Canvas, rows: list[tuple[str, int]], bottom: int) -> None:
    if rows:
        card(c, rows, EDGE_L, bottom, at="bottom")


def wrapped(c: Canvas, text: str, size: int = 28, lines: int = 2) -> list[tuple[str, int]]:
    return [(row, size) for row in c.wrap(text, size, EDGE_R - EDGE_L - 2 * PAD, lines)] if text else []


def paragraph(c: Canvas, text: str, y: int, color: Color, size: int, lines: int, gap: int = 12) -> int:
    """浅色整屏上的一段字。返回下一行的位置。"""
    for row in c.wrap(text, size, RIGHT - LEFT, lines):
        c.text(LEFT, y, row, color, size)
        y += size + gap
    return y


# 图标


def check_badge(c: Canvas, x: int, y: int) -> None:
    c.circle(x + 44, y + 44, 44, SAGE)
    c.thick_line([(x + 24, y + 46), (x + 38, y + 60), (x + 64, y + 30)], WHITE, 3)


def stop_badge(c: Canvas, x: int, y: int) -> None:
    c.circle(x + 44, y + 44, 44, MUTED)
    c.round_rect(x + 30, y + 30, 28, 28, 4, WHITE)


def alert_badge(c: Canvas, x: int, y: int) -> None:
    c.circle(x + 40, y + 40, 40, PEACH)
    c.rect(x + 36, y + 18, 8, 30, CORAL_DARK)
    c.circle(x + 40, y + 59, 5, CORAL_DARK)


def logo(c: Canvas) -> None:
    x, y = LEFT, 32
    c.round_rect(x, y, 44, 44, 14, CORAL)
    c.circle(x + 22, y + 22, 13, WHITE)
    c.rect(x + 8, y + 9, 28, 13, CORAL)
    c.rect(x + 9, y + 21, 26, 3, WHITE)
    for sx in (16, 22, 28):
        c.rect(x + sx - 1, y + 9, 3, 7 if sx == 22 else 5, WHITE)
    c.text(LEFT + 56, 34, "NomaCook", INK, 30, bold=True)


# 盖在画面上的屏


def corner_marks(c: Canvas) -> None:
    """四角的取景角标，外沿就是屏幕边缘：画面全屏显示、不裁边，屏幕四角就是拍到的四角。"""
    for size, thick, color in ((MARK + MARK_EDGE, MARK_T + MARK_EDGE, INK), (MARK, MARK_T, WHITE)):
        for right in (False, True):
            for bottom in (False, True):
                c.rect(640 - size if right else 0, 480 - thick if bottom else 0, size, thick, color)
                c.rect(640 - thick if right else 0, 480 - size if bottom else 0, thick, size, color)


def draw_live(c: Canvas, page: Page) -> list[Button]:
    """摆放确认、做菜中、计时中、时间到、断网。"""
    placing = page.screen == "placement"
    if page.flash:
        c.fill(TIMEUP)
    if page.screen in FOLDABLE:
        if not page.picture:
            card(c, [("没有摄像头画面", 28)], 320, 204, at="middle")
        elif placing:
            corner_marks(c)
        if page.collapsed:
            return small_buttons(c, "展开")
    if placing:
        text = "锅和操作台都在画面里，就在手机上点开始" if page.picture else "画面出来再摆；一直没有就退出重开"
        text = c.fit(page.toast or page.subtitle or text, 22, 640 - 2 * (MARK + PAD + 8))
        card(c, [(text, 22)], 320, 414, at="middle")  # 两头让开角标
        return small_buttons(c, "收起", "退出")
    step_card(c, page)
    if page.screen == "timer":
        card(c, [("计时 " + page.timer, 30)], EDGE_R, 72, at="right")
    elif page.screen == "timeup":
        card(c, [("时间到", 60)], EDGE_R, 72, TIMEUP, at="right")
    text_card(c, message(c, page), BUTTON_Y - 14 if page.buttons else 480 - SMALL_Y)
    names = ("收起", "退出") if page.screen in FOLDABLE else ("退出",)
    return small_buttons(c, *names) + step_buttons(c, page)


def message(c: Canvas, page: Page) -> list[tuple[str, int]]:
    """下边卡片里的字：断网和语音停了的原因一直在，提示写在它下面；其次是提示、CAM 刚说的话；最后是这一步要做什么。"""
    if page.screen == "offline":
        return [(page.heading, 44), *wrapped(c, page.toast or page.detail, 26, 3), ("正在重新连接…", 26)]
    if page.blocked:
        return [(page.blocked, 26), *wrapped(c, page.toast or page.detail, 26, 3)]
    if page.toast:
        return wrapped(c, page.toast)
    if page.screen == "timeup" and page.paused and not page.speaking:
        # 暂停时只有「继续」：点它只是恢复会话，不是确认这一步。
        return [("现在已暂停", 28), ("先点继续，再确认这一步", 28)]
    if page.subtitle:
        return wrapped(c, page.subtitle)
    if page.screen == "timeup":
        return [*wrapped(c, page.prompt or "看看这一步好了没有。", 28, 1), ("好了就说“好了”，或点下一步。", 28)]
    return wrapped(c, page.todo)


# 浅色整屏


def exit_pill(c: Canvas) -> Button:
    x, y, w, h = 548, 20, 68, 44
    c.outline(x, y, w, h, h // 2, LINE, WHITE, 2)
    c.center_text(x + w // 2, y + h // 2 - middle(22), "退出", INK, 22)
    # 触摸区域比画出来的大，覆盖右上角。
    return Button("exit", 532, 0, 108, 80)


def chip(c: Canvas, x: int, y: int, label: str, ok: bool) -> int:
    w = 20 + 12 + 10 + c.measure(label, 24) + 20
    c.outline(x, y, w, 52, 26, LINE, WHITE, 2)
    c.circle(x + 26, y + 26, 6, GREEN if ok else MUTED)
    c.text(x + 42, y + 26 - middle(24), label, INK, 24)
    return w


def draw_idle(c: Canvas, page: Page) -> list[Button]:
    c.fill(PAPER)
    logo(c)
    c.text(LEFT, 140, "在手机上选一道菜", INK, 52, bold=True)
    paragraph(c, page.toast or page.subtitle or "点“用松果 CAM 做”，这里就会开始陪你做。", 222, GREY, 28, 2)
    x = LEFT
    for label, ok in page.chips:
        x += chip(c, x, 396, label, ok) + 12
    return [exit_pill(c)]


def draw_done(c: Canvas, page: Page) -> list[Button]:
    c.fill(PAPER)
    stopped = page.variant != "completed"
    (stop_badge if stopped else check_badge)(c, LEFT, 104)
    if stopped:
        title, sub, more = "这次做菜已结束", "记得关火。想再做一次，在手机上重新开始。", ""
    else:
        title = f"{page.dish}做好了" if page.dish else "做好了"
        sub = (f"{page.count} 步都完成了。" if page.count else "步骤都完成了。") + "趁热吃，记得关火。"
        more = "想记下这次的味道，在手机上打个分。"
    size = 60 if c.measure(title, 60) <= RIGHT - LEFT else 44
    c.text(LEFT, 210, c.fit(title, size, RIGHT - LEFT), INK, size, bold=True)
    paragraph(c, sub, 300, GREY, 28, 2)
    paragraph(c, page.toast or page.subtitle or more, 420, GREY, 24, 1)
    return [exit_pill(c)]


def draw_notice(c: Canvas, page: Page) -> list[Button]:
    """开不了或语音程序停了。只有退出，语音程序意外退出时允许重启一次。"""
    c.fill(PAPER)
    logo(c)
    alert_badge(c, LEFT, 104)
    size = 44 if c.measure(page.heading, 44) <= RIGHT - LEFT else 32
    top = 200
    for row in c.wrap(page.heading, size, RIGHT - LEFT, 2):
        c.text(LEFT, top, row, INK, size, bold=True)
        top += size + 12
    top += 8
    paragraph(c, page.detail, top, GREY, 26, max(1, (BUTTON_Y - 12 - top) // 36), gap=10)
    restart = "restart" in page.buttons
    w = 168 if restart else RIGHT - LEFT
    c.outline(LEFT, BUTTON_Y, w, BUTTON_H, BUTTON_H // 2, LINE, WHITE, 2)
    c.center_text(LEFT + w // 2, BUTTON_Y + BUTTON_H // 2 - middle(30), "退出", INK, 30, bold=True)
    found = [Button("exit", LEFT, BUTTON_Y, w, BUTTON_H)]
    if restart:
        x = LEFT + 184
        found.append(button(c, "restart", "重新启动语音", x, BUTTON_Y, RIGHT - x, BUTTON_H, CORAL))
    return found


SCREENS = {"idle": draw_idle, "done": draw_done, "notice": draw_notice}


def draw(c: Canvas, page: Page) -> list[Button]:
    """画一屏，返回这一屏可以点的按钮。"""
    return apart(SCREENS.get(page.screen, draw_live)(c, page))
