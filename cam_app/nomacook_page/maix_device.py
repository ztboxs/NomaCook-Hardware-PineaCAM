"""板上的屏幕和触摸。用到的 MaixPy 接口：
image.load_font / set_default_font / string_size / from_bytes、Image.draw_rect / draw_edges / draw_string /
draw_image / crop / resize、Color.from_rgb / from_rgba、display.Display().show(img, fit) / add_channel()、
touchscreen.TouchScreen().read()、app.need_exit()。

取景式用显示的两个硬件图层（MaixPy 官方例子 display_multi_channel.py 的做法）：
- 底层：取景画面（feeder 写的内存文件，长宽各缩一半），show(fit=FIT_COVER) 由硬件放大到全屏；
  没有画面时是一张深色底。
- 界面层：Display.add_channel() 开的 BGRA8888 叠加层，没画到的地方全透明、露出底层；界面只在有变化时
  重画，画面层单独推。磨砂玻璃分在两层：底层把那几块画面模糊掉，界面层盖一块均匀的半透明白。
界面层上的颜色一律用 Color.from_rgba 明写 alpha（不透明就是 1.0），不依赖 RGB 转 BGRA 时怎么填 alpha。
界面层用不了（打不开，或建图、取色、上屏任何一步出错）就关掉它、退回单层：画面并进界面那张图，
随界面每 0.5 秒重画一次，玻璃底换成不透明的浅色。
"""

from __future__ import annotations

import contextlib
import sys

from .canvas import FONT, FROST, HEIGHT, SIZES, SOFTEN, UNDER, WIDTH, Canvas, Color, Pane, baseline, pane_boxes


Font = tuple[str, float, int]  # 载入时起的名字、缩放、字母 y 在基线以下的高度


FILLED = -1  # draw_string 默认的线宽；量高也要用它，string_size 默认按线宽 1 算，会高 1 像素
SHOW_TRIES = 3  # 界面层连着几次推不上去就退回单层


def _report(text: str) -> None:
    print(f"NomaCook：{text}", file=sys.stderr, flush=True)


def error_code(result) -> str:  # noqa: ANN001
    """MaixPy 的 show 返回 err.Err，出错时可能不抛异常。ERR_NONE 固定是 0，直接返回整数时非零就是失败。没出错是空串。"""
    code = getattr(result, "name", f"code {result}" if type(result) is int and result else "ERR_NONE")
    return "" if code == "ERR_NONE" else code


class MaixCanvas(Canvas):
    """overlay：画在透明的界面层上；否则画在单层图上（base 是已放大的取景画面，没有就是深色底）。"""

    def __init__(self, image, fonts: dict[int, Font], overlay: bool = False, base=None) -> None:  # noqa: ANN001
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
        if self.picture is False:
            self.fill(UNDER)

    def _color(self, color: Color):  # noqa: ANN202
        value = self._colors.get(color)
        if value is None:
            value = self.mod.Color.from_rgba(*color, 1.0) if self.overlay else self.mod.Color.from_rgb(*color)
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

    def _use(self, size: int) -> float:
        name, scale, _ = self.fonts[size]
        if name != self._font:
            self.mod.set_default_font(name)
            self._font = name
        return scale

    def fill(self, color: Color) -> None:
        self.rect(0, 0, WIDTH, HEIGHT, color)

    def rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        # 颜色必须不透明：BGRA 图上带 alpha 的 draw_rect 会和已有像素混合。
        if w > 0 and h > 0:
            self._paint(lambda: self.img.draw_rect(x, y, w, h, self._color(color), thickness=-1))

    def frost(self, x: int, y: int, w: int, h: int) -> None:
        if not self.overlay:
            # 单层：RGB 图上画不出半透明，用盖在深色底上的那种浅色。
            self.rect(x, y, w, h, tuple(round((255 * FROST + v * (255 - FROST)) / 255) for v in UNDER))  # type: ignore[arg-type]
            return
        # draw_edges 的 fill=True 是 cv::rectangle(左上, 右下)，直接替换像素。
        right, bottom = x + w - 1, y + h - 1
        corners = [[x, y], [right, y], [right, bottom], [x, bottom]]
        self._paint(lambda: self.img.draw_edges(corners, self.mod.Color.from_rgba(255, 255, 255, FROST / 255), fill=True))

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        if not s:
            return

        def draw() -> None:
            scale = self._use(size)
            # draw_string 的基线在 y 下面「这段文字最高字形的高度」处，每段不一样；换算成行顶算起的固定基线。
            # string_size 的高度还包括基线以下的部分：补一个 y（下沿最深）使这部分固定，再减掉。
            top = y + baseline(size) - (int(self.mod.string_size(s + "y", scale=scale, thickness=FILLED).height()) - self.fonts[size][2])
            for dx in (0, 1) if bold else (0,):
                self.img.draw_string(x + dx, top, s, self._color(color), scale=scale)

        self._paint(draw)

    def pixels(self) -> tuple[str, bytes]:
        return "BGRA" if self.overlay else "RGB", bytes(self.img.to_bytes())

    def measure(self, s: str, size: int) -> int:
        if not s:
            return 0
        scale = self._use(size)
        return int(self.mod.string_size(s, scale=scale).width())


