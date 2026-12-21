"""CAM 取景式页面的效果图（只出图，不改板上代码）。需要 Pillow 和思源黑体。

底层是摄像头画面（这里用 Pillow 画的示意厨房，无人物、无真实照片），上面盖一层半透明界面。
板上做法：画面走显示第 0 层，界面走 MaixPy `Display.add_channel()` 开的 BGRA8888 叠加层，
由 VO 硬件按每个像素的 alpha 混合；这里用 Pillow 的 alpha_composite 模拟同样的效果。

    python scripts/render_viewfinder_mockups.py --font /path/SourceHanSansCN-Regular.otf --out docs/cam-page/viewfinder
"""

from __future__ import annotations

import argparse
import math
import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 640, 480
INK = (52, 54, 77)
WHITE = (255, 255, 255)
CORAL = (224, 122, 95)
TIMEUP = (216, 106, 78)
GREEN = (107, 159, 122)
AMBER = (233, 180, 76)
PEACH = (251, 230, 214)
CORAL_DARK = (196, 92, 74)
LEFT, RIGHT = 24, 616

# 半透明的程度（0–255）。板上叠加层每个像素自带 alpha，取值相同。
BAR = 176  # 顶部步骤条、底部按钮底：约 69%
PANEL = 168  # 字幕底：约 66%
SCRIM = 205  # 断网等需要处理的状态：约 80%，画面仍隐约可见


# 示意厨房（代替摄像头画面）


