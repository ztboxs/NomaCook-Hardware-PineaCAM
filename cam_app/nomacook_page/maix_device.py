"""板上的屏幕和触摸，只用开发包范例和屏幕探针里用过的 MaixPy 接口：
image.load_font / set_default_font / string_size、Image.draw_rect / draw_circle / draw_string、
display.Display().show()、touchscreen.TouchScreen().read()、app.need_exit()。
"""

from __future__ import annotations

import contextlib

from .canvas import FONT, HEIGHT, SIZES, WIDTH, Canvas, Color


class MaixCanvas(Canvas):
    def __init__(self, image, fonts: dict[int, tuple[str, float]]) -> None:  # noqa: ANN001
        self.mod = image
        self.fonts = fonts
        self.img = image.Image(WIDTH, HEIGHT, image.Format.FMT_RGB888)
        self._colors: dict[Color, object] = {}
        self._font = ""

    def _color(self, color: Color):  # noqa: ANN202
        value = self._colors.get(color)
        if value is None:
            value = self._colors[color] = self.mod.Color.from_rgb(*color)
        return value

    def _use(self, size: int) -> float:
        name, scale = self.fonts[size]
        if name != self._font:
            self.mod.set_default_font(name)
            self._font = name
        return scale

    def fill(self, color: Color) -> None:
        self.img.draw_rect(0, 0, WIDTH, HEIGHT, self._color(color), thickness=-1)

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        if w > 0 and h > 0:
            self.img.draw_rect(x, y, w, h, self._color(color), thickness=-1)

    def circle(self, cx: int, cy: int, r: int, color: Color) -> None:
        self.img.draw_circle(cx, cy, r, self._color(color), thickness=-1)

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        if not s:
            return
        scale = self._use(size)
        self.img.draw_string(x, y, s, self._color(color), scale=scale)
        if bold:
            self.img.draw_string(x + 1, y, s, self._color(color), scale=scale)

    def measure(self, s: str, size: int) -> int:
        if not s:
            return 0
        scale = self._use(size)
        return int(self.mod.string_size(s, scale=scale).width())


def load_fonts(image) -> dict[int, tuple[str, float]]:  # noqa: ANN001
    """每个字号单独载入。某个字号载入失败时，用已载入的字号按比例缩放。"""
    fonts: dict[int, tuple[str, float]] = {}
    for size in SIZES:
        name = f"nomacook{size}"
        try:
            image.load_font(name, FONT, size=size)
            fonts[size] = (name, 1.0)
        except Exception:
            continue
    if not fonts:
        raise RuntimeError("font unavailable")
    for size in SIZES:
        if size not in fonts:
            base = min(fonts, key=lambda loaded: abs(loaded - size))
            fonts[size] = (fonts[base][0], size / base)
    return fonts


class MaixDevice:
    def __init__(self) -> None:
        from maix import app, display, image, touchscreen

        self.app, self.display_mod, self.image, self.touch_mod = app, display, image, touchscreen
        self.fonts = load_fonts(image)
        self.screen = None
        self.touch = None

    def open(self) -> None:
        try:
            self.screen = self.display_mod.Display()
            self.touch = self.touch_mod.TouchScreen()
        except Exception:
            # 只开成一半（屏幕开了、触摸没开）也要放掉，不占着显示。
            self.close()
            raise

    def close(self) -> None:
        for obj in (self.touch, self.screen):
            if obj is not None:
                with contextlib.suppress(Exception):
                    obj.close()
        self.touch = self.screen = None

    @property
    def is_open(self) -> bool:
        return self.screen is not None

    def need_exit(self) -> bool:
        return bool(self.app.need_exit())

    def read_touch(self) -> tuple[int, int, bool]:
        if self.touch is None:
            return 0, 0, False
        x, y, down = self.touch.read()
        return int(x), int(y), bool(down)

    def canvas(self) -> MaixCanvas:
        return MaixCanvas(self.image, self.fonts)

    def show(self, canvas: MaixCanvas) -> None:
        if self.screen is not None:
            self.screen.show(canvas.img)