def load_fonts(image) -> dict[int, Font]:  # noqa: ANN001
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
    found = {}
    for size, (name, scale) in fonts.items():
        image.set_default_font(name)
        tall, deep = (int(image.string_size(s, scale=scale, thickness=FILLED).height()) for s in ("H", "Hy"))
        found[size] = (name, scale, deep - tall)
    return found


def blur(image, img, width: int, height: int, panes: tuple[Pane, ...]) -> None:  # noqa: ANN001
    """把玻璃底下的画面模糊掉：裁下来缩小再放大，按圆角一条条贴回去，不露方角。都是 C++ 接口。"""
    way = image.ResizeMethod
    for x, y, w, h, rows in pane_boxes(panes, width, height):
        small = img.crop(x, y, w, h).resize(max(2, w // SOFTEN), max(2, h // SOFTEN), method=way.AREA)
        soft = small.resize(w, h, method=way.BILINEAR)
        for left, top, wide, count in rows:
            img.draw_image(x + left, y + top, soft.crop(left, top, wide, count))


class MaixDevice:
    def __init__(self) -> None:
        from maix import app, display, image, touchscreen

        self.app, self.display_mod, self.image, self.touch_mod = app, display, image, touchscreen
        self.fonts = load_fonts(image)
        self.screen = None
        self.ui = None  # 界面层；None 时单层
        self._misses = 0  # 界面层连着几次没推上去
        self.touch = None
        self.base = None  # 单层时：最近一张取景画面（preview.Frame），重画界面时才转换
        self._picture_ok = True  # 最近一次画面转成图像成功没有
        self._solid: dict[Color, object] = {}
        self._soft = True  # 模糊能不能用；出过错就不再试，只剩均匀的半透明白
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
        self._report_once(f"界面叠加层用不了（{type(exc).__name__}），退回单层：画面随界面每 0.5 秒刷新，操作照常")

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

    @property
    def single(self) -> bool:
        """单层显示：画面并在界面图里，画面更新要连界面一起重画。"""
        return self.ui is None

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
        """上屏。返回 False：这一帧没上屏，调用方马上重画。界面层抛异常，或连着几次返回错误码，就退回单层。"""
        if canvas.overlay:
            if self.ui is None:
                return False
            try:
                if canvas.failed is not None:
                    raise canvas.failed
                code = error_code(self.ui.show(canvas.img))
                self._misses = self._misses + 1 if code else 0
                if self._misses >= SHOW_TRIES:
                    raise RuntimeError(code)
                return not code
            except Exception as exc:
                self._drop_ui(exc)
                return False
        if self.screen is not None:
            return not error_code(self.screen.show(canvas.img))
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

    def show_base(self, frame, color: Color = UNDER, panes: tuple[Pane, ...] = ()) -> bool:  # noqa: ANN001
        """底层换成这张取景画面（preview.Frame），panes 那几块模糊；None 时换成纯色底（没有画面是深色底，退出时是黑）。
        返回这张画面能不能看到：转不成图像或推不上去时是 False。"""
        if self.screen is None:
            return False
        if self.ui is None:
            self.base = frame  # 单层：下次重画界面时并进去，先看上一张成不成，画界面时以实际为准
            return self._picture_ok
        img = self._image(frame) if frame is not None else None
        if img is not None and panes and self._soft:
            try:
                blur(self.image, img, frame.width, frame.height, panes)
            except Exception as exc:
                self._soft = False
                self._report_once(f"画面模糊用不了（{type(exc).__name__}），文字底只有半透明白")
        try:
            code = error_code(self.screen.show(img if img is not None else self._solid_image(color), fit=self.image.Fit.FIT_COVER))
            if code:
                raise RuntimeError(code)
        except Exception as exc:
            # 底层推不上去不影响界面层和做菜，只提示一次。
            self._report_once(f"底层画面推不上去（{type(exc).__name__}），界面照常")
            return False
        return img is not None
