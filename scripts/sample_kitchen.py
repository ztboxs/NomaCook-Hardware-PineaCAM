"""示意厨房：代替摄像头画面，给效果图打底。Pillow 画的，不是照片，没有人物。"""

from __future__ import annotations

import random

from PIL import Image, ImageChops, ImageDraw, ImageFilter

W, H = 640, 480
COUNTERS = {  # 台面颜色、纹理颜色
    "wood": ((168, 132, 98), (158, 122, 90)),
    "light-counter": ((236, 233, 226), (226, 222, 214)),
    "dark-counter": ((44, 43, 47), (54, 53, 58)),
    "glare": ((236, 233, 226), (226, 222, 214)),
}


def kitchen(look: str = "") -> Image.Image:
    """look："light-counter" 浅色台面、"dark-counter" 深色台面、"glare" 强光，其余是木色台面。"""
    counter, grain = COUNTERS.get(look, COUNTERS["wood"])
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    # 墙和瓷砖
    for y in range(0, 170):
        t = y / 170
        d.line([(0, y), (W, y)], fill=(int(226 - 18 * t), int(220 - 18 * t), int(206 - 20 * t)))
    for y in range(0, 170, 34):
        d.line([(0, y), (W, y)], fill=(198, 192, 178), width=2)
        off = 0 if (y // 34) % 2 == 0 else 34
        for x in range(-off, W, 68):
            d.line([(x, y), (x, y + 34)], fill=(198, 192, 178), width=2)
    # 台面（透视：近处宽）
    d.polygon([(0, 170), (W, 170), (W, H), (0, H)], fill=counter)
    for i in range(14):
        y = 176 + i * 22
        d.line([(0, y), (W, y + 4)], fill=grain, width=1)
    d.rectangle([0, 166, W, 176], fill=(120, 92, 70))
    # 灶台
    if look == "dark-counter":
        d.rectangle([0, 0, W, 166], fill=(58, 56, 60))
    d.rounded_rectangle([96, 196, 548, 452], radius=18, fill=(34, 35, 40))
    d.rounded_rectangle([104, 204, 540, 444], radius=14, fill=(46, 47, 54))
    for cx in (228, 420):
        for r, c in ((92, (58, 60, 68)), (78, (40, 41, 47)), (34, (70, 72, 80))):
            d.ellipse([cx - r, 330 - r * 0.62, cx + r, 330 + r * 0.62], outline=c, width=4)
    # 左：炒锅里的鸡蛋
    d.ellipse([132, 268, 330, 392], fill=(22, 22, 26))
    d.ellipse([142, 274, 320, 382], fill=(52, 52, 58))
    d.ellipse([150, 280, 312, 374], fill=(66, 66, 72))
    rng = random.Random(7)
    for _ in range(9):
        x, y = rng.randint(170, 280), rng.randint(296, 350)
        d.ellipse([x, y, x + rng.randint(26, 42), y + rng.randint(16, 26)], fill=(246, 206, 92))
        d.ellipse([x + 6, y + 4, x + 18, y + 11], fill=(252, 232, 150))
    d.polygon([(300, 318), (420, 268), (428, 278), (308, 332)], fill=(30, 30, 34))  # 锅柄
    # 右：汤锅
    d.ellipse([354, 262, 496, 348], fill=(150, 154, 160))
    d.rectangle([354, 300, 496, 384], fill=(140, 144, 150))
    d.ellipse([354, 342, 496, 420], fill=(128, 132, 138))
    d.ellipse([362, 268, 488, 336], fill=(96, 70, 52))
    d.ellipse([376, 278, 474, 326], fill=(176, 74, 54))  # 番茄汤底
    d.rectangle([338, 300, 356, 312], fill=(110, 114, 120))
    d.rectangle([494, 300, 512, 312], fill=(110, 114, 120))
    # 右侧砧板和番茄
    d.rounded_rectangle([560, 210, 660, 330], radius=10, fill=(214, 180, 130))
    for x, y in ((586, 236), (612, 262), (584, 288)):
        d.ellipse([x, y, x + 30, y + 26], fill=(208, 62, 48))
        d.ellipse([x + 8, y + 6, x + 22, y + 18], fill=(236, 120, 96))
    # 左侧碗
    d.ellipse([-20, 228, 70, 290], fill=(236, 236, 230))
    d.ellipse([-12, 234, 62, 270], fill=(248, 220, 150))
    # 像摄像头拍的：轻微模糊、暗角和噪点
    img = img.filter(ImageFilter.GaussianBlur(0.8))
    vignette = Image.new("L", (W, H))
    vd = ImageDraw.Draw(vignette)
    for i in range(60):
        vd.ellipse([-120 + i * 2, -100 + i * 2, W + 120 - i * 2, H + 100 - i * 2], fill=int(i * 1.6))
    img = Image.composite(img, Image.new("RGB", (W, H), (20, 20, 24)), vignette.point(lambda v: 160 + v // 1.2))
    if look == "glare":  # 窗光直射：整体过曝，上下各一片死白
        light = Image.new("L", (W, H), 90)
        for box in ([-60, -120, 420, 200], [240, 300, 760, 620]):
            ImageDraw.Draw(light).ellipse(box, fill=255)
        img = Image.composite(Image.new("RGB", (W, H), "white"), img, light.filter(ImageFilter.GaussianBlur(50)))
    noise = Image.effect_noise((W, H), 6).convert("RGB")
    return Image.blend(img, noise, 0.04)


def camera_frame(width: int = 512, height: int = 384) -> bytes:
    """一帧和摄像头差不多难压的画面（RGB888）：示意厨房加上感光颗粒，质量 85 时约 50 KB。量 JPEG 耗时用。"""
    size = width, height
    grain = Image.merge("RGB", [Image.effect_noise(size, 10) for _ in range(3)])
    return ImageChops.add(kitchen().resize(size), grain, 1, -128).tobytes()
