#!/usr/bin/env python3
"""板上自检：MaixPy 画出来的底板、按钮和文字，像素和设计的是不是一样。

    python3 scripts/check_maix_canvas.py

只在内存里画图，不开显示、触摸和摄像头，可以在别的程序运行时跑。用正式的 MaixCanvas 画每一屏，
逐像素检查，打印通过，或不一致的坐标和值（像素写成 R,G,B,A）。有不一致时退出码是 1。
另外打印每一屏的绘制耗时、只重画计时卡、模糊、摄像头进程转发和读画面的耗时（用随机数据，不碰摄像头）。
"""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "cam_app"), str(ROOT / "scripts")]

from nomacook_page import camera_host, preview, recorder, screens, tape  # noqa: E402
from nomacook_page.canvas import FROST, HEIGHT, SIZES, UNDER, WIDTH, Color  # noqa: E402
from nomacook_page.maix_device import MaixCanvas, blur, load_fonts  # noqa: E402
from nomacook_page.screens import BUTTON_H, CARDS, CORAL, INK, WHITE, draw  # noqa: E402
from render_cam_pages import NOW, samples  # noqa: E402

GLASS = (255, 255, 255, FROST)  # 磨砂玻璃在界面层上的颜色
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

    def frost(self, x: int, y: int, w: int, h: int) -> None:
        self.rect(x, y, w, h, GLASS)  # type: ignore[arg-type]


