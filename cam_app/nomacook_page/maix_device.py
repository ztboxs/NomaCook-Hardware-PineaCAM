"""板上的屏幕和触摸。用到的 MaixPy 接口：
image.load_font / set_default_font / string_size / from_bytes、Image.draw_edges / draw_rect / draw_circle / draw_string /
resize、Color.from_rgb / from_rgba、display.Display().show(img, fit) / add_channel()、
touchscreen.TouchScreen().read()、app.need_exit()。

取景式用显示的两个硬件图层（MaixPy 官方例子 display_multi_channel.py 的做法）：
- 底层：取景画面（feeder 写的内存文件，长宽各缩一半），show(fit=FIT_COVER) 由硬件放大到全屏；
  没有画面时是一张深色底。
- 界面层：Display.add_channel() 开的 BGRA8888 叠加层，每个像素带 alpha，由显示硬件和底层混合；
  界面只在有变化时重画，画面层单独推。
界面层上的颜色一律用 Color.from_rgba 明写 alpha（不透明就是 1.0），不依赖 RGB 转 BGRA 时怎么填 alpha。
界面层用不了（打不开，或建图、取色、上屏任何一步出错）就关掉它、退回单层（近似）：画面并进界面
那张图，随界面每 0.5 秒重画一次；半透明的底板换成盖在深色底上的不透明颜色（canvas.flat），画面只在
底板之间露出来。
"""

from __future__ import annotations

import contextlib
import sys

from .canvas import FONT, HEIGHT, SIZES, UNDER, WIDTH, Canvas, Color, alpha_of, flat


def _report(text: str) -> None:
    print(f"NomaCook：{text}", file=sys.stderr, flush=True)


