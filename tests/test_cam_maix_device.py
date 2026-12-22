"""板上显示的两层用法，用假的 maix 模块核对调用：画面推底层、界面推叠加层、颜色用 from_rgba 明写不透明；
叠加层打不开时退回单层；没有画面或画面转不成图像时是深色底。"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))
sys.path.insert(0, str(ROOT / "scripts"))

from nomacook_page.canvas import UNDER, baseline  # noqa: E402
from nomacook_page.preview import Frame  # noqa: E402
from nomacook_page.screens import BUTTON_H, INK, WHITE  # noqa: E402
from tests.fake_maix import CURRENT, FONTS, Pixels, above, glyph, split, text_size  # noqa: E402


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
    def __init__(self, width: int, height: int) -> None:
        self.width, self.height = lambda: width, lambda: height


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
    image.load_font = lambda name, path, size: FONTS.__setitem__(name, size)
    image.set_default_font = lambda name: CURRENT.__setitem__(0, FONTS[name])
    image.string_size = lambda s, scale=1.0: Size(*text_size(s))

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

    def test_two_layers_picture_below_ui_above(self) -> None:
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
        canvas.rect(0, 0, 640, 110, INK)
        canvas.text(10, 10, "炒番茄", WHITE, 30)
        self.assertEqual(canvas.img.ops, [
            ("rect", 0, 0, 640, 110, ("rgba", *INK, 1.0)),  # 明写 alpha=1
            ("text", 10, 10 + baseline(30) - above("炒番茄") - 1, "炒番茄", ("rgba", *WHITE, 1.0)),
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

    def test_without_overlay_falls_back_to_single_layer(self) -> None:
        device = self.device(channel_error=True)
        self.assertIn("界面叠加层用不了", self.err.getvalue())
        self.assertEqual(self.shows("screen"), [])
        canvas = device.canvas()
        self.assertEqual(canvas.img.ops, [("rect", 0, 0, 640, 480, ("rgb", *UNDER))])  # 没有画面：深色底
        device.show_base(FRAME)
        self.assertEqual(self.shows("screen"), [])  # 单层：画面不单独推，等界面重画
        canvas = device.canvas()
        self.assertEqual((canvas.img.width, canvas.img.source.width), (640, 256))  # 界面画在放大的画面上
        canvas.rect(0, 0, 640, 110, INK)
        self.assertEqual(canvas.img.ops, [("rect", 0, 0, 640, 110, ("rgb", *INK))])  # 其余地方还是画面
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
            canvas.rect(0, 0, 640, 110, INK)
            canvas.text(10, 10, "炒番茄", (255, 255, 255), 30)
            shown = device.show(canvas)
        self.assertIsNone(device.ui)  # 叠加层关掉，退回单层
        self.assertIn(("close", "ui"), self.log)
        self.assertIs(shown, not lost_frame)  # 画到一半才出错：这一帧没上屏，页面马上按单层重画
        self.assertEqual(self.err.getvalue().count("界面叠加层用不了"), 1)
        canvas = device.canvas()  # 之后都是单层
        self.assertEqual(canvas.img.format, "RGB888")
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
    """真正画出来的像素：同一块底板一种颜色，只有全透明和不透明，圆角不鼓。"""

    def values(self, canvas, box: tuple[int, int, int, int]) -> set[tuple[int, int, int, int]]:  # noqa: ANN001
        self.assertIsNone(canvas.failed)
        x, y, w, h = box
        return {split(canvas.img.at(i, j)) for i in range(x, x + w) for j in range(y, y + h)}

    def test_card_is_one_colour_and_opaque(self) -> None:
        canvas = self.device().canvas()
        canvas.round_rect(100, 100, 200, 84, 42, INK)
        ink = (*INK[::-1], 255)  # 内存里是 B G R A
        self.assertEqual(self.values(canvas, (90, 90, 220, 104)), {(0, 0, 0, 0), ink})
        self.assertEqual(self.values(canvas, (142, 100, 116, 84)) | self.values(canvas, (100, 141, 200, 2)), {ink})

    def test_round_shapes_stay_inside_their_box(self) -> None:
        # 圆头直径是 2r+1：不能比条身高，否则细条两端鼓成圆点（负责人 2026-12-22 板上看到）。
        from check_maix_canvas import bulges

        for h in (3, 4, 5, 6, 7, 8, 26, 27, 38, 43, 44, 45, 83, BUTTON_H):
            for w in (h, h + 1, 90, 151):
                for r in (3, 14, h // 2, h):
                    with self.subTest(w=w, h=h, r=r):
                        canvas = self.device().canvas()
                        canvas.round_rect(20, 30, w, h, r, INK)
                        rows = [[canvas.img.at(x, y) != 0 for x in range(10, w + 40)] for y in range(20, h + 50)]
                        self.assertEqual(bulges(rows, 10, 10, w, h), "")
        for h in (26, 27, 44, 45, BUTTON_H):
            with self.subTest(outline=h):
                canvas = self.device().canvas()
                canvas.outline(20, 30, 100, h, h // 2, WHITE, INK)
                at = lambda x, y: split(canvas.img.at(x, y))  # noqa: E731
                white = [[at(x, y)[3] != 0 for x in range(10, 140)] for y in range(20, h + 50)]
                inside = [[at(x, y) == (*INK[::-1], 255) for x in range(10, 140)] for y in range(20, h + 50)]
                self.assertEqual(bulges(white, 10, 10, 100, h), "")
                self.assertEqual(bulges(inside, 12, 12, 96, h - 4), "")  # 描边上下左右都是 2 像素

    def test_board_self_check_finds_bulging_ends(self) -> None:
        from unittest import mock

        from nomacook_page.maix_device import MaixCanvas

        def bulging(canvas, x, y, w, h, r, color) -> None:  # noqa: ANN001
            """用 draw_circle 当圆头：半径 h//2 比条身高 2 像素，(h-1)//2 正中凸出一个尖。"""
            r = min(w, h - less) // 2
            canvas.rect(x + r, y, w - 2 * r, h, color)
            for cx in (x + r, x + w - r - 1):
                for cy in (y + r, y + h - r - 1):
                    canvas.img.draw_circle(cx, cy, r, canvas._color(color), thickness=-1)

        check = self.check()
        check.rounds()
        self.assertEqual(check.problems, [])
        for less, words in ((0, "高 6 的圆角条：超出"), (1, "高 44 的圆角条：两端正中凸出一个尖")):
            check.problems.clear()
            with mock.patch.object(MaixCanvas, "round_rect", bulging):
                check.rounds()
            self.assertIn(words, "\n".join(check.problems))

    def test_text_sits_on_the_same_baseline_as_the_previews(self) -> None:
        # Codex 第 4 轮建议 2：string_size 的高度含基线以下的部分，draw_string 定基线时不含。有没有下沿、
        # 有没有标点，基线都要落在同一行，和电脑渲染的一样。
        canvas = self.device().canvas()
        for size in (22, 30, 60):
            for text in ("炒番茄", "02:30", "说…", "gy", "做菜，2分y", "NomaCook"):
                with self.subTest(text, size=size):
                    canvas.img.ops.clear()
                    canvas.text(130, 120, text, (255, 255, 255), size)
                    self.assertEqual(canvas.img.ops[-1][2] + above(text) + 1, 120 + baseline(size))
                    self.assertGreaterEqual(glyph("y")[1], glyph("炒")[1])

    def test_rect_edges_and_clipping(self) -> None:
        for kwargs in ({}, {"channel_error": True}):  # 界面层、单层
            with self.subTest(**kwargs):
                device = self.device(**kwargs)
                canvas = device.canvas()
                canvas.fill((9, 9, 9))
                under = self.values(canvas, (0, 0, 640, 480))
                self.assertEqual(len(under), 1)
                canvas.rect(600, 470, 100, 100, INK)  # 越界：裁掉，不报错
                canvas.rect(10, 20, 3, 1, INK)
                (new,) = self.values(canvas, (600, 470, 40, 10))
                self.assertNotIn(new, under)
                self.assertEqual(self.values(canvas, (10, 20, 3, 1)), {new})
                around = self.values(canvas, (9, 19, 5, 1)) | self.values(canvas, (9, 21, 5, 1))
                self.assertEqual(around | {split(canvas.img.at(9, 20)), split(canvas.img.at(13, 20))}, under)

    def test_text_on_card_stays_opaque(self) -> None:
        canvas = self.device().canvas()
        canvas.round_rect(100, 100, 200, 84, 18, INK)
        canvas.text(130, 110, "炒番茄", WHITE, 30, bold=True)
        found = self.values(canvas, (120, 105, 60, 60))
        self.assertIn((255, 255, 255, 255), found)  # 字是实的
        self.assertGreater(len(found), 2)  # 有抗锯齿边
        self.assertEqual({a for *_, a in found}, {255})

    def check(self, **kwargs):  # noqa: ANN003, ANN202
        from check_maix_canvas import Check

        device = self.device(**kwargs)
        return Check(device.image, device.fonts)

    def test_board_self_check_passes(self) -> None:
        check = self.check()
        self.assertEqual(check.run(), [])
        self.assertIn("画一屏", "".join(check.notes))

    def test_board_self_check_finds_translucent_colours(self) -> None:
        # 颜色带了 alpha：draw_rect 会混合、draw_circle 是替换，自检要报出坐标和值。
        from unittest import mock

        from nomacook_page.maix_device import MaixCanvas

        check = self.check()
        with mock.patch.object(MaixCanvas, "_color", lambda canvas, color: ("rgba", *color, 176 / 255)):
            check.edges()
        text = "\n".join(check.problems)
        self.assertIn("矩形 10,20,30,40：(10,20) 应该是 52,54,77,255，实际 36,37,53,121", text)
        self.assertIn("矩形 600,460,100,90：画不出来", text)  # 混合时越界的矩形抛异常

    def test_board_self_check_finds_bad_text(self) -> None:
        from unittest import mock

        check = self.check()

        def paint(canvas) -> None:  # noqa: ANN001
            canvas.rect(0, 0, 100, 60, INK)
            canvas.text(20, 20, "好了", (255, 255, 255), 30)

        bare = check.shapes("好的", paint)
        check.texts("好的", paint, bare)
        self.assertEqual(check.problems, [])
        with mock.patch.object(FakeImage, "draw_string", lambda img, x, y, *a, **k: img.data.__setitem__(y * 640 + x, 0)):
            check.texts("打洞", paint, bare)
        self.assertIn("打洞 的文字：(20,29)", check.problems[0])
        check.problems.clear()

        def outside(canvas) -> None:  # noqa: ANN001
            canvas.text(300, 300, "好了", (255, 255, 255), 30)

        check.texts("没有底板", outside, check.shapes("没有底板", outside))
        self.assertIn("没有底板 的文字：(301,310)", check.problems[0])

    def test_board_self_check_opens_no_device(self) -> None:
        import ast

        tree = ast.parse((ROOT / "scripts" / "check_maix_canvas.py").read_text())
        imported = [a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "maix" for a in n.names]
        self.assertEqual(imported, ["image"])


if __name__ == "__main__":
    unittest.main()
