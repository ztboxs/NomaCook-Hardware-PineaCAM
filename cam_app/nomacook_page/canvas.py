"""绘制接口。屏幕页面只用这里的几个基本操作，板上由 MaixPy 实现，电脑上由 Pillow 实现。

基本操作：fill、rect、text、measure。圆角、圆、描边和换行都由它们组合，两种实现画出来的形状逐像素一致。

取景式页面的画布一开始是全透明的，没画到的地方露出摄像头画面；画上去的颜色直接替换该处像素。
颜色都不透明，只有磨砂玻璃 glass 例外：画布上是一块浓度一致的半透明白，位置记在 panes 里，显示底层时把
那几块画面模糊掉（blur）。没有界面层可用时，画布一开始就是取景画面（没有画面是深色底 UNDER）。
"""

from __future__ import annotations

import math
from bisect import bisect_right
from functools import lru_cache
from typing import Any

WIDTH, HEIGHT = 640, 480
FONT = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
NO_LINE_START = "，。、；：！？）」』”’…,.;:!?)"
# 页面用到的全部字号。MaixPy 每个字号单独载入一次。
SIZES = (22, 24, 26, 28, 30, 32, 36, 44, 52, 60, 88)

Color = tuple[int, int, int]

UNDER: Color = (52, 54, 77)  # 没有画面时的深色底
FROST = 158  # 磨砂玻璃上白色的不透明度（0–255），约 62%
SOFTEN = 6  # 模糊：把画面缩小到几分之一再放大回来

Pane = tuple[int, int, int, int, int]  # 一块玻璃：x、y、w、h、圆角半径


def baseline(size: int) -> int:
    """文字的 y 是行顶，基线在它下面这么多（思源黑体的 ascent）。"""
    return round(size * 1.16)


def middle(size: int) -> int:
    """汉字和数字的中线在行顶下面多少，用来上下居中。"""
    return round(size * 0.8)


def round_rows(w: int, h: int, r: float) -> list[tuple[int, int, int]]:
    """圆角矩形按行拆成互不重叠的横条：[(两边各缩进多少, 从第几行起, 几行)]。"""
    r = min(r, w / 2, h / 2)
    insets = [round(r - math.sqrt(r * r - (r - i - 0.5) ** 2)) for i in range(int(r))]
    rows, start = [], 0
    for i, inset in enumerate(insets):
        if i + 1 == len(insets) or insets[i + 1] != inset:
            rows += [(inset, start, i + 1 - start), (inset, h - i - 1, i + 1 - start)]
            start = i + 1
    return rows + ([(0, start, h - 2 * start)] if h > 2 * start else [])