def kitchen() -> Image.Image:
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    # 墙和瓷砖
    for y in range(0, 170):
        t = y / 170
        d.line([(0, y), (W, y)], fill=(int(226 - 18 * t), int(220 - 18 * t), int(206 - 20 * t)))
    for y in range(0, 170, 34):
        d.line([(0, y), (W, y)], fill=(198, 192, 178), width=2)
        off = 0 if (y // 34) % 2 == 0 else 34
        for x in range(-off, W, 68):
            d.line([(x, y), (x, y + 34)], fill=(198, 192, 178), width=2)
    # 台面（透视：近处宽）
    d.polygon([(0, 170), (W, 170), (W, H), (0, H)], fill=(168, 132, 98))
    for i in range(14):
        y = 176 + i * 22
        d.line([(0, y), (W, y + 4)], fill=(158, 122, 90), width=1)
    d.rectangle([0, 166, W, 176], fill=(120, 92, 70))
    # 灶台
    d.rounded_rectangle([96, 196, 548, 452], radius=18, fill=(34, 35, 40))
    d.rounded_rectangle([104, 204, 540, 444], radius=14, fill=(46, 47, 54))
    for cx in (228, 420):
        for r, c in ((92, (58, 60, 68)), (78, (40, 41, 47)), (34, (70, 72, 80))):
            d.ellipse([cx - r, 330 - r * 0.62, cx + r, 330 + r * 0.62], outline=c, width=4)
    # 左：炒锅里的鸡蛋
    d.ellipse([132, 268, 330, 392], fill=(22, 22, 26))
    d.ellipse([142, 274, 320, 382], fill=(52, 52, 58))
    d.ellipse([150, 280, 312, 374], fill=(66, 66, 72))
    rng = random.Random(7)
    for _ in range(9):
        x, y = rng.randint(170, 280), rng.randint(296, 350)
        d.ellipse([x, y, x + rng.randint(26, 42), y + rng.randint(16, 26)], fill=(246, 206, 92))
        d.ellipse([x + 6, y + 4, x + 18, y + 11], fill=(252, 232, 150))
    d.polygon([(300, 318), (420, 268), (428, 278), (308, 332)], fill=(30, 30, 34))  # 锅柄
    # 右：汤锅
    d.ellipse([354, 262, 496, 348], fill=(150, 154, 160))
    d.rectangle([354, 300, 496, 384], fill=(140, 144, 150))
    d.ellipse([354, 342, 496, 420], fill=(128, 132, 138))
    d.ellipse([362, 268, 488, 336], fill=(96, 70, 52))
    d.ellipse([376, 278, 474, 326], fill=(176, 74, 54))  # 番茄汤底
    d.rectangle([338, 300, 356, 312], fill=(110, 114, 120))
    d.rectangle([494, 300, 512, 312], fill=(110, 114, 120))
    # 右侧砧板和番茄
    d.rounded_rectangle([560, 210, 660, 330], radius=10, fill=(214, 180, 130))
    for x, y in ((586, 236), (612, 262), (584, 288)):
        d.ellipse([x, y, x + 30, y + 26], fill=(208, 62, 48))
        d.ellipse([x + 8, y + 6, x + 22, y + 18], fill=(236, 120, 96))
    # 左侧碗
    d.ellipse([-20, 228, 70, 290], fill=(236, 236, 230))
    d.ellipse([-12, 234, 62, 270], fill=(248, 220, 150))
    # 像摄像头拍的：轻微模糊、暗角和噪点
    img = img.filter(ImageFilter.GaussianBlur(0.8))
    vignette = Image.new("L", (W, H))
    vd = ImageDraw.Draw(vignette)
    for i in range(60):
        vd.ellipse([-120 + i * 2, -100 + i * 2, W + 120 - i * 2, H + 100 - i * 2], fill=int(i * 1.6))
    img = Image.composite(img, Image.new("RGB", (W, H), (20, 20, 24)), vignette.point(lambda v: 160 + v // 1.2))
    noise = Image.effect_noise((W, H), 6).convert("RGB")
    return Image.blend(img, noise, 0.04)


# 叠加层的画法


class Layer:
    def __init__(self, font_path: str) -> None:
        self.img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        self.d = ImageDraw.Draw(self.img)
        self.font_path = font_path
        self._fonts: dict[int, ImageFont.FreeTypeFont] = {}

    def font(self, size: int) -> ImageFont.FreeTypeFont:
        if size not in self._fonts:
            self._fonts[size] = ImageFont.truetype(self.font_path, size)
        return self._fonts[size]

    def measure(self, s: str, size: int) -> int:
        return int(self.d.textlength(s, font=self.font(size)))

    def text(self, x: int, y: int, s: str, color, size: int, bold: bool = False, alpha: int = 255) -> None:  # noqa: ANN001
        fill = (*color, alpha)
        self.d.text((x, y), s, font=self.font(size), fill=fill)
        if bold:  # 板上没有粗体字形，用错开 1 像素重画模拟，效果图照做
            self.d.text((x + 1, y), s, font=self.font(size), fill=fill)

    def center(self, cx: int, y: int, s: str, color, size: int, bold: bool = False) -> None:  # noqa: ANN001
        self.text(cx - self.measure(s, size) // 2, y, s, color, size, bold)

    def box(self, x0: int, y0: int, x1: int, y1: int, color, alpha: int, r: int = 0) -> None:  # noqa: ANN001
        if r:
            self.d.rounded_rectangle([x0, y0, x1, y1], radius=r, fill=(*color, alpha))
        else:
            self.d.rectangle([x0, y0, x1, y1], fill=(*color, alpha))

    def ring(self, x0: int, y0: int, x1: int, y1: int, color, alpha: int, r: int, width: int = 2) -> None:  # noqa: ANN001
        self.d.rounded_rectangle([x0, y0, x1, y1], radius=r, outline=(*color, alpha), width=width)

    def dot(self, cx: int, cy: int, r: int, color, alpha: int = 255) -> None:  # noqa: ANN001
        self.d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(*color, alpha))

    def wrap(self, s: str, size: int, width: int, lines: int) -> list[str]:
        rows, cur = [], ""
        for i, ch in enumerate(s):
            if self.measure(cur + ch, size) <= width:
                cur += ch
                continue
            if ch in "，。、；：！？" and len(cur) > 1:
                rows.append(cur[:-1])
                cur = cur[-1] + ch
            else:
                rows.append(cur)
                cur = ch
            if len(rows) == lines:
                last = rows[-1]
                while self.measure(last + "…", size) > width:
                    last = last[:-1]
                rows[-1] = last + "…"
                return rows
            del i
        if cur:
            rows.append(cur)
        return rows[:lines]


# 部件


def exit_pill(layer: Layer, dark: bool = True) -> None:
    x, y, w, h = 548, 18, 68, 44
    layer.box(x, y, x + w, y + h, INK if dark else WHITE, 150 if dark else 220, h // 2)
    layer.ring(x, y, x + w, y + h, WHITE, 140, h // 2)
    layer.center(x + w // 2, y + 6, "退出", WHITE if dark else INK, 22)


def chevron(layer: Layer, cx: int, cy: int, up: bool, color=WHITE) -> None:  # noqa: ANN001
    s = 9 if up else -9
    layer.d.line([(cx - 11, cy + s / 2), (cx, cy - s / 2), (cx + 11, cy + s / 2)], fill=(*color, 255), width=4)


def fold_button(layer: Layer, expanded: bool) -> None:
    """收起/展开：像手机相机的参数开关，放在退出左边，触摸区 72×80。"""
    x, y, w, h = 436, 18, 100, 44
    layer.box(x, y, x + w, y + h, INK, 150, h // 2)
    layer.ring(x, y, x + w, y + h, WHITE, 140, h // 2)
    chevron(layer, x + 26, y + 23, up=expanded)
    layer.text(x + 46, y + 6, "收起" if expanded else "展开", WHITE, 22)


BAR_H = 110
BUTTON_Y, BUTTON_H = 384, 84  # 热区向上多收 8px，从 376 起
PANEL_TOP = 228  # 三行字幕的字形下沿在 358，离热区 18px


def top_bar(layer: Layer, step: str, title: str, done: int, count: int, color=INK, alpha: int = BAR) -> None:  # noqa: ANN001
    layer.box(0, 0, W, BAR_H, color, alpha)
    layer.text(LEFT, 12, step, WHITE, 22)
    title_size = 36 if layer.measure(title, 36) <= 400 else 30
    layer.text(LEFT, 40, title, WHITE, title_size, bold=True)
    gap = 6
    seg = (W - 2 * LEFT - gap * (count - 1)) / count
    for i in range(count):
        x = round(LEFT + i * (seg + gap))
        layer.box(x, 100, x + round(seg), 104, CORAL if i < done else WHITE, 255 if i < done else 70, 2)


def status_chip(layer: Layer, y: int, text: str, dot) -> int:  # noqa: ANN001
    w = 26 + layer.measure(text, 24) + 20
    layer.box(LEFT, y, LEFT + w, y + 38, INK, 190, 19)
    layer.dot(LEFT + 16, y + 19, 6, dot)
    layer.text(LEFT + 28, y + 5, text, WHITE, 24)
    return w


def subtitle_panel(layer: Layer, text: str, top: int, bg=INK, alpha: int = PANEL) -> None:  # noqa: ANN001
    rows = layer.wrap(text, 30, RIGHT - LEFT - 32, 3)
    bottom = top + 16 + len(rows) * 40
    layer.box(LEFT - 8, top, RIGHT + 8, bottom, bg, alpha, 18)
    for i, row in enumerate(rows):
        layer.text(LEFT + 10, top + 10 + i * 40, row, WHITE, 30)


def buttons(layer: Layer, confirm_style: str = "fill", bg=INK) -> None:  # noqa: ANN001
    y, h = BUTTON_Y, BUTTON_H
    layer.box(LEFT, y, LEFT + 168, y + h, bg, BAR, h // 2)
    layer.ring(LEFT, y, LEFT + 168, y + h, WHITE, 170, h // 2)
    layer.box(LEFT + 50, y + 29, LEFT + 56, y + 55, WHITE, 255, 3)
    layer.box(LEFT + 63, y + 29, LEFT + 69, y + 55, WHITE, 255, 3)
    layer.text(LEFT + 80, y + 20, "暂停", WHITE, 30, bold=True)
    x = LEFT + 184
    if confirm_style == "fill":
        layer.box(x, y, RIGHT, y + h, CORAL, 232, h // 2)
        color = WHITE
    else:
        layer.box(x, y, RIGHT, y + h, WHITE, 240, h // 2)
        color = INK
    layer.center((x + RIGHT) // 2, y + 18, "这一步好了", color, 32, bold=True)


# 页面


STEP = "第 2 / 5 步 · 番茄炒蛋"
TITLE = "炒鸡蛋并盛出"
LONG = "好的，鸡蛋已经盛出来了，放在旁边的盘子里备用。下一步是炒番茄，先把两个番茄切成小块，锅里留一点底油。"


def expanded_speaking(layer: Layer) -> None:
    top_bar(layer, STEP, TITLE, 2, 5)
    fold_button(layer, True)
    exit_pill(layer)
    status_chip(layer, PANEL_TOP - 46, "在说", CORAL)
    subtitle_panel(layer, LONG, PANEL_TOP)
    buttons(layer)


def expanded_listening(layer: Layer) -> None:
    top_bar(layer, STEP, TITLE, 2, 5)
    fold_button(layer, True)
    exit_pill(layer)
    status_chip(layer, BUTTON_Y - 56, "在听 · 说“好了”进入下一步", GREEN)
    buttons(layer)


def collapsed(layer: Layer) -> None:
    # 只留左上角步骤角标（带在说/在听圆点）和右上角「展开」。
    corner_badge(layer, "2 / 5", CORAL)
    fold_button(layer, False)


def corner_badge(layer: Layer, text: str, dot) -> None:  # noqa: ANN001
    w = 18 + 14 + layer.measure(text, 26) + 18
    layer.box(16, 18, 16 + w, 62, INK, 150, 22)
    layer.dot(36, 40, 7, dot)
    layer.text(50, 22, text, WHITE, 26, bold=True)


def timer_collapsed(layer: Layer) -> None:
    # 计时会持续几分钟：弹出后允许再收起，角标改显示倒计时，到点再弹出「时间到」。
    corner_badge(layer, "3 / 5 · 计时 02:30", GREEN)
    fold_button(layer, False)


def timer(layer: Layer) -> None:
    top_bar(layer, "第 3 / 5 步 · 番茄炒蛋", "炒番茄", 2, 5)
    fold_button(layer, True)
    exit_pill(layer)
    layer.box(200, 118, 440, 212, INK, 190, 22)
    layer.center(320, 122, "计时中", WHITE, 22)
    layer.center(320, 140, "02:30", WHITE, 56, bold=True)
    subtitle_panel(layer, "计时开始了，两分半。番茄炒软出汁就差不多了，这期间别让它粘锅，火别太大，翻炒几下就好。", PANEL_TOP)
    buttons(layer, "outline")


def timeup(layer: Layer) -> None:
    layer.box(0, 0, W, 196, TIMEUP, 222)
    layer.text(LEFT, 18, "第 3 / 5 步 · 炒番茄", WHITE, 22)
    exit_pill(layer)
    d = layer.d
    d.ellipse([LEFT + 14, 82, LEFT + 58, 126], fill=(*WHITE, 255))
    d.rectangle([LEFT + 14, 104, LEFT + 58, 128], fill=(*WHITE, 255))
    d.rounded_rectangle([LEFT + 6, 124, LEFT + 66, 134], radius=5, fill=(*WHITE, 255))
    d.ellipse([LEFT + 30, 134, LEFT + 42, 146], fill=(*WHITE, 255))
    layer.text(LEFT + 90, 54, "时间到", WHITE, 88, bold=True)
    subtitle_panel(layer, "时间到了。看看番茄是不是已经软了、出汁了，好了就告诉我。", PANEL_TOP, TIMEUP, 200)
    buttons(layer, "light", TIMEUP)


def offline(layer: Layer) -> None:
    layer.box(0, 0, W, H, INK, SCRIM)
    layer.text(LEFT, 26, "番茄炒蛋 · 停在第 2 / 5 步", (200, 200, 210), 22)
    exit_pill(layer)
    layer.dot(LEFT + 40, 150, 40, PEACH)
    layer.box(LEFT + 36, 128, LEFT + 44, 158, CORAL_DARK, 255, 4)
    layer.dot(LEFT + 40, 169, 5, CORAL_DARK)
    layer.text(LEFT, 206, "网络断了", WHITE, 52, bold=True)
    layer.text(LEFT, 284, "先关小火。网络恢复后会回到这一步，", (225, 225, 232), 28)
    layer.text(LEFT, 324, "也可以在手机上继续。", (225, 225, 232), 28)
    layer.dot(LEFT + 8, 432, 7, CORAL)
    layer.text(LEFT + 26, 418, "正在重新连接…", (225, 225, 232), 24)


def corner_marks(layer: Layer) -> None:
    """取景角标贴着屏幕四角：画面全屏、不裁边，屏幕四角就是实际拍摄范围。"""
    for size, thick, color, alpha in ((58, 8, INK, 150), (56, 6, WHITE, 255)):
        for right in (False, True):
            for bottom in (False, True):
                x, y = W - size if right else 0, H - thick if bottom else 0
                layer.box(x, y, x + size - 1, y + thick - 1, color, alpha)
                x, y = W - thick if right else 0, H - size if bottom else 0
                layer.box(x, y, x + thick - 1, y + size - 1, color, alpha)


def placement(layer: Layer) -> None:
    corner_marks(layer)
    fold_button(layer, True)
    exit_pill(layer)
    text = "锅和操作台都要在画面里，摆好后在手机上点开始"
    half = layer.measure(text, 22) // 2 + 16
    layer.box(W // 2 - half, 428, W // 2 + half, 466, INK, PANEL, 19)
    layer.center(W // 2, 432, text, WHITE, 22)


def placement_collapsed(layer: Layer) -> None:
    corner_marks(layer)
    fold_button(layer, False)


PAGES = {
    "1-expanded-speaking": (expanded_speaking, "展开·在说：步骤条、3 行字幕、两个按钮（默认）"),
    "2-expanded-listening": (expanded_listening, "展开·在听：没有字幕时只有一行状态，中间全是画面"),
    "3-collapsed": (collapsed, "收起：只留步骤角标（圆点=在说/在听）和「展开」"),
    "4-timer": (timer, "计时中：收起时开始计时也自动弹出"),
    "5-timer-collapsed": (timer_collapsed, "计时中再收起：角标显示倒计时，到点弹出时间到"),
    "6-timeup": (timeup, "时间到：必弹、不能收起，珊瑚色顶栏"),
    "7-offline": (offline, "断网：必弹，整屏压暗，画面隐约可见"),
    "8-placement": (placement, "摆放确认：取景器，四角角标就是实际拍摄范围"),
    "9-placement-collapsed": (placement_collapsed, "摆放确认收起：只留角标和「展开」"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--font", required=True, help="SourceHanSansCN-Regular.otf 的路径")
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "docs" / "cam-page" / "viewfinder"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    background = kitchen()
    background.save(out / "0-camera-only.png")
    shots = []
    for name, (page, caption) in PAGES.items():
        layer = Layer(args.font)
        page(layer)
        shot = Image.alpha_composite(background.convert("RGBA"), layer.img).convert("RGB")
        shot.save(out / f"{name}.png")
        shots.append((shot, name, caption))
        print(f"{name}.png")
    # 总览：2 列，每张下面一行说明（说明不在屏幕上）
    cols, gap, cap = 2, 16, 68
    rows = math.ceil(len(shots) / cols)
    sheet = Image.new("RGB", (cols * W + (cols - 1) * gap, rows * (H + cap) + (rows - 1) * gap), (255, 255, 255))
    pen = ImageDraw.Draw(sheet)
    font = ImageFont.truetype(args.font, 21)
    for i, (shot, name, caption) in enumerate(shots):
        x, y = (i % cols) * (W + gap), (i // cols) * (H + cap + gap)
        sheet.paste(shot, (x, y))
        pen.text((x + 4, y + H + 6), f"{name}.png", font=font, fill=(120, 120, 130))
        pen.text((x + 4, y + H + 36), caption, font=font, fill=(50, 50, 60))
    sheet.save(out / "overview.png")


if __name__ == "__main__":
    main()
