#!/usr/bin/env python3
"""在电脑上把一次 CAM 录屏（.ncr）合成 MP4。需要 ffmpeg 和 Pillow。

    python scripts/compose_recording.py nomacook-20261227-153000.ncr [--out 目录] [--ffmpeg 路径]

输出到同名目录（或 --out）：
- screen.mp4   画面加界面，和 CAM 屏幕一样（磨砂玻璃的模糊、半透明都在）；取景用的是摄像头原尺寸，比屏幕上清楚。
- clean.mp4    没有界面的纯画面，和 screen.mp4 一样长，可以逐帧对齐。
- summary.txt  时长、实际帧率、丢帧、最长间隔。

都是 1280×960、固定 30 fps、H.264、yuv420p，没有声音。每一帧按录制时的时间戳取当时最新的画面和界面，丢了帧就
多停一会儿，不会变快。断电、强杀留下的半截文件照样能合成到坏掉的地方为止。
"""

from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Iterator

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cam_app"))

from PIL import Image  # noqa: E402

from nomacook_page import tape  # noqa: E402
from nomacook_page.canvas import UNDER, frosted  # noqa: E402

SIZE = (1280, 960)
FPS = 30
SECOND = 1_000_000_000


@dataclass
class Index:
    """各条记录的 (时间, 内容位置, 长度)。先整个过一遍，内容用到时再读。"""

    frames: list[tuple[int, int, int]] = field(default_factory=list)
    screens: list[tuple[int, int, int]] = field(default_factory=list)
    first: int = 0
    last: int = 0
    dropped: int = 0
    screens_dropped: int = 0
    reason: str = ""  # 正常写了结尾才有
    lost: int = 0  # 末尾坏掉、没用上的字节

    @property
    def start(self) -> int:
        """从第一帧画面开始；一帧都没有时从头开始。"""
        return self.frames[0][0] if self.frames else self.first

    @property
    def seconds(self) -> float:
        return (self.last - self.start) / SECOND


def index(file: BinaryIO) -> Index:
    found = Index()
    seqs: dict[bytes, int] = {}
    good = 0
    for entry in tape.entries(file):
        good = entry.at + len(entry.body)
        found.first = found.first or entry.t
        found.last = max(found.last, entry.t)
        if entry.kind == tape.END:
            found.reason = json.loads(entry.body)["reason"]
        if entry.kind not in (tape.PICTURE, tape.SCREEN):
            continue
        # 序号变小是摄像头重开过，不算丢。
        missed = max(0, entry.seq - seqs.get(entry.kind, entry.seq - 1) - 1)
        seqs[entry.kind] = entry.seq
        place = entry.t, entry.at, len(entry.body)
        if entry.kind == tape.PICTURE:
            found.frames.append(place)
            found.dropped += missed
        else:
            found.screens.append(place)
            found.screens_dropped += missed
    found.lost = file.seek(0, io.SEEK_END) - good
    return found


class Layer:
    """放大好的界面层。"""

    def __init__(self, screen: tape.Screen) -> None:
        meta = screen.meta
        size = meta["width"], meta["height"]
        self.picture = meta["picture"]
        self.panes = tuple(tuple(pane) for pane in meta["panes"])
        self.mask = None  # None：不透明，画面已经在里面（单层显示）
        data = bytes(screen.data)
        if meta["format"] == "BGRA":
            whole = Image.frombytes("RGBA", size, data, "raw", "BGRA")
            self.mask = whole.getchannel("A").resize(SIZE, Image.Resampling.NEAREST)
            self.color = whole.convert("RGB").resize(SIZE, Image.Resampling.NEAREST)
        else:
            self.color = Image.frombytes("RGB", size, data).resize(SIZE, Image.Resampling.NEAREST)


def compose(picture: Image.Image | None, large: Image.Image, layer: Layer | None) -> Image.Image:
    """屏幕上的样子。picture 是原尺寸的画面，large 是放大好的。"""
    if layer is None:
        return large
    if layer.mask is None:
        return layer.color
    if picture is None or not layer.picture:
        base = Image.new("RGB", SIZE, UNDER)  # 屏幕上没有画面时是深色底
    else:
        base = large.copy()
        if layer.panes:
            soft, where = frosted(picture, layer.panes, SIZE)
            base.paste(soft, (0, 0), where)
    base.paste(layer.color, (0, 0), layer.mask)
    return base