@lru_cache(maxsize=8)  # 每张画面都要用，玻璃位置却很少变
def pane_boxes(panes: tuple[Pane, ...], width: int, height: int) -> list[tuple[int, int, int, int, list[tuple[int, int, int, int]]]]:
    """玻璃在取景小图上的位置：[(x, y, w, h, 横条)]，横条是相对左上角的 (x, y, w, 几行)。

    小图的一格放大后盖住屏幕上好几行，每行圆角缩进不同，按其中缩得最多的算：整格都在玻璃里才模糊。"""
    found = []
    for x, y, w, h, r in panes:
        insets = {y + top + i: inset for inset, top, count in round_rows(w, h, r) for i in range(count)}
        rows: list[list[int]] = []
        for row in range(height):
            covered = [insets.get(line) for line in range(row * HEIGHT // height, ((row + 1) * HEIGHT - 1) // height + 1)]
            if None in covered:
                continue
            inset = max(covered)  # type: ignore[type-var]
            left, right = math.ceil((x + inset) * width / WIDTH), (x + w - inset) * width // WIDTH
            if rows and rows[-1][0] == left and rows[-1][2] == right - left:
                rows[-1][3] += 1
            elif right > left:
                rows.append([left, row, right - left, 1])
        if rows:
            left, top = min(part[0] for part in rows), rows[0][1]
            right, bottom = max(part[0] + part[2] for part in rows), rows[-1][1] + rows[-1][3]
            found.append((left, top, right - left, bottom - top, [(a - left, b - top, c, d) for a, b, c, d in rows]))
    return found


def frosted(picture, panes: tuple[Pane, ...], size: tuple[int, int]):  # noqa: ANN001, ANN201
    """玻璃底下的画面，和板上一样在 256×192 的小图上模糊再放大。返回 (模糊的画面, 哪里是玻璃)，都是 size 大小的
    PIL 图。电脑上渲染和合成录屏用。"""
    from PIL import Image

    small = picture.convert("RGB").resize((256, 192), Image.Resampling.BOX)
    for x, y, w, h, _ in pane_boxes(panes, *small.size):
        part = small.crop((x, y, x + w, y + h))
        soft = part.resize((max(2, w // SOFTEN), max(2, h // SOFTEN)), Image.Resampling.BOX)
        small.paste(soft.resize((w, h), Image.Resampling.BILINEAR), (x, y))
    return small.resize(size, Image.Resampling.BILINEAR), pane_mask(panes, size)


@lru_cache(maxsize=8)
def pane_mask(panes: tuple[Pane, ...], size: tuple[int, int]):  # noqa: ANN201
    from PIL import Image

    mask = Image.new("L", (256, 192), 0)
    for x, y, _, _, rows in pane_boxes(panes, *mask.size):
        for left, top, wide, count in rows:
            mask.paste(255, (x + left, y + top, x + left + wide, y + top + count))
    return mask.resize(size, Image.Resampling.BILINEAR)


class Canvas:
    width = WIDTH
    height = HEIGHT
    # 取景画面有没有并进这张图。None：画面不在这张图上（两层显示，或电脑上渲染）。
    picture: bool | None = None
    panes: tuple[Pane, ...] = ()  # 画过的磨砂玻璃

    # 由实现提供

    def fill(self, color: Color) -> None:
        raise NotImplementedError

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        raise NotImplementedError

    def frost(self, x: int, y: int, w: int, h: int) -> None:
        """一块半透明白，直接替换像素：不和已有像素混合，整块浓度才一致。"""
        raise NotImplementedError

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        raise NotImplementedError

    def measure(self, s: str, size: int) -> int:
        raise NotImplementedError

    def pixels(self) -> tuple[str, bytes]:
        """录屏用：每个像素的通道顺序（"BGRA" 是透明的界面层，"RGB" 是画面已经并进来的单层图）和像素。"""
        raise NotImplementedError

    # 组合

    def round_rect(self, x: int, y: int, w: int, h: int, r: float, color: Color) -> None:
        """逐行算圆角，边长相同的行并成一个矩形：不超出 w×h，两端不鼓。

        不用 MaixPy 的 draw_circle：直径是 2r+1，比条身高；而且只有正中一行画满半径，会凸出一个尖。
        """
        for inset, top, rows in round_rows(w, h, r):
            self.rect(x + inset, y + top, w - 2 * inset, rows, color)

    def glass(self, x: int, y: int, w: int, h: int, r: int) -> None:
        """磨砂玻璃底，上面用深色字。在同一处再画一次就是把上面的字擦掉。"""
        if (x, y, w, h, r) not in self.panes:
            self.panes += ((x, y, w, h, r),)
        for inset, top, rows in round_rows(w, h, r):
            self.frost(x + inset, y + top, w - 2 * inset, rows)

    def edged_text(self, x: int, y: int, s: str, color: Color, edge: Color, size: int, bold: bool = False) -> None:
        """描边字：先往八个方向各错开画一遍描边色，约 2px 宽，再画字。"""
        for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2), (-1, -1), (1, -1), (-1, 1), (1, 1)):
            self.text(x + dx, y + dy, s, edge, size, bold and dx > 0)  # 加粗只往右多一列
        self.text(x, y, s, color, size, bold)

    def circle(self, cx: int, cy: int, r: int, color: Color) -> None:
        self.round_rect(cx - r, cy - r, 2 * r + 1, 2 * r + 1, r + 0.5, color)

    def outline(self, x: int, y: int, w: int, h: int, r: int, color: Color, inside: Color, border: int = 2) -> None:
        self.round_rect(x, y, w, h, r, color)
        self.round_rect(x + border, y + border, w - 2 * border, h - 2 * border, r - border, inside)

    def thick_line(self, points: list[tuple[int, int]], color: Color, r: int) -> None:
        """用圆点连成粗线（MaixPy 没有可靠的粗线接口）。"""
        for (x1, y1), (x2, y2) in zip(points, points[1:]):
            steps = max(abs(x2 - x1), abs(y2 - y1), 1)
            for i in range(0, steps + 1, max(1, r // 2)):
                self.circle(round(x1 + (x2 - x1) * i / steps), round(y1 + (y2 - y1) * i / steps), r, color)
            self.circle(x2, y2, r, color)

    def fit(self, s: str, size: int, width: int) -> str:
        """一行放不下时截短并加省略号。"""
        if self.measure(s, size) <= width:
            return s
        # 二分找最多放得下几个字。板上量字很慢（每个字都要载入字形），逐字往回试会量几千字。
        kept = bisect_right(range(len(s)), width, lo=1, key=lambda n: self.measure(s[:n] + "…", size)) - 1
        return s[:kept] + "…"

    def wrap(self, s: str, size: int, width: int, max_lines: int) -> list[str]:
        """按宽度逐字换行，最多 max_lines 行，超出的截短加省略号。"""
        lines: list[str] = []
        current = ""
        for index, char in enumerate(s):
            if char == "\n":
                lines.append(current)
                current = ""
            elif self.measure(current + char, size) <= width:
                current += char
            elif char in NO_LINE_START and len(current) > 1:
                # 标点不放行首：把前一个字带到下一行。
                lines.append(current[:-1])
                current = current[-1] + char
            else:
                lines.append(current)
                current = char.lstrip()
            if len(lines) == max_lines:
                rest = s[index + 1 :] if char == "\n" else current + s[index + 1 :]
                if rest.strip():
                    lines[-1] = self.fit(lines[-1] + rest, size, width)
                return lines
        if current or not lines:
            lines.append(current)
        return lines[:max_lines]

    def center_text(self, cx: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        self.text(cx - self.measure(s, size) // 2, y, s, color, size, bold)


class PillowCanvas(Canvas):
    """电脑上渲染 PNG，供审查布局。需要 Pillow 和思源黑体。

    和板上的界面层一样，没画到的地方是透明的；save 时叠到底图上（默认深色底）。
    """

    def __init__(self, font_path: str = FONT) -> None:
        from PIL import Image, ImageDraw, ImageFont

        self.image = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        self.draw = ImageDraw.Draw(self.image)
        self.fonts = {size: ImageFont.truetype(font_path, size) for size in SIZES}

    def fill(self, color: Color) -> None:
        self.draw.rectangle((0, 0, WIDTH, HEIGHT), fill=color)

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        if w > 0 and h > 0:
            self.draw.rectangle((x, y, x + w - 1, y + h - 1), fill=color)

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        font = self.fonts[size]
        self.draw.text((x, y), s, font=font, fill=color)
        if bold:
            self.draw.text((x + 1, y), s, font=font, fill=color)

    def measure(self, s: str, size: int) -> int:
        return round(self.fonts[size].getlength(s)) if s else 0

    def frost(self, x: int, y: int, w: int, h: int) -> None:
        self.draw.rectangle((x, y, x + w - 1, y + h - 1), fill=(255, 255, 255, FROST))

    def pixels(self) -> tuple[str, bytes]:
        return "BGRA", self.image.tobytes("raw", "BGRA")

    def composite(self, background=None):  # noqa: ANN001, ANN201
        """叠到底图（RGB 的 PIL 图，即取景画面）上；没有底图时叠到深色底上。玻璃底下的画面和板上一样，
        在 256×192 的小图上模糊再放大。"""
        from PIL import Image

        base = Image.new("RGBA", (WIDTH, HEIGHT), UNDER) if background is None else background.convert("RGBA")
        if background is not None and self.panes:
            soft, mask = frosted(background, self.panes, (WIDTH, HEIGHT))
            base.paste(soft, (0, 0), mask)
        return Image.alpha_composite(base, self.image).convert("RGB")

    def save(self, path: str, background=None) -> None:  # noqa: ANN001
        self.composite(background).save(path, optimize=True)


class RecordingCanvas(Canvas):
    """测试用：记录绘制的文字，按字号估算宽度（汉字一个字号宽，其余半个）。"""

    def __init__(self) -> None:
        self.texts: list[dict[str, Any]] = []
        self.fills: list[Color] = []
        self.rects: list[tuple[int, int, int, int, Color]] = []
        self.frosts: list[tuple[int, int, int, int]] = []

    def glass(self, x: int, y: int, w: int, h: int, r: int) -> None:
        self._cover(x, y, w, h)
        super().glass(x, y, w, h, r)

    def round_rect(self, x: int, y: int, w: int, h: int, r: float, color: Color) -> None:
        self._cover(x, y, w, h)
        super().round_rect(x, y, w, h, r, color)

    def _cover(self, x: int, y: int, w: int, h: int) -> None:
        """被后画的底板整个盖住的字，屏幕上就没有了。"""
        self.texts = [t for t in self.texts if t["x"] < x or t["x"] + t["w"] > x + w or not y <= t["y"] < y + h]

    @staticmethod
    def _width(s: str, size: int) -> int:
        return sum(size if ord(char) > 0x2E80 else (size * 55) // 100 for char in s)

    def fill(self, color: Color) -> None:
        self.fills.append(color)

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        self.rects.append((x, y, w, h, color))

    def frost(self, x: int, y: int, w: int, h: int) -> None:
        self.frosts.append((x, y, w, h))

    def edged_text(self, x: int, y: int, s: str, color: Color, edge: Color, size: int, bold: bool = False) -> None:
        self.text(x, y, s, color, size, bold)
        self.texts[-1]["edge"] = edge

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        assert size in SIZES, size
        self.texts.append({"x": x, "y": y, "s": s, "size": size, "w": self._width(s, size), "color": color})

    def measure(self, s: str, size: int) -> int:
        return self._width(s, size)

    def all_text(self) -> str:
        return "\n".join(item["s"] for item in self.texts)
