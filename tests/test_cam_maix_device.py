"""板上显示的两层用法，用假的 maix 模块核对调用：画面推底层、界面推叠加层、半透明用 from_rgba；
叠加层打不开时退回单层近似；没有画面或画面转不成图像时是深色底。"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))
sys.path.insert(0, str(ROOT / "scripts"))

from nomacook_page.canvas import CLEAR, UNDER, glass  # noqa: E402
from nomacook_page.preview import Frame  # noqa: E402
from tests.fake_maix import GLYPH_W, Pixels, split  # noqa: E402


RESULT: list = []  # screen.show 的返回值；空的就没有返回值
FAIL: set[str] = set()  # 测试里让哪一步失败：bgra（建 BGRA 图）、rgba（from_rgba）、ui_show（推界面层）


class FakeImage(Pixels):
    """按真实语义画像素，同时记下调用。"""

    def __init__(self, width: int, height: int, fmt: str, bg=None, source=None) -> None:  # noqa: ANN001
        if fmt == "BGRA8888" and "bgra" in FAIL:
            raise TypeError("no BGRA image")
        super().__init__(width, height, fmt, bg)
        self.bg, self.source = bg, source
        self.ops: list[tuple] = []

    def draw_rect(self, x, y, w, h, color, thickness=1) -> None:  # noqa: ANN001
        self.ops.append(("rect", x, y, w, h, color))
        super().draw_rect(x, y, w, h, color, thickness)

    def draw_edges(self, corners, color, size=0, thickness=1, fill=False) -> None:  # noqa: ANN001
        (x, y), (x2, y2) = corners[0], corners[2]
        self.ops.append(("rect", x, y, x2 - x + 1, y2 - y + 1, color))
        super().draw_edges(corners, color, size, thickness, fill)

    def draw_circle(self, x, y, r, color, thickness=1) -> None:  # noqa: ANN001
        self.ops.append(("circle", x, y, r, color))
        super().draw_circle(x, y, r, color, thickness)

    def draw_string(self, x, y, s, color, scale=1.0) -> None:  # noqa: ANN001
        self.ops.append(("text", x, y, s, color))
        super().draw_string(x, y, s, color, scale)

    def resize(self, width: int, height: int) -> "FakeImage":
        if "resize" in FAIL:
            raise RuntimeError("resize failed")
        image = FakeImage(width, height, self.format, source=self)
        image.data = self.scaled(width, height)
        return image


class Size:
    def __init__(self, width: int) -> None:
        self._width = width

    def width(self) -> int:
        return self._width


class FakeDisplay:
    def __init__(self, log: list, name: str = "screen", channel_error: bool = False, show_error: bool = False) -> None:
        self.log, self.name, self.channel_error, self.show_error = log, name, channel_error, show_error

    def add_channel(self) -> "FakeDisplay":
        if self.channel_error:
            raise RuntimeError("no layer")
        self.log.append(("add_channel",))
        return FakeDisplay(self.log, "ui")

    def show(self, img, fit=None):  # noqa: ANN001, ANN201
        if self.name == "ui" and "ui_show" in FAIL:
            raise RuntimeError("ui show failed")
        if self.show_error and fit is not None:
            raise TypeError("unexpected keyword")
        self.log.append(("show", self.name, img, fit))
        return RESULT[0] if RESULT else None

    def close(self) -> None:
        self.log.append(("close", self.name))


def fake_maix(log: list, channel_error: bool = False, from_bytes_error: bool = False, show_error: bool = False) -> types.ModuleType:
    def from_rgba(r, g, b, a):  # noqa: ANN001, ANN202
        if "rgba" in FAIL and a > 0:  # 建透明底图用的 (0,0,0,0) 照常
            raise ValueError("bad alpha")
        return ("rgba", r, g, b, a)

    image = types.SimpleNamespace()
    image.Format = types.SimpleNamespace(FMT_RGB888="RGB888", FMT_BGRA8888="BGRA8888")
    image.Fit = types.SimpleNamespace(FIT_COVER="cover")
    image.Color = types.SimpleNamespace(
        from_rgb=lambda r, g, b: ("rgb", r, g, b),
        from_rgba=from_rgba,
    )
    image.Image = FakeImage
    image.load_font = lambda name, path, size: None
    image.set_default_font = lambda name: None
    image.string_size = lambda s, scale=1.0: Size(len(s) * GLYPH_W)

    def from_bytes(width, height, fmt, data):  # noqa: ANN001, ANN202
        if from_bytes_error:
            raise TypeError("bad")
        log.append(("from_bytes", width, height, fmt, len(data)))
        image = FakeImage(width, height, fmt)
        image.data = [r | g << 8 | b << 16 for r, g, b in zip(data[::3], data[1::3], data[2::3])]
        return image

    image.from_bytes = from_bytes
    display = types.SimpleNamespace(Display=lambda: FakeDisplay(log, channel_error=channel_error, show_error=show_error))
    touch = types.SimpleNamespace(TouchScreen=lambda: types.SimpleNamespace(read=lambda: (0, 0, 0), close=lambda: log.append(("close", "touch"))))
    module = types.ModuleType("maix")
    module.app, module.display, module.image, module.touchscreen = types.SimpleNamespace(need_exit=lambda: False), display, image, touch
    return module


FRAME = Frame(256, 192, 3, bytes(256 * 192 * 3))


class DeviceCase(unittest.TestCase):
    def device(self, **kwargs):  # noqa: ANN003, ANN201
        self.addCleanup(FAIL.clear)
        self.addCleanup(RESULT.clear)
        self.log: list = []
        sys.modules["maix"] = fake_maix(self.log, **kwargs)
        self.addCleanup(sys.modules.pop, "maix", None)
        import io
        from contextlib import redirect_stderr

        from nomacook_page.maix_device import MaixDevice

        self.err = io.StringIO()
        with redirect_stderr(self.err):
            device = MaixDevice()
            device.open()
        return device


class MaixDeviceTest(DeviceCase):
    def shows(self, name: str) -> list:
        return [entry for entry in self.log if entry[0] == "show" and entry[1] == name]

    def test_two_layers_picture_below_translucent_ui_above(self) -> None:
        device = self.device()
        self.assertIn(("add_channel",), self.log)
        (first,) = self.shows("screen")  # 打开时底层先是深色底
        self.assertEqual(first[2].ops, [("rect", 0, 0, 640, 480, ("rgb", *UNDER))])
        self.assertEqual(first[3], "cover")
        self.assertIs(device.show_base(FRAME), True)
        self.assertIn(("from_bytes", 256, 192, "RGB888", 256 * 192 * 3), self.log)
        picture = self.shows("screen")[-1]
        self.assertEqual((picture[2].width, picture[3]), (256, "cover"))  # 缩小的画面由硬件放大到全屏
        canvas = device.canvas()
        self.assertEqual(canvas.img.format, "BGRA8888")
        self.assertEqual(canvas.img.bg, ("rgba", 0, 0, 0, 0.0))
        canvas.fill(CLEAR)
        canvas.rect(0, 0, 640, 110, glass((52, 54, 77), 176))
        canvas.text(10, 10, "炒番茄", (255, 255, 255), 30)
        self.assertEqual(canvas.img.ops, [
            ("rect", 0, 0, 640, 110, ("rgba", 52, 54, 77, 176 / 255)),
            ("text", 10, 10, "炒番茄", ("rgba", 255, 255, 255, 1.0)),  # 不透明色也明写 alpha=1
        ])
        canvas.fill((0, 0, 0))
        self.assertEqual(canvas.img.ops[-1], ("rect", 0, 0, 640, 480, ("rgba", 0, 0, 0, 1.0)))
        device.show(canvas)
        self.assertIs(self.shows("ui")[-1][2], canvas.img)  # 界面推到叠加层，不碰底层
        self.assertEqual(len(self.shows("screen")), 2)
        device.show_base(None)
        self.assertEqual(self.shows("screen")[-1][2].ops, first[2].ops)  # 画面没了：退回深色底
        device.show_base(None, (0, 0, 0))
        self.assertEqual(self.shows("screen")[-1][2].ops, [("rect", 0, 0, 640, 480, ("rgb", 0, 0, 0))])
        device.close()
        self.assertEqual([e for e in self.log if e[0] == "close"], [("close", "touch"), ("close", "ui"), ("close", "screen")])

    def test_without_overlay_falls_back_to_single_layer_approximation(self) -> None:
        device = self.device(channel_error=True)
        self.assertIn("界面叠加层用不了", self.err.getvalue())
        self.assertEqual(self.shows("screen"), [])
        canvas = device.canvas()
        canvas.fill(CLEAR)  # 没有画面：深色底
        self.assertEqual(canvas.img.ops, [("rect", 0, 0, 640, 480, ("rgb", *UNDER))])
        device.show_base(FRAME)
        self.assertEqual(self.shows("screen"), [])  # 单层：画面不单独推，等界面重画
        canvas = device.canvas()
        self.assertEqual((canvas.img.width, canvas.img.source.width), (640, 256))  # 界面画在放大的画面上
        canvas.fill(CLEAR)
        canvas.rect(0, 0, 640, 110, glass((52, 54, 77), 176))
        canvas.rect(0, 200, 640, 40, glass((255, 255, 255), 0))
        canvas.text(10, 10, "炒番茄", glass((255, 255, 255), 128), 30)
        self.assertEqual(canvas.img.ops, [
            ("rect", 0, 0, 640, 110, ("rgb", 52, 54, 77)),  # 半透明换成盖在深色底上的不透明颜色
            ("text", 10, 10, "炒番茄", ("rgb", 154, 155, 166)),
        ])
        device.show(canvas)
        self.assertIs(self.shows("screen")[-1][2], canvas.img)
        self.assertIsNot(device.canvas().img, canvas.img)  # 下次重画是新的一张，旧界面不残留

    def test_bad_frame_shows_dark_base(self) -> None:
        from contextlib import redirect_stderr

        device = self.device(from_bytes_error=True)
        with redirect_stderr(self.err):
            self.assertIs(device.show_base(FRAME), False)  # 告诉页面：画面没上屏
        self.assertIn("取景画面转不成图像", self.err.getvalue())
        self.assertEqual(self.shows("screen")[-1][2].ops, [("rect", 0, 0, 640, 480, ("rgb", *UNDER))])

    def test_bad_frame_on_single_layer_is_reported_too(self) -> None:
        from contextlib import redirect_stderr

        device = self.device(channel_error=True, from_bytes_error=True)
        with redirect_stderr(self.err):
            device.show_base(FRAME)
            self.assertIs(device.canvas().picture, False)  # 单层在重画界面时才转换：这一帧就是深色底
            self.assertIs(device.show_base(FRAME), False)

    def test_canvas_says_whether_picture_is_in_it(self) -> None:
        self.assertIsNone(self.device().canvas().picture)  # 两层：画面不在界面这张图上
        device = self.device(channel_error=True)
        self.assertIs(device.canvas().picture, False)
        device.show_base(FRAME)
        self.assertIs(device.canvas().picture, True)
        FAIL.add("resize")  # 放大失败：深色底，页面不退出
        from contextlib import redirect_stderr

        with redirect_stderr(self.err):
            self.assertIs(device.canvas().picture, False)

    def test_base_show_error_code_counts_as_failure(self) -> None:
        from contextlib import redirect_stderr

        device = self.device()
        with redirect_stderr(self.err):
            for name, shown in (("ERR_NONE", True), ("ERR_RUNTIME", False), ("ERR_NOT_READY", False)):
                with self.subTest(name):
                    RESULT[:] = [types.SimpleNamespace(name=name)]
                    self.assertIs(device.show_base(FRAME), shown)
        self.assertEqual(self.err.getvalue().count("底层画面推不上去"), 1)

    def test_base_show_integer_code(self) -> None:
        # err.Err 的编号固定，ERR_NONE 是 0、其余都不是 0：绑定要是直接返回整数，非零就是失败。
        from contextlib import redirect_stderr

        device = self.device()
        with redirect_stderr(self.err):
            for value, shown in ((0, True), (-1, False), (13, False), (True, True), (None, True)):
                with self.subTest(value=value):
                    RESULT[:] = [value]
                    self.assertIs(device.show_base(FRAME), shown)

    def test_base_layer_failure_does_not_stop_the_page(self) -> None:
        from contextlib import redirect_stderr

        device = self.device(show_error=True)  # 例如板上 show 不认 fit 参数
        with redirect_stderr(self.err):
            self.assertIs(device.show_base(FRAME), False)
            device.show_base(None)
        self.assertEqual(self.err.getvalue().count("底层画面推不上去"), 1)  # 只提示一次
        canvas = device.canvas()
        device.show(canvas)
        self.assertIs(self.shows("ui")[-1][2], canvas.img)  # 界面照常

    def overlay_fails(self, step: str, lost_frame: bool = True) -> None:
        from contextlib import redirect_stderr

        device = self.device()
        self.assertIsNotNone(device.ui)
        FAIL.add(step)
        with redirect_stderr(self.err):
            canvas = device.canvas()
            canvas.fill(CLEAR)
            canvas.rect(0, 0, 640, 110, glass((52, 54, 77), 176))
            canvas.text(10, 10, "炒番茄", (255, 255, 255), 30)
            shown = device.show(canvas)
        self.assertIsNone(device.ui)  # 叠加层关掉，退回单层
        self.assertIn(("close", "ui"), self.log)
        self.assertIs(shown, not lost_frame)  # 画到一半才出错：这一帧没上屏，页面马上按单层重画
        self.assertEqual(self.err.getvalue().count("界面叠加层用不了"), 1)
        canvas = device.canvas()  # 之后都是单层
        self.assertEqual(canvas.img.format, "RGB888")
        canvas.fill(CLEAR)
        canvas.text(10, 10, "炒番茄", (255, 255, 255), 30)
        self.assertIs(device.show(canvas), True)
        self.assertIs(self.shows("screen")[-1][2], canvas.img)

    def test_bgra_image_failure_falls_back_to_single_layer(self) -> None:
        self.overlay_fails("bgra", lost_frame=False)  # 建图就失败：当场换成单层画布

    def test_from_rgba_failure_falls_back_to_single_layer(self) -> None:
        self.overlay_fails("rgba")

    def test_ui_show_failure_falls_back_to_single_layer(self) -> None:
        self.overlay_fails("ui_show")


class PixelTest(DeviceCase):
    """真正画出来的像素。BGRA 图上 draw_rect 会混合、draw_circle 是替换：同一块底板不能因此深浅不一。"""

    def values(self, canvas, box: tuple[int, int, int, int]) -> set[tuple[int, int, int, int]]:  # noqa: ANN001
        self.assertIsNone(canvas.failed)
        x, y, w, h = box
        return {split(canvas.img.at(i, j)) for i in range(x, x + w) for j in range(y, y + h)}

    def test_round_rect_is_one_colour(self) -> None:
        canvas = self.device().canvas()
        canvas.round_rect(100, 100, 200, 84, 42, glass((52, 54, 77), 176))
        ink = (77, 54, 52, 176)  # 内存里是 B G R A
        self.assertEqual(self.values(canvas, (90, 90, 220, 104)), {(0, 0, 0, 0), ink})
        self.assertEqual(self.values(canvas, (142, 100, 116, 84)) | self.values(canvas, (100, 141, 200, 2)), {ink})

    def test_outline_and_bars_replace_what_is_below(self) -> None:
        canvas = self.device().canvas()
        canvas.fill(glass((216, 106, 78), 222))
        canvas.rect(0, 0, 640, 110, glass((52, 54, 77), 176))
        canvas.outline(524, 18, 92, 44, 22, glass((255, 255, 255), 140), glass((52, 54, 77), 150))
        self.assertEqual(self.values(canvas, (0, 110, 640, 370)), {(78, 106, 216, 222)})
        self.assertEqual(self.values(canvas, (0, 0, 520, 110)), {(77, 54, 52, 176)})
        self.assertEqual(
            self.values(canvas, (524, 18, 92, 44)), {(77, 54, 52, 176), (255, 255, 255, 140), (77, 54, 52, 150)}
        )

    def test_rect_edges_and_clipping(self) -> None:
        for kwargs in ({}, {"channel_error": True}):  # 界面层、单层
            with self.subTest(**kwargs):
                device = self.device(**kwargs)
                canvas = device.canvas()
                canvas.fill((9, 9, 9))
                under = self.values(canvas, (0, 0, 640, 480))
                self.assertEqual(len(under), 1)
                color = glass((52, 54, 77), 176) if not kwargs else (1, 2, 3)
                canvas.rect(600, 470, 100, 100, color)  # 越界：裁掉，不报错
                canvas.rect(10, 20, 3, 1, color)
                (new,) = self.values(canvas, (600, 470, 40, 10))
                self.assertNotIn(new, under)
                self.assertEqual(self.values(canvas, (10, 20, 3, 1)), {new})
                around = self.values(canvas, (9, 19, 5, 1)) | self.values(canvas, (9, 21, 5, 1))
                self.assertEqual(around | {split(canvas.img.at(9, 20)), split(canvas.img.at(13, 20))}, under)

    def test_text_leaves_no_hole_in_panel(self) -> None:
        canvas = self.device().canvas()
        canvas.round_rect(100, 100, 200, 84, 18, glass((52, 54, 77), 176))
        canvas.text(130, 120, "炒番茄", (255, 255, 255), 30, bold=True)
        found = self.values(canvas, (120, 110, 60, 40))
        self.assertIn((255, 255, 255, 255), found)  # 字是实的
        self.assertGreater(len(found), 2)  # 有抗锯齿边
        for b, g, r, a in found:
            self.assertTrue(77 <= b and 54 <= g and 52 <= r and 176 <= a, (b, g, r, a))

    def check(self, **kwargs):  # noqa: ANN003, ANN202
        from check_maix_canvas import Check

        device = self.device(**kwargs)
        return Check(device.image, device.fonts)

    def test_board_self_check_passes(self) -> None:
        check = self.check()
        self.assertEqual(check.run(), [])
        self.assertIn("画一屏", "".join(check.notes))

    def test_board_self_check_finds_blended_rects(self) -> None:
        # 换回会混合的 draw_rect：自检要报出坐标和值。
        from unittest import mock

        from nomacook_page.maix_device import MaixCanvas

        def blended(canvas, x, y, w, h, color) -> None:  # noqa: ANN001
            canvas._paint(lambda: canvas.img.draw_rect(x, y, w, h, canvas._color(color), thickness=-1))

        check = self.check()
        with mock.patch.object(MaixCanvas, "rect", blended):
            check.panels()
            check.edges()
        text = "\n".join(check.problems)
        self.assertRegex(text, r"各种不透明度的底板：\(\d+,\d+\) 应该是 52,54,77,\d+，实际 \d+,\d+,\d+,\d+")
        self.assertIn("矩形 10,20,30,40：(10,20) 应该是 52,54,77,176，实际 36,37,53,121", text)
        self.assertIn("矩形 600,460,100,90：画不出来", text)  # 越界的矩形抛异常

    def test_board_self_check_finds_bad_text(self) -> None:
        from unittest import mock

        check = self.check()
        panel = glass((52, 54, 77), 176)

        def paint(canvas) -> None:  # noqa: ANN001
            canvas.rect(0, 0, 100, 60, panel)
            canvas.text(20, 20, "好了", (255, 255, 255), 30)

        bare = check.shapes("好的", paint)
        check.texts("好的", paint, bare)
        self.assertEqual(check.problems, [])
        with mock.patch.object(FakeImage, "draw_string", lambda img, x, y, *a, **k: img.data.__setitem__(y * 640 + x, 0)):
            check.texts("打洞", paint, bare)
        self.assertIn("打洞 的文字：(20,20)", check.problems[0])
        check.problems.clear()

        def outside(canvas) -> None:  # noqa: ANN001
            canvas.text(300, 300, "好了", (255, 255, 255), 30)

        check.texts("没有底板", outside, check.shapes("没有底板", outside))
        self.assertIn("没有底板 的文字：(301,300)", check.problems[0])

    def test_board_self_check_opens_no_device(self) -> None:
        import ast

        tree = ast.parse((ROOT / "scripts" / "check_maix_canvas.py").read_text())
        imported = [a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "maix" for a in n.names]
        self.assertEqual(imported, ["image"])


if __name__ == "__main__":
    unittest.main()