class Texts(MaixCanvas):
    """照常画，记下文字颜色。"""

    def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        super().__init__(*args, **kwargs)
        self.inks: set[Color] = set()
        self.edged: list[tuple[int, int, int, int]] = []  # 描边字占的地方：直接画在画面上，另外检查

    def text(self, x: int, y: int, s: str, color: Color, size: int, bold: bool = False) -> None:
        if s:
            self.inks.add(color)
        super().text(x, y, s, color, size, bold)

    def edged_text(self, x: int, y: int, s: str, color: Color, edge: Color, size: int, bold: bool = False) -> None:
        self.edged.append((x - 3, y - 3, x + self.measure(s, size) + 4, y + size * 3 // 2))
        super().edged_text(x, y, s, color, edge, size, bold)


def memory(color: tuple[int, ...]) -> int:
    """这种颜色在 BGRA8888 图里的 32 位值。"""
    r, g, b, a = (*color, 255)[:4]
    return b | g << 8 | r << 16 | a << 24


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
        """底板和按钮：每个像素都正好是最后画上去的那种颜色，没画到的是全透明；玻璃底整块同一个 alpha。"""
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
        """文字：只落在底板上（落在全透明处看不清），颜色在底板和文字颜色之间。描边字另外看：白字紧挨着的
        像素都不透明，也就是四周都有描边。"""
        canvas = self.canvas(Texts)
        paint(canvas)
        values = self.pixels(canvas)
        for left, top, right, bottom in canvas.edged:
            bare = array("I", bare)
            for y in range(top, bottom):
                row = range(y * WIDTH + left, y * WIDTH + right)
                bad = [i for i in row if values[i] == memory(WHITE) and 0 in (values[i - 1], values[i + 1], values[i - WIDTH], values[i + WIDTH])]
                self.differ(f"{name} 的描边字", values, [(i, "四周有描边") for i in bad])
                bare[row.start : row.stop] = values[row.start : row.stop]  # 下面不再看这一块
        inks = [split(memory(color)) for color in canvas.inks]
        pairs = {pair for pair in set(zip(bare, values)) if pair[0] != pair[1]}
        wrong = set()
        for old, new in pairs:
            o, n = split(old), split(new)
            between = any(all(min(a, c) - 1 <= b <= max(a, c) + 1 for a, b, c in zip(o, n, ink)) for ink in inks)
            if o[3] == 0 or not between:
                wrong.add((old, new))
        if wrong:
            i = next(i for i, pair in enumerate(zip(bare, values)) if pair in wrong)
            self.differ(f"{name} 的文字", values, [(i, f"在底板 {shown(bare[i])} 和文字颜色之间")], len(wrong))
        if inks and not {memory(color) for color in canvas.inks} & set(values):
            self.problems.append(f"{name} 的文字：没有一个像素是文字本来的颜色")

    def pages(self) -> None:
        for name, controller in samples().items():
            page = controller.page(NOW)

            def paint(canvas, page=page) -> None:  # noqa: ANN001
                draw(canvas, page)

            self.texts(name, paint, self.shapes(name, paint))
            start = time.perf_counter()
            for _ in range(3):
                canvas = self.canvas()
                paint(canvas)
            spent = (time.perf_counter() - start) / 3 * 1000
            note = f"画一屏 {name} {spent:.1f} ms"
            if page.screen in CARDS and not page.collapsed:
                start = time.perf_counter()
                for _ in range(10):
                    CARDS[page.screen](canvas, page)
                note += f"，只重画计时卡 {(time.perf_counter() - start) * 100:.1f} ms"
            if canvas.panes:
                note += f"，底层每张模糊 {self.blur_cost(canvas.panes):.2f} ms"
            self.notes.append(note)

    def blur_cost(self, panes) -> float:  # noqa: ANN001
        """一张 256×192 的取景画面转成图像并模糊这几块玻璃，比只转图像多用的毫秒。"""
        data = bytes(range(256)) * (192 * 3)

        def spend(panes) -> float:  # noqa: ANN001
            start = time.perf_counter()
            for _ in range(10):
                img = self.image.from_bytes(256, 192, self.image.Format.FMT_RGB888, data)
                blur(self.image, img, 256, 192, panes)
            return (time.perf_counter() - start) * 100

        return max(0.0, spend(panes) - spend(()))

    def labels(self) -> None:
        """每种按钮上的字：上下留白最多差 2 像素。"""
        big = [*screens.LABELS.values(), "提交中…"]
        makers = {f"{s}（大）": lambda c, s=s: screens.big_button(c, "x", s, 228, 184, CORAL) for s in big}
        makers["收起"] = lambda c: screens.fold_button(c, False)
        makers["展开"] = lambda c: screens.fold_button(c, True)
        makers["退出"] = screens.exit_pill
        makers["退出（提示屏）"] = lambda c: screens.light_exit(c, 32, 168)
        found = []
        for name, make in makers.items():
            bare, full = self.canvas(Shapes), self.canvas()
            button = make(bare)
            make(full)
            rows = [i // WIDTH for i, (a, b) in enumerate(zip(self.pixels(bare), self.pixels(full))) if a != b]
            if not rows:
                self.problems.append(f"按钮「{name}」：字没画出来")
                continue
            top, bottom = min(rows) - button.y, button.y + button.h - 1 - max(rows)
            found.append(f"{name} {top}/{bottom}")
            if abs(top - bottom) > 2:
                self.problems.append(f"按钮「{name}」：字没有居中，上面空 {top}，下面空 {bottom}")
        self.notes.append("按钮文字上下留白（上/下）：" + "，".join(found))

    def progress(self) -> None:
        """进度条每一段都在自己的 8 像素高度里，两端对称、不鼓。"""
        for count in (1, 5, 12, 15):
            canvas = self.canvas()
            screens.progress(canvas, screens.BAR_Y, count // 2, count, CORAL, WHITE, screens.WIDE_L, screens.WIDE_R)
            values = self.pixels(canvas)
            rows = [[value != 0 for value in values[i * WIDTH : (i + 1) * WIDTH]] for i in range(screens.BAR_Y + 30)]
            filled = [any(row[x] for row in rows) for x in range(WIDTH)] + [False]
            edges = [x for x in range(1, WIDTH + 1) if filled[x] != filled[x - 1]]
            if len(edges) != 2 * min(count, 12):
                self.problems.append(f"{count} 步的进度条：画出了 {len(edges) // 2} 段")
            for left, right in zip(edges[::2], edges[1::2]):
                part = [[on and left <= x < right for x, on in enumerate(row)] for row in rows]
                found = bulges(part, left, screens.BAR_Y, right - left, 8)
                if found:
                    self.problems.append(f"{count} 步的进度条，x={left} 那一段：{found}")

    def feeding(self) -> None:
        """摄像头进程转发一帧、缩小、写画面，页面读一张：分开计时。用随机数据和自己的临时目录。"""
        width, height, frames = 512, 384, 30
        data = os.urandom(width * height * 3)
        with tempfile.TemporaryDirectory(dir="/dev/shm" if os.path.isdir("/dev/shm") else None) as folder:
            path = os.path.join(folder, "check.rgb")

            def spend(times: int, step) -> float:  # noqa: ANN001
                start = time.perf_counter()
                for _ in range(times):
                    step()
                return (time.perf_counter() - start) / times * 1000

            small, w, h = preview.shrink(data, width, height)
            frame = preview.Frame(w, h, 1, small)
            shrink = spend(10, lambda: preview.shrink(data, width, height))
            write = spend(10, lambda: preview.write(path, frame))
            read = spend(10, lambda: preview.read(path))
            (source, feed), (sink, out) = os.pipe(), os.pipe()

            def send() -> None:
                with os.fdopen(feed, "wb") as file:
                    for _ in range(frames):
                        file.write(len(data).to_bytes(4, "little") + data)

            def drain() -> None:
                while os.read(sink, 1 << 20):
                    pass

            # 和 Harness 连着时一样：帧直接写进它的管道。
            mine, theirs = socket.socketpair()
            host = camera_host.Host(theirs, [], os.getppid())
            host.client = camera_host.Client(mine, out)
            helpers = [threading.Thread(target=run, daemon=True) for run in (send, drain)]
            for helper in helpers:
                helper.start()
            with os.fdopen(source, "rb") as src:
                start = time.thread_time()
                camera_host.forward(src, host, width, height, path, os.path.join(folder, "record"), os.path.join(folder, "view"))
                forward = (time.thread_time() - start) / frames * 1000
            host.drop()
            theirs.close()
            for helper in helpers:
                helper.join()
            os.close(sink)
        self.notes.append(
            f"摄像头进程：转发一帧平均 {forward:.2f} ms CPU（含每 {camera_host.EVERY} 帧一次的缩小 {shrink:.2f} ms、写画面 {write:.2f} ms）；"
            f"页面读一张 {read:.2f} ms"
        )

    def recording(self) -> None:
        """开录屏时多出来的耗时：摄像头进程交一帧、页面交一页界面、录制进程压缩。只在内存里，不建录像文件。"""
        width, height = 512, 384
        try:
            from sample_kitchen import camera_frame

            data = camera_frame(width, height)  # 接近真实画面；随机噪声比真实画面难压得多，量出来偏大
        except ImportError:
            self.notes.append("录屏：没有 PIL，录不了")
            return
        page = self.canvas()
        page.glass(24, 100, 592, 200, 24)
        page.center_text(320, 160, "02:30", INK, 88)

        def spend(times: int, step) -> float:  # noqa: ANN001
            start = time.perf_counter()
            for _ in range(times):
                step()
            return (time.perf_counter() - start) / times * 1000

        with tempfile.TemporaryDirectory(dir="/dev/shm" if os.path.isdir("/dev/shm") else None) as room:
            frame = spend(10, lambda: camera_host.Handover(room).give(1, width, height, data))
            form, pixels = page.pixels()
            meta = {"format": form, "width": WIDTH, "height": HEIGHT}
            ui = spend(5, lambda: tape.put(room, tape.UI, meta, page.pixels()[1]))
        whole = spend(3, lambda: tape.Screen().encode(meta, pixels))
        jpeg = "，".join(f"{name} {cost:.2f} ms" for name, cost in recorder.compare_encoders(width, height, data, 10).items())
        self.notes.append(
            f"录屏：摄像头进程交一帧 {frame:.2f} ms，页面交一页 {ui:.2f} ms（只在开录屏时有）；"
            f"录制进程压一帧 JPEG：{jpeg}（start 选快的），压整页界面 {whole:.2f} ms"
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
        for step in (self.edges, self.rounds, self.progress, self.panels, self.labels, self.pages, self.strings, self.single_layer, self.feeding, self.recording):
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
    print(f"没通过，{len(problems)} 处不一致" if problems else "通过：每块卡片、按钮和文字的像素都和设计一致，玻璃底浓度一致，圆角不鼓，按钮文字居中")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