class MaixCanvas(Canvas):
    """overlay：画在带 alpha 的界面层上；否则画在单层图上（base 是已放大的取景画面，没有就是深色底）。"""

    def __init__(self, image, fonts: dict[int, tuple[str, float]], overlay: bool = False, base=None) -> None:  # noqa: ANN001
        self.mod = image
        self.fonts = fonts
        self.overlay = overlay
        if overlay:
            self.img = image.Image(WIDTH, HEIGHT, image.Format.FMT_BGRA8888, bg=image.Color.from_rgba(0, 0, 0, 0.0))
        elif base is not None:
            self.img = base
        else:
            self.img = image.Image(WIDTH, HEIGHT, image.Format.FMT_RGB888)
        self.picture = None if overlay else base is not None
        self._colors: dict[Color, object] = {}
        self._font = ""
        self.failed: Exception | None = None  # 界面层上画图出错：这张作废，设备退回单层

    def _color(self, color: Color):  # noqa: ANN202
        value = self._colors.get(color)
        if value is None:
            if self.overlay:
                value = self.mod.Color.from_rgba(*color[:3], alpha_of(color) / 255)
            else:
                value = self.mod.Color.from_rgb(*flat(color)[:3])
            self._colors[color] = value
        return value

    def _paint(self, draw) -> None:  # noqa: ANN001
        """界面层上出错不往外抛，记下来交给设备处理（之后不再画）；单层照常抛出。"""
        if self.failed is not None:
            return
        try:
            draw()
        except Exception as exc:
            if not self.overlay:
                raise
            self.failed = exc

    def _skip(self, color: Color) -> bool:
        """全透明：界面层本来就是透明的，单层时保留下面的画面。"""
        return alpha_of(color) == 0

    def _use(self, size: int) -> float:
        name, scale = self.fonts[size]
        if name != self._font:
            self.mod.set_default_font(name)
            self._font = name
        return scale

    def _block(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        """实心矩形，直接替换像素，越界的部分裁掉。

        不能用 draw_rect：BGRA 图上颜色带 alpha 时它和已有像素混合（MaixCDK maix_image.cpp），而
        draw_circle 是替换，拼出来的圆角底板会深浅不一。draw_edges 的 fill=True 就是
        cv::rectangle(左上, 右下)，和 draw_circle 一样是替换，也比混合快。
        """
        right, bottom = x + w - 1, y + h - 1
        corners = [[x, y], [right, y], [right, bottom], [x, bottom]]
        self.img.draw_edges(corners, self._color(color), fill=True)

    def fill(self, color: Color) -> None:
        if self._skip(color):
            if not self.overlay and not self.picture:
                self._block(0, 0, WIDTH, HEIGHT, UNDER)
            return
        self._paint(lambda: self._block(0, 0, WIDTH, HEIGHT, color))

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        if w > 0 and h > 0 and not self._skip(color):
            self._paint(lambda: self._block(x, y, w, h, color))

    def circle(self, cx: int, cy: int, r: int, color: Color) -> None:
        if not self._skip(color):
            self._paint(lambda: self.img.draw_circle(cx, cy, r, self._color(color), thickness=-1))

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        if not s or self._skip(color):
            return

        def draw() -> None:
            scale = self._use(size)
            for dx in (0, 1) if bold else (0,):
                self.img.draw_string(x + dx, y, s, self._color(color), scale=scale)

        self._paint(draw)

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
        self.ui = None  # 界面层；None 时单层
        self.touch = None
        self.base = None  # 单层时：最近一张取景画面（preview.Frame），重画界面时才转换
        self._picture_ok = True  # 最近一次画面转成图像成功没有
        self._solid: dict[Color, object] = {}
        self._reported: set[str] = set()

    def _report_once(self, text: str) -> None:
        if text not in self._reported:
            self._reported.add(text)
            _report(text)

    def open(self) -> None:
        try:
            self.screen = self.display_mod.Display()
            self.touch = self.touch_mod.TouchScreen()
        except Exception:
            # 只开成一半（屏幕开了、触摸没开）也要放掉，不占着显示。
            self.close()
            raise
        try:
            self.ui = self.screen.add_channel()
        except Exception as exc:
            self._drop_ui(exc)
        self.show_base(None)

    def _drop_ui(self, exc: Exception) -> None:
        """界面层用不了：关掉它，之后都画单层。只提示一次。"""
        if self.ui is not None:
            with contextlib.suppress(Exception):
                self.ui.close()
        self.ui = None
        self._report_once(f"界面叠加层用不了（{type(exc).__name__}），退回单层：画面随界面每 0.5 秒刷新，底板不透明")

    def close(self) -> None:
        # 先关界面层再关底层；退出前两层都已推过黑帧。
        for obj in (self.touch, self.ui, self.screen):
            if obj is not None:
                with contextlib.suppress(Exception):
                    obj.close()
        self.touch = self.ui = self.screen = None
        self.base = None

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
        if self.ui is not None:
            try:
                return MaixCanvas(self.image, self.fonts, overlay=True)
            except Exception as exc:
                self._drop_ui(exc)
        # 单层：每次重画都从画面重新放大出一张新图，旧界面不会残留。
        base = self._image(self.base, full=True) if self.base is not None else None
        return MaixCanvas(self.image, self.fonts, base=base)

    def show(self, canvas: MaixCanvas) -> bool:
        """上屏。界面层出错时退回单层并返回 False：这一帧没上屏，调用方马上按单层重画。"""
        if canvas.overlay:
            if self.ui is None:
                return False
            try:
                if canvas.failed is not None:
                    raise canvas.failed
                self.ui.show(canvas.img)
                return True
            except Exception as exc:
                self._drop_ui(exc)
                return False
        if self.screen is not None:
            self.screen.show(canvas.img)
        return True

    def _solid_image(self, color: Color):  # noqa: ANN202
        img = self._solid.get(color)
        if img is None:
            img = self.image.Image(WIDTH, HEIGHT, self.image.Format.FMT_RGB888)
            img.draw_rect(0, 0, WIDTH, HEIGHT, self.image.Color.from_rgb(*color[:3]), thickness=-1)
            self._solid[color] = img
        return img

    def _image(self, frame, full: bool = False):  # noqa: ANN001, ANN202
        """画面转成图像，full 时放大到全屏（单层用）。转不了返回 None。"""
        try:
            img = self.image.from_bytes(frame.width, frame.height, self.image.Format.FMT_RGB888, frame.data)
            if full:
                img = img.resize(WIDTH, HEIGHT)
            self._picture_ok = True
            return img
        except Exception as exc:
            self._picture_ok = False
            self._report_once(f"取景画面转不成图像（{type(exc).__name__}），显示深色底")
            return None

    def show_base(self, frame, color: Color = UNDER) -> bool:  # noqa: ANN001
        """底层换成这张取景画面（preview.Frame）；None 时换成纯色底（没有画面是深色底，退出时是黑）。
        返回这张画面能不能看到：转不成图像或推不上去时是 False。"""
        if self.screen is None:
            return False
        if self.ui is None:
            self.base = frame  # 单层：下次重画界面时并进去，先看上一张成不成，画界面时以实际为准
            return self._picture_ok
        img = self._image(frame) if frame is not None else None
        try:
            shown = self.screen.show(img if img is not None else self._solid_image(color), fit=self.image.Fit.FIT_COVER)
            # MaixPy 的 show 返回 err.Err，出错时可能不抛异常。ERR_NONE 固定是 0，直接返回整数时非零就是失败。
            code = getattr(shown, "name", f"code {shown}" if type(shown) is int and shown else "ERR_NONE")
            if code != "ERR_NONE":
                raise RuntimeError(code)
        except Exception as exc:
            # 底层推不上去不影响界面层和做菜，只提示一次。
            self._report_once(f"底层画面推不上去（{type(exc).__name__}），界面照常")
            return False
        return img is not None