def render(file: BinaryIO, found: Index) -> Iterator[tuple[bytes, bytes]]:
    """按 30 fps 逐帧给出 (screen, clean) 的 RGB 像素。"""

    def body(place: tuple[int, int, int]) -> bytes:
        file.seek(place[1])
        return file.read(place[2])

    black = Image.new("RGB", SIZE)
    picture, large, layer = None, black, None
    screen = tape.Screen()
    frame = ui = -1
    pair = black.tobytes(), black.tobytes()
    for number in range(max(1, round(found.seconds * FPS))):
        now = found.start + number * SECOND // FPS
        new_frame, new_ui = frame, ui
        while new_frame + 1 < len(found.frames) and found.frames[new_frame + 1][0] <= now:
            new_frame += 1
        while new_ui + 1 < len(found.screens) and found.screens[new_ui + 1][0] <= now:
            new_ui += 1
            screen.decode(body(found.screens[new_ui]))  # 界面是增量：一张都不能跳
        if new_ui != ui:
            layer = Layer(screen)
        if new_frame != frame:
            picture = Image.open(io.BytesIO(body(found.frames[new_frame]))).convert("RGB")
            large = picture.resize(SIZE, Image.Resampling.BICUBIC)
        if (new_frame, new_ui) != (frame, ui):
            frame, ui = new_frame, new_ui
            pair = compose(picture, large, layer).tobytes(), large.tobytes()
        yield pair


def encoder(ffmpeg: str, path: Path) -> subprocess.Popen:
    # 按 BT.709 转换并写明，播放器和剪辑软件不用猜，颜色才不会偏。
    color = "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709"
    return subprocess.Popen(
        [ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{SIZE[0]}x{SIZE[1]}",
         "-r", str(FPS), "-i", "-", "-an", "-vf", color, "-c:v", "libx264",
         "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)],
        stdin=subprocess.PIPE,
    )  # fmt: skip


def summary(source: Path, found: Index) -> str:
    gaps = [(b[0] - a[0]) / SECOND for a, b in zip(found.frames, found.frames[1:])]
    if found.frames:
        gaps.append((found.last - found.frames[-1][0]) / SECOND)
    ending = f"正常写完（{found.reason}）" if found.reason else "没有结尾（断电、被杀或还在录），合成到最后一条完整记录"
    if found.lost:
        ending += f"，末尾 {found.lost} 字节不完整，没用上"
    seconds = found.seconds
    return "\n".join([
        f"录像：{source.name}",
        f"时长：{int(seconds) // 60} 分 {seconds % 60:.1f} 秒",
        f"画面：{len(found.frames)} 帧，平均每秒 {len(found.frames) / seconds if seconds else 0:.1f} 帧，丢 {found.dropped} 帧",
        f"最长间隔：{max(gaps, default=0):.2f} 秒没有新画面",
        f"界面：{len(found.screens)} 张，丢 {found.screens_dropped} 张",
        f"结尾：{ending}",
    ]) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("recording", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg", help="ffmpeg 的路径，默认从 PATH 里找")
    args = parser.parse_args()
    ffmpeg = shutil.which(args.ffmpeg)
    if ffmpeg is None:
        sys.exit("没有找到 ffmpeg。先 brew install ffmpeg，或用 --ffmpeg 指定路径。")
    out = args.out or args.recording.with_suffix("")
    with args.recording.open("rb") as file:
        found = index(file)
        if not found.frames and not found.screens:
            sys.exit("里面没有可用的画面。")
        out.mkdir(parents=True, exist_ok=True)
        text = summary(args.recording, found)
        print(text, end="", flush=True)
        jobs = [encoder(ffmpeg, out / name) for name in ("screen.mp4", "clean.mp4")]
        total = max(1, round(found.seconds * FPS))
        try:
            for number, pair in enumerate(render(file, found), 1):
                for job, raw in zip(jobs, pair):
                    job.stdin.write(raw)  # type: ignore[union-attr]
                if number % (FPS * 60) == 0:
                    print(f"合成 {number * 100 // total}%", flush=True)
        except BrokenPipeError:
            pass  # ffmpeg 自己停了，原因已经打在上面
        finally:
            for job in jobs:
                try:
                    job.stdin.close()  # type: ignore[union-attr]
                except BrokenPipeError:
                    pass
        if any([job.wait() for job in jobs]):
            sys.exit("ffmpeg 出错，没有合成完。")
    (out / "summary.txt").write_text(text, encoding="utf-8")
    print(f"好了：{out}/screen.mp4、clean.mp4、summary.txt")


if __name__ == "__main__":
    main()
