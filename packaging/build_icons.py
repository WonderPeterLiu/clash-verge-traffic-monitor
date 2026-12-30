#!/usr/bin/env python3
"""生成 macOS 应用图标（.icns）与菜单栏模板图。

用法（需要 Pillow 与 numpy）：
    python3 packaging/build_icons.py

产物：
    packaging/icons/app_master_1024.png       母版
    packaging/icons/AppIcon.iconset/          各尺寸图标
    clash_traffic_monitor/static/app.icns     应用图标（PyInstaller 与 Info.plist 使用）
    clash_traffic_monitor/static/menubar.png  菜单栏模板图 18pt
    clash_traffic_monitor/static/menubar@2x.png  菜单栏模板图 36pt
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
ICON_DIR = ROOT / "packaging" / "icons"
ICONSET_DIR = ICON_DIR / "AppIcon.iconset"
STATIC_DIR = ROOT / "clash_traffic_monitor" / "static"

CANVAS = 1024
TILE_INSET = 100
TILE_SIZE = CANVAS - TILE_INSET * 2
TILE_RADIUS = 186

# 与看板一致的品牌色：蓝 -> 青，琥珀色高亮
BLUE = (37, 99, 235)     # #2563EB
TEAL = (13, 148, 136)    # #0D9488
AMBER_TOP = (253, 230, 138)
AMBER_BOTTOM = (245, 158, 11)


def tile_mask() -> Image.Image:
    mask = Image.new("L", (CANVAS, CANVAS), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle(
        (TILE_INSET, TILE_INSET, TILE_INSET + TILE_SIZE, TILE_INSET + TILE_SIZE),
        radius=TILE_RADIUS,
        fill=255,
    )
    return mask


def gradient_tile() -> Image.Image:
    """蓝绿对角渐变 + 左上高光，返回 824x824 RGBA。"""
    y, x = np.mgrid[0:TILE_SIZE, 0:TILE_SIZE].astype(np.float32)
    t = np.clip((x + y) / (2.0 * (TILE_SIZE - 1)), 0.0, 1.0)
    # smoothstep 让过渡更柔和
    t = t * t * (3.0 - 2.0 * t)
    rgb = np.zeros((TILE_SIZE, TILE_SIZE, 3), dtype=np.float32)
    for channel in range(3):
        rgb[..., channel] = BLUE[channel] * (1.0 - t) + TEAL[channel] * t

    # 左上角柔和高光
    dist = np.sqrt((x - TILE_SIZE * 0.26) ** 2 + (y - TILE_SIZE * 0.18) ** 2)
    glow = np.clip(1.0 - dist / (TILE_SIZE * 0.72), 0.0, 1.0) ** 2 * 0.34
    rgb = rgb * (1.0 - glow[..., None]) + 255.0 * glow[..., None]

    # 右下角轻微压暗，增加体积感
    shade = np.clip((x + y) / (2.0 * TILE_SIZE) - 0.55, 0.0, 1.0) * 0.30
    rgb *= 1.0 - shade[..., None]

    alpha = np.full((TILE_SIZE, TILE_SIZE, 1), 255.0, dtype=np.float32)
    rgba = np.concatenate([rgb, alpha], axis=-1).clip(0, 255).astype(np.uint8)
    return Image.fromarray(rgba, mode="RGBA")


def draw_bars(layer: Image.Image) -> None:
    """在透明图层上绘制 4 根圆角柱（最后一根为琥珀高亮）。"""
    width = 104
    gap = 56
    left = (TILE_SIZE - (width * 4 + gap * 3)) // 2
    baseline = 642
    heights = [196, 318, 444, 566]
    radius = 52

    for index, height in enumerate(heights):
        x0 = TILE_INSET + left + index * (width + gap)
        y1 = TILE_INSET + baseline
        y0 = y1 - height
        bar = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        if index < 3:
            alpha = (150, 200, 242)[index]
            bar.paste((255, 255, 255, alpha), (0, 0, width, height))
        else:
            top = np.array(AMBER_TOP, dtype=np.float32)
            bottom = np.array(AMBER_BOTTOM, dtype=np.float32)
            grad = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
            colors = (top[None, :] * (1.0 - grad) + bottom[None, :] * grad).astype(np.uint8)
            col = np.repeat(colors[:, None, :], width, axis=1)
            bar = Image.fromarray(col, mode="RGB").convert("RGBA")
        mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, fill=255)
        layer.paste(bar, (x0, y0), mask)


def build_master() -> Image.Image:
    canvas = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))

    # 底部投影
    shadow = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (TILE_INSET, TILE_INSET + 16, TILE_INSET + TILE_SIZE, TILE_INSET + TILE_SIZE + 16),
        radius=TILE_RADIUS,
        fill=(8, 20, 40, 96),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(26))
    canvas.alpha_composite(shadow)

    layer_mask = tile_mask()
    tile = gradient_tile().convert("RGBA")
    tile.putalpha(layer_mask.crop(
        (TILE_INSET, TILE_INSET, TILE_INSET + TILE_SIZE, TILE_INSET + TILE_SIZE)
    ))
    tile = _place(tile, TILE_INSET)

    # 柱状图图层：先投影，再实体
    bars = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    draw_bars(bars)

    alpha = bars.getchannel("A")
    bar_shadow = Image.new("RGBA", (CANVAS, CANVAS), (6, 18, 32, 255))
    bar_shadow.putalpha(alpha.point(lambda value: int(value * 0.32)))
    bar_shadow = bar_shadow.filter(ImageFilter.GaussianBlur(14))
    shifted = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    shifted.paste(bar_shadow, (0, 10))

    inner = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    inner.alpha_composite(shifted)
    inner.alpha_composite(bars)
    # 用圆角面板裁剪，避免阴影溢出图标
    clipped = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    clipped.paste(inner, (0, 0), layer_mask)

    tile.alpha_composite(clipped)

    # 细内描边，提升边缘清晰度
    border = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle(
        (TILE_INSET + 3, TILE_INSET + 3, TILE_INSET + TILE_SIZE - 3, TILE_INSET + TILE_SIZE - 3),
        radius=TILE_RADIUS - 3,
        outline=(255, 255, 255, 46),
        width=5,
    )
    tile.alpha_composite(border)

    canvas.alpha_composite(tile)
    return canvas


def _place(image: Image.Image, inset: int) -> Image.Image:
    canvas = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    canvas.paste(image, (inset, inset))
    return canvas


def build_iconset(master: Image.Image) -> Path:
    if ICONSET_DIR.exists():
        shutil.rmtree(ICONSET_DIR)
    ICONSET_DIR.mkdir(parents=True)
    specs = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
        ("icon_512x512@2x.png", 1024),
    ]
    for name, size in specs:
        resized = master.resize((size, size), Image.LANCZOS)
        resized.save(ICONSET_DIR / name, format="PNG")
    return ICONSET_DIR


def build_menubar_template() -> tuple[Image.Image, Image.Image]:
    """生成 18pt / 36pt 的单色模板图：左箭头向上、右箭头向下。"""
    scale = 8
    size = 18 * scale
    big = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    ink = (0, 0, 0, 255)

    def stroke(points: list[tuple[float, float]], width: int) -> None:
        scaled = [(x * scale, y * scale) for x, y in points]
        draw.line(scaled, fill=ink, width=width, joint="curve")
        radius = width // 2
        for px, py in scaled:
            draw.ellipse((px - radius, py - radius, px + radius, py + radius), fill=ink)

    line = int(1.75 * scale)
    # 左：向上箭头
    stroke([(5.2, 13.6), (5.2, 5.0)], line)
    stroke([(2.6, 7.4), (5.2, 4.8), (7.8, 7.4)], line)
    # 右：向下箭头
    stroke([(12.8, 4.4), (12.8, 13.0)], line)
    stroke([(10.2, 10.6), (12.8, 13.2), (15.4, 10.6)], line)

    img_2x = big.resize((36, 36), Image.LANCZOS)
    img_1x = big.resize((18, 18), Image.LANCZOS)
    return img_1x, img_2x


def main() -> int:
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)

    master = build_master()
    master_path = ICON_DIR / "app_master_1024.png"
    master.save(master_path)

    iconset = build_iconset(master)
    icns_path = STATIC_DIR / "app.icns"
    subprocess.run(
        ["iconutil", "-c", "icns", str(iconset), "-o", str(icns_path)],
        check=True,
    )

    img_1x, img_2x = build_menubar_template()
    img_1x.save(STATIC_DIR / "menubar.png", format="PNG")
    img_2x.save(STATIC_DIR / "menubar@2x.png", format="PNG")

    print(f"master : {master_path}")
    print(f"icns   : {icns_path} ({icns_path.stat().st_size} bytes)")
    print(f"menubar: {STATIC_DIR / 'menubar.png'}, {STATIC_DIR / 'menubar@2x.png'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
