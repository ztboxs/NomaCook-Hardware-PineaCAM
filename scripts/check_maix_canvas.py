#!/usr/bin/env python3
"""板上自检：MaixPy 画出来的底板、按钮和文字，像素和设计的是不是一样。

    python3 scripts/check_maix_canvas.py

只在内存里画图，不开显示、触摸和摄像头，可以在别的程序运行时跑。用正式的 MaixCanvas 画每一屏，
逐像素检查，打印通过，或不一致的坐标和值（像素写成 R,G,B,A）。有不一致时退出码是 1。
"""

from __future__ import annotations

import sys
import time
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "cam_app"), str(ROOT / "scripts")]

from nomacook_page.canvas import HEIGHT, SIZES, UNDER, WIDTH, Color  # noqa: E402
from nomacook_page.maix_device import MaixCanvas, load_fonts  # noqa: E402
from nomacook_page.screens import BUTTON_H, CORAL, INK, WHITE, draw  # noqa: E402
from render_cam_pages import NOW, samples  # noqa: E402

ROUND_HEIGHTS = (3, 4, 5, 6, 7, 8, 26, 27, 38, 44, 45, BUTTON_H)


class Shapes(MaixCanvas):
    """只画底板和按钮，不画字；记下用到的颜色。"""

    def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        super().__init__(*args, **kwargs)
        self.used: dict[Color, int] = {}

    def _color(self, color: Color):  # noqa: ANN202
        self.used.setdefault(color, len(self.used) + 1)
        return super()._color(color)

    def text(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        pass


class Numbered(Shapes):
    """同样的画法，每种颜色换成一个编号色，得到每个像素该是哪种颜色。"""

    def _color(self, color: Color):  # noqa: ANN202
        number = self.used.setdefault(color, len(self.used) + 1)
        return self.mod.Color.from_rgba(number, 0, 0, 1.0)


class Texts(MaixCanvas):
    """照常画，记下文字颜色。"""

    def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        super().__init__(*args, **kwargs)
        self.inks: set[Color] = set()

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        if s:
            self.inks.add(color)
        super().text(x, y, s, color, size, bold)


def memory(color: Color) -> int:
    """这种颜色在 BGRA8888 图里的 32 位值。"""
    r, g, b = color
    return b | g << 8 | r << 16 | 255 << 24


def shown(value: int) -> str:
    return f"{value >> 16 & 255},{value >> 8 & 255},{value & 255},{value >> 24}"


def split(value: int) -> tuple[int, int, int, int]:
    return value & 255, value >> 8 & 255, value >> 16 & 255, value >> 24


def bulges(rows: list[list[bool]], x: int, y: int, w: int, h: int) -> str:
    """rows 里画到的像素是不是正好一个 w×h 的圆角矩形（左上角在 x,y）：不超出、不缺边、两端圆滑。"""
    spans = {i: [j for j, on in enumerate(row) if on] for i, row in enumerate(rows) if any(row)}
    if not spans:
        return "什么都没画出来"
    top, bottom = min(spans), max(spans)
    left, right = min(s[0] for s in spans.values()), max(s[-1] for s in spans.values())
    if top < y or left < x or bottom > y + h - 1 or right > x + w - 1:
        return f"超出 {w}×{h}：实际占 {right - left + 1}×{bottom - top + 1}"
    if (left, top, right, bottom) != (x, y, x + w - 1, y + h - 1):
        return f"不到 {w}×{h}：实际占 {right - left + 1}×{bottom - top + 1}"
    insets = []
    for i in range(y, y + h):
        s = spans.get(i, [])
        if not s or s[-1] - s[0] + 1 != len(s) or s[0] - x != x + w - 1 - s[-1]:
            return f"第 {i - y} 行中间有缺口，或左右不对称"
        insets.append(s[0] - x)
    half = insets[: (h + 1) // 2]
    if insets != insets[::-1] or half != sorted(half, reverse=True) or half[-1] != 0:
        return "圆角不圆滑，或上下不对称"
    if h >= 5 and insets.count(0) < 3:
        return "两端正中凸出一个尖"
    return ""


class Check:
    def __init__(self, image, fonts) -> None:  # noqa: ANN001
        self.image, self.fonts = image, fonts
        self.problems: list[str] = []
        self.notes: list[str] = []

    def canvas(self, kind=MaixCanvas):  # noqa: ANN001, ANN201
        return kind(self.image, self.fonts, overlay=True)

    def pixels(self, canvas) -> array:  # noqa: ANN001
        if canvas.failed is not None:
            raise canvas.failed
        values = array("I", bytes(canvas.img.to_bytes()))
        if len(values) != WIDTH * HEIGHT:
            raise RuntimeError(f"BGRA 图应有 {WIDTH * HEIGHT} 个像素，实际 {len(values)}")
        return values

    def differ(self, name: str, values: array, wanted, total: int | None = None) -> None:  # noqa: ANN001
        """wanted：[(下标, 应该是)]，只报第一处和总数。"""
        if wanted:
            i, want = wanted[0]
            self.problems.append(
                f"{name}：({i % WIDTH},{i // WIDTH}) 应该是 {want}，实际 {shown(values[i])}，共 {total or len(wanted)} 种不一致"
            )

    def shapes(self, name: str, paint) -> array:  # noqa: ANN001
        """底板和按钮：每个像素都正好是最后画上去的那种颜色，没画到的是全透明。"""
        real, plan = self.canvas(Shapes), self.canvas(Numbered)
        paint(real)
        paint(plan)
        values, numbers = self.pixels(real), self.pixels(plan)
        colors = {memory((number, 0, 0)): memory(color) for color, number in plan.used.items()}
        colors[0] = 0
        pairs = set(zip(numbers, values))
        wrong = {pair for pair in pairs if colors.get(pair[0]) != pair[1]}
        if wrong:
            i = next(i for i, pair in enumerate(zip(numbers, values)) if pair in wrong)
            self.differ(name, values, [(i, shown(colors.get(numbers[i], 0)))], len(wrong))
        return values

    def texts(self, name: str, paint, bare: array) -> None:  # noqa: ANN001
        """文字：只落在底板上（落在全透明处会有黑边），颜色在底板和文字颜色之间；整屏只有全透明和不透明。"""
        canvas = self.canvas(Texts)
        paint(canvas)
        values = self.pixels(canvas)
        inks = [split(memory(color)) for color in canvas.inks]
        pairs = {pair for pair in set(zip(bare, values)) if pair[0] != pair[1]}
        wrong = set()
        for old, new in pairs:
            o, n = split(old), split(new)
            between = any(all(min(a, c) - 1 <= b <= max(a, c) + 1 for a, b, c in zip(o, n, ink)) for ink in inks)
            if o[3] == 0 or n[3] != 255 or not between:
                wrong.add((old, new))
        if wrong:
            i = next(i for i, pair in enumerate(zip(bare, values)) if pair in wrong)
            self.differ(f"{name} 的文字", values, [(i, f"在底板 {shown(bare[i])} 和文字颜色之间")], len(wrong))
        if inks and not {memory(color) for color in canvas.inks} & set(values):
            self.problems.append(f"{name} 的文字：没有一个像素是文字本来的颜色")

    def pages(self) -> None:
        spent = {}
        for name, controller in samples().items():
            page = controller.page(NOW)

            def paint(canvas, page=page) -> None:  # noqa: ANN001
                draw(canvas, page)

            self.texts(name, paint, self.shapes(name, paint))
            start = time.perf_counter()
            for _ in range(3):
                paint(self.canvas())
            spent[name] = (time.perf_counter() - start) / 3 * 1000
        slowest = max(spent, key=spent.__getitem__)
        self.notes.append(
            f"画一屏（建图加绘制，不含推屏）平均 {sum(spent.values()) / len(spent):.1f} ms，最慢 {slowest} {spent[slowest]:.1f} ms"
        )

    def panels(self) -> None:
        """叠在别的颜色上的圆角卡片和带描边的按钮。"""

        def paint(canvas) -> None:  # noqa: ANN001
            canvas.rect(0, 0, WIDTH, 200, CORAL)
            canvas.round_rect(20, 150, 200, 100, 14, INK)
            canvas.outline(240, 150, 200, 84, 42, WHITE, INK)

        self.shapes("卡片和描边", paint)

    def edges(self) -> None:
        """矩形的边正好在该在的位置，越界的部分裁掉、不报错。"""
        color = INK
        for x, y, w, h in ((10, 20, 30, 40), (5, 5, 1, 9), (600, 460, 100, 90), (-20, -10, 50, 30)):
            canvas = self.canvas()
            canvas.rect(x, y, w, h, color)
            if canvas.failed is not None:
                self.problems.append(f"矩形 {x},{y},{w},{h}：画不出来，{canvas.failed}")
                continue
            values = self.pixels(canvas)
            want = memory(color)
            wrong = [
                (i, shown(want if inside else 0))
                for i, value in enumerate(values)
                for inside in [x <= i % WIDTH < x + w and y <= i // WIDTH < y + h]
                if value != (want if inside else 0)
            ]
            self.differ(f"矩形 {x},{y},{w},{h}", values, wrong)

    def rounds(self) -> None:
        """圆角条和按钮的两端：不比条身高，不鼓、不缺。"""
        for h in ROUND_HEIGHTS:
            canvas = self.canvas()
            canvas.round_rect(20, 30, 120, h, h, INK)
            values = self.pixels(canvas)
            rows = [[value != 0 for value in values[i * WIDTH : i * WIDTH + 160]] for i in range(h + 60)]
            found = bulges(rows, 20, 30, 120, h)
            if found:
                self.problems.append(f"高 {h} 的圆角条：{found}")

    def strings(self) -> None:
        """string_size 量的宽度盖得住画出来的字；字顶离 y 多远只记下来，和电脑渲染的 PNG 对照。"""
        tops = []
        for size in SIZES:
            canvas = self.canvas()
            canvas.text(40, 100, "做菜，2分", WHITE, size)
            inked = [i for i, value in enumerate(self.pixels(canvas)) if value]
            if not inked:
                self.problems.append(f"字号 {size}：什么都没画出来")
                continue
            left, right = min(i % WIDTH for i in inked), max(i % WIDTH for i in inked)
            top, bottom = inked[0] // WIDTH - 100, inked[-1] // WIDTH - 100
            width = canvas.measure("做菜，2分", size)
            if left < 40 or right > 40 + width:
                self.problems.append(f"字号 {size}：量出来宽 {width}，实际画在 x={left}–{right}（从 40 起）")
            tops.append(f"{size}:{top}–{bottom}")
        self.notes.append("字形上下沿离 y 的距离（字号:上–下）" + "  ".join(tops))

    def single_layer(self) -> None:
        """单层退路：整屏填色没有漏掉的像素；小图放大后左右、上下、红蓝都没有反。"""
        canvas = MaixCanvas(self.image, self.fonts)
        canvas.fill(UNDER)
        if bytes(canvas.img.to_bytes()) != bytes(UNDER) * (WIDTH * HEIGHT):
            self.problems.append("单层：整屏深色底有像素不对")
        corners = {(0, 0): (200, 10, 20), (1, 0): (10, 200, 20), (0, 1): (20, 10, 200), (1, 1): (90, 90, 90)}
        half = b"".join(bytes(corners[x // 128, y // 96]) for y in range(192) for x in range(256))
        big = self.image.from_bytes(256, 192, self.image.Format.FMT_RGB888, half).resize(WIDTH, HEIGHT)
        data = bytes(big.to_bytes())
        for (right, bottom), want in corners.items():
            i = ((HEIGHT - 1) * bottom * WIDTH + (WIDTH - 1) * right) * 3
            if tuple(data[i : i + 3]) != want:
                self.problems.append(f"单层：放大后的角 ({right},{bottom}) 应该是 {want}，实际 {tuple(data[i:i + 3])}")

    def run(self) -> list[str]:
        for step in (self.edges, self.rounds, self.panels, self.pages, self.strings, self.single_layer):
            try:
                step()
            except Exception as exc:
                self.problems.append(f"{step.__name__} 没跑完：{type(exc).__name__}: {exc}")
        return self.problems


def main() -> int:
    from maix import image  # 只用 image：不建 Display、TouchScreen、Camera

    check = Check(image, load_fonts(image))
    problems = check.run()
    for note in check.notes:
        print(note)
    for problem in problems:
        print("不一致：" + problem)
    print(f"没通过，{len(problems)} 处不一致" if problems else "通过：每块卡片、按钮和文字的像素都和设计一致，没有半透明，圆角不鼓")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
