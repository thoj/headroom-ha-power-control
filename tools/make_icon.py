"""Draw Headroom's icon: hourly bars kept under a ceiling, the gap above them the headroom.

Writes custom_components/headroom/brand/icon.png (256 px) and icon@2x.png (512 px), which
Home Assistant 2026.3 and later shows for a custom integration. Needs Pillow, which the
Home Assistant test environment has:

    .venv-ha/bin/python tools/make_icon.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "custom_components" / "headroom" / "brand"
WORK = 2048  # Drawn large, then scaled down for smooth edges.

TOP = (20, 184, 166)  # Teal, light at the top ...
BOTTOM = (15, 82, 87)  # ... dark at the bottom.
BAR = (255, 255, 255)
CEILING = (251, 191, 36)  # Amber: the budget.


def _gradient(size: int) -> Image.Image:
    column = Image.new("RGBA", (1, size))
    for y in range(size):
        t = y / (size - 1)
        rgb = (round(a + (b - a) * t) for a, b in zip(TOP, BOTTOM, strict=True))
        column.putpixel((0, y), (*rgb, 255))
    return column.resize((size, size))


def draw() -> Image.Image:
    s = WORK
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, s - 1, s - 1), radius=round(s * 0.22), fill=255)
    icon = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    icon.paste(_gradient(s), (0, 0), mask)

    d = ImageDraw.Draw(icon)
    floor = round(s * 0.80)
    ceiling = round(s * 0.30)
    left, right = round(s * 0.20), round(s * 0.80)
    gap = round(s * 0.05)
    heights = (0.56, 0.88, 0.46, 0.70)  # Share of floor to ceiling; the second just fits.
    width = (right - left - gap * (len(heights) - 1)) / len(heights)
    for i, h in enumerate(heights):
        x0 = left + i * (width + gap)
        top = floor - (floor - ceiling) * h
        alpha = 255 if h == max(heights) else 215
        d.rounded_rectangle(
            (round(x0), round(top), round(x0 + width), floor),
            radius=round(width * 0.22),
            fill=(*BAR, alpha),
        )

    line = round(s * 0.045)
    d.rounded_rectangle(
        (round(s * 0.14), ceiling - line, round(s * 0.86), ceiling),
        radius=line // 2,
        fill=(*CEILING, 255),
    )
    return icon


def main() -> None:
    OUT.mkdir(exist_ok=True)
    icon = draw()
    for name, size in (("icon.png", 256), ("icon@2x.png", 512)):
        icon.resize((size, size), Image.Resampling.LANCZOS).save(OUT / name, optimize=True)
        print(OUT / name)


if __name__ == "__main__":
    main()
