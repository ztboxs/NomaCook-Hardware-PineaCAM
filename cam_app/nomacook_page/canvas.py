"""绘制接口。屏幕页面只用这里的几个基本操作，板上由 MaixPy 实现，电脑上由 Pillow 实现。

基本操作：fill、rect、circle、text、measure。圆角、描边、虚线和换行都由它们组合，
两种实现画出来的布局一致。
"""

from __future__ import annotations

from typing import Any

WIDTH, HEIGHT = 640, 480
FONT = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
# 页面用到的全部字号。MaixPy 每个字号单独载入一次。
NO_LINE_START = "，。、；：！？）」』”’…,.;:!?)"
SIZES = (22, 24, 26, 28, 30, 32, 44, 52, 56, 60, 88, 132)

Color = tuple[int, int, int]


def mix(color: Color, background: Color, alpha: float) -> Color:
    """设计稿里的半透明颜色在不透明底色上的结果。"""
    return tuple(round(c * alpha + b * (1 - alpha)) for c, b in zip(color, background))  # type: ignore[return-value]


class Canvas:
    width = WIDTH
    height = HEIGHT

    # 由实现提供

    def fill(self, color: Color) -> None:
        raise NotImplementedError

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        raise NotImplementedError

    def circle(self, cx: int, cy: int, r: int, color: Color) -> None:
        raise NotImplementedError

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        raise NotImplementedError

    def measure(self, s: str, size: int) -> int:
        raise NotImplementedError

    # 组合

    def round_rect(self, x: int, y: int, w: int, h: int, r: int, color: Color) -> None:
        r = max(0, min(r, w // 2, h // 2))
        if r == 0:
            self.rect(x, y, w, h, color)
            return
        self.rect(x + r, y, w - 2 * r, h, color)
        self.rect(x, y + r, w, h - 2 * r, color)
        for cx in (x + r, x + w - r - 1):
            for cy in (y + r, y + h - r - 1):
                self.circle(cx, cy, r, color)

    def outline(self, x: int, y: int, w: int, h: int, r: int, color: Color, inside: Color, border: int = 2) -> None:
        self.round_rect(x, y, w, h, r, color)
        self.round_rect(x + border, y + border, w - 2 * border, h - 2 * border, r - border, inside)

    def dashed(self, x: int, y: int, w: int, h: int, color: Color, dash: int = 14, gap: int = 10, t: int = 3) -> None:
        for start in range(x, x + w, dash + gap):
            length = min(dash, x + w - start)
            self.rect(start, y, length, t, color)
            self.rect(start, y + h - t, length, t, color)
        for start in range(y, y + h, dash + gap):
            length = min(dash, y + h - start)
            self.rect(x, start, t, length, color)
            self.rect(x + w - t, start, t, length, color)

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
        while s and self.measure(s + "…", size) > width:
            s = s[:-1]
        return s + "…"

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

    def right_text(self, right: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        self.text(right - self.measure(s, size), y, s, color, size, bold)


class PillowCanvas(Canvas):
    """电脑上渲染 PNG，供审查布局。需要 Pillow 和思源黑体。"""

    def __init__(self, font_path: str = FONT) -> None:
        from PIL import Image, ImageDraw, ImageFont

        self.image = Image.new("RGB", (WIDTH, HEIGHT))
        self.draw = ImageDraw.Draw(self.image)
        self.fonts = {size: ImageFont.truetype(font_path, size) for size in SIZES}

    def fill(self, color: Color) -> None:
        self.draw.rectangle((0, 0, WIDTH, HEIGHT), fill=color)

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        if w > 0 and h > 0:
            self.draw.rectangle((x, y, x + w - 1, y + h - 1), fill=color)

    def circle(self, cx: int, cy: int, r: int, color: Color) -> None:
        self.draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        font = self.fonts[size]
        self.draw.text((x, y), s, font=font, fill=color)
        if bold:
            self.draw.text((x + 1, y), s, font=font, fill=color)

    def measure(self, s: str, size: int) -> int:
        return round(self.fonts[size].getlength(s)) if s else 0

    def save(self, path: str) -> None:
        self.image.save(path, optimize=True)


class RecordingCanvas(Canvas):
    """测试用：记录绘制的文字，按字号估算宽度（汉字一个字号宽，其余半个）。"""

    def __init__(self) -> None:
        self.texts: list[dict[str, Any]] = []
        self.fills: list[Color] = []

    @staticmethod
    def _width(s: str, size: int) -> int:
        return sum(size if ord(char) > 0x2E80 else (size * 55) // 100 for char in s)

    def fill(self, color: Color) -> None:
        self.fills.append(color)

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        pass

    def circle(self, cx: int, cy: int, r: int, color: Color) -> None:
        pass

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        assert size in SIZES, size
        self.texts.append({"x": x, "y": y, "s": s, "size": size, "w": self._width(s, size)})

    def measure(self, s: str, size: int) -> int:
        return self._width(s, size)

    def all_text(self) -> str:
        return "\n".join(item["s"] for item in self.texts)
