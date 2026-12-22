"""maix.image 的像素级替身，按 MaixCDK 源码的真实语义画（components/vision/src/maix_image.cpp，
2026-12 的 main；这几个函数从 2025-01 起没有变过）：

- draw_rect：BGRA 图上 alpha 不是 1 时走 cv::addWeighted，和已有像素混合，alpha 通道也一起混，
  而且取 ROI，越界抛异常；其余情况是 cv::rectangle，直接替换像素，越界裁掉。
- draw_edges(fill=True)：cv::rectangle(左上, 右下)，直接替换，两端都包含，越界裁掉。
- draw_circle：cv::circle，直接替换。
- draw_string：FreeType 灰度字形，每个通道（含 alpha）按覆盖率向文字颜色靠两次。
- Image()：不给 bg 时内容是随机的。
像素存成 32 位整数，低字节在前，和内存里的排列一致：BGRA8888 是 B G R A，RGB888 是 R G B。
"""

from __future__ import annotations

from array import array

GARBAGE = 0x7B2D114F
GLYPH_W, GLYPH_H = 10, 12


def packed(fmt: str, color: tuple) -> int:
    """("rgb", r, g, b) 或 ("rgba", r, g, b, 0–1) 在这种格式的图上写进内存的值。"""
    r, g, b = color[1:4]
    if fmt == "RGB888":
        return r | g << 8 | b << 16
    alpha = round(color[4] * 255) if color[0] == "rgba" else 255
    return b | g << 8 | r << 16 | alpha << 24


def split(value: int) -> tuple[int, int, int, int]:
    return value & 255, value >> 8 & 255, value >> 16 & 255, value >> 24


def join(parts) -> int:  # noqa: ANN001
    b, g, r, a = parts
    return b | g << 8 | r << 16 | a << 24


def weighted(old: int, new: int, alpha: float) -> int:
    """cv::addWeighted：四舍五入并截到 0–255。"""
    return join(max(0, min(255, round(n * alpha + o * (1 - alpha)))) for o, n in zip(split(old), split(new)))


def glyph_pixel(old: int, new: int, cover: int) -> int:
    """opencv_contrib freetype 的 putPixel_8UC4_blend：同一个公式连用两次。"""
    out = []
    for o, n in zip(split(old), split(new)):
        o += ((n - o) * cover + 127) >> 8
        o += ((n - o) * cover + 127) >> 8
        out.append(o & 255)
    return join(out)


class Pixels:
    def __init__(self, width: int, height: int, fmt: str, bg=None) -> None:  # noqa: ANN001
        self.width, self.height, self.format = width, height, fmt
        first = GARBAGE if bg is None else packed("RGB888", bg) | round(bg[4] * 255) << 24
        self.data = [first if fmt != "RGB888" else first & 0xFFFFFF] * (width * height)

    def span(self, y: int, x1: int, x2: int, value: int) -> None:
        """一行里 x1 到 x2（都包含）换成 value，越界裁掉。"""
        x1, x2 = max(x1, 0), min(x2, self.width - 1)
        if 0 <= y < self.height and x1 <= x2:
            start = y * self.width
            self.data[start + x1 : start + x2 + 1] = [value] * (x2 - x1 + 1)

    def rectangle(self, x1: int, y1: int, x2: int, y2: int, color: tuple) -> None:
        value = packed(self.format, color)
        for y in range(max(y1, 0), min(y2, self.height - 1) + 1):
            self.span(y, x1, x2, value)

    def draw_rect(self, x: int, y: int, w: int, h: int, color: tuple, thickness: int = 1) -> None:
        if self.format == "RGB888" or color[0] == "rgb" or color[4] == 1:
            assert thickness == -1
            self.rectangle(x, y, x + w - 1, y + h - 1, color)
            return
        if x < 0 or y < 0 or w < 0 or h < 0 or x + w > self.width or y + h > self.height:
            raise RuntimeError("OpenCV: Assertion failed (0 <= roi.x && ...)")
        value, seen = packed(self.format, color), {}
        for row in range(y, y + h):
            start = row * self.width + x
            for i in range(start, start + w):
                old = self.data[i]
                if old not in seen:
                    seen[old] = weighted(old, value, color[4])
                self.data[i] = seen[old]

    def draw_edges(self, corners: list, color: tuple, size: int = 0, thickness: int = 1, fill: bool = False) -> None:
        assert len(corners) >= 4 and fill
        self.rectangle(*corners[0], *corners[2], color)

    def draw_circle(self, cx: int, cy: int, r: int, color: tuple, thickness: int = 1) -> None:
        """OpenCV drawing.cpp 的 Circle()。"""
        assert thickness == -1
        value = packed(self.format, color)
        dx, dy, err, plus, minus = r, 0, 0, 1, (r << 1) - 1
        while dx >= dy:
            for y, half in ((cy - dy, dx), (cy + dy, dx), (cy - dx, dy), (cy + dx, dy)):
                self.span(y, cx - half, cx + half, value)
            dy += 1
            err += plus
            plus += 2
            if err > 0:
                err -= minus
                dx -= 1
                minus -= 2

    def draw_string(self, x: int, y: int, s: str, color: tuple, scale: float = 1.0) -> None:
        """每个字画成一个方块，四周一圈是半覆盖的抗锯齿边。"""
        value = packed(self.format, color)
        for left in range(x, x + len(s) * GLYPH_W, GLYPH_W):
            for row in range(max(y, 0), min(y + GLYPH_H, self.height)):
                for col in range(max(left + 1, 0), min(left + GLYPH_W - 1, self.width)):
                    edge = row in (y, y + GLYPH_H - 1) or col in (left + 1, left + GLYPH_W - 2)
                    i = row * self.width + col
                    self.data[i] = glyph_pixel(self.data[i], value, 100 if edge else 255)

    def scaled(self, width: int, height: int) -> list[int]:
        """resize 默认：FIT_FILL、最近邻。"""
        rows = [[self.data[y * self.width + x * self.width // width] for x in range(width)] for y in range(self.height)]
        return [value for y in range(height) for value in rows[y * self.height // height]]

    def to_bytes(self) -> bytes:
        raw = array("I", self.data).tobytes()
        if self.format != "RGB888":
            return raw
        out = bytearray(len(self.data) * 3)
        for i in range(3):
            out[i::3] = raw[i::4]
        return bytes(out)

    def at(self, x: int, y: int) -> int:
        return self.data[y * self.width + x]
