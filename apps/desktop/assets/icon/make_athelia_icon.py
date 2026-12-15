#!/usr/bin/env python3
"""Generate the original Athelia icon (ATH-ELIA-BRAND-01): a lowercase pixel `a` (wordmark
Variant A: weak-shaded top-left corner and lower counter) on a near-black rounded tile, off-white
glyph, subtle secondary grey shading. No gradients, 3D effects or text.

Run from the repo root: python apps/desktop/assets/icon/make_athelia_icon.py
Writes (Windows + Linux + generic PNG assets; macOS .icns/.icon are left untouched):
  apps/desktop/assets/icon.ico
  apps/desktop/assets/icon-prod/icon.ico
  apps/desktop/assets/icon/art-512.png, icon-1024.png, linux/<sizes>.png
  apps/desktop/assets/icon-prod/icon.png, art-512.png, 32x32.png, 64x64.png, 128x128.png,
                              128x128@2x.png, linux/<sizes>.png
"""
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent
PROD = ASSETS / "icon-prod"

TILE = (17, 17, 17, 255)      # near-black #111111
STEM = (242, 242, 242, 255)   # off-white #F2F2F2
WEAK = (90, 90, 90, 255)      # subtle secondary grey #5A5A5A

# Variant A glyph `a`: 4 cols x 5 ink rows (rows 1..5 of the 24x42 cell), '#' stem, '.' weak.
A_GLYPH = [
    ".###",
    "...#",
    "####",
    "#..#",
    "####",
]

# Draw at 1024 logical px, supersampled 4x then LANCZOS down for clean small sizes.
S = 4
N = 1024
canvas = Image.new("RGBA", (N * S, N * S), (0, 0, 0, 0))
d = ImageDraw.Draw(canvas)
# Rounded tile: near-black background, generous corner radius (~22%).
margin = 24
d.rounded_rectangle([margin * S, margin * S, (N - margin) * S, (N - margin) * S], radius=224 * S, fill=TILE)

# Glyph: 4 x 5 blocks, block = B logical px, centred with generous padding.
B = 114
gw, gh = 4 * B, 5 * B
x0 = (N - gw) // 2
y0 = (N - gh) // 2
for r, row in enumerate(A_GLYPH):
    for c, ch in enumerate(row):
        if ch == " ":
            continue
        col = WEAK if ch == "." else STEM
        d.rectangle([(x0 + c * B) * S, (y0 + r * B) * S, (x0 + (c + 1) * B) * S - 1, (y0 + (r + 1) * B) * S - 1], fill=col)

master = canvas.resize((N, N), Image.LANCZOS)


def at(size: int) -> Image.Image:
    return master.resize((size, size), Image.LANCZOS)


def save_png(path: Path, size: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    at(size).save(path, "PNG", optimize=True)


ICO_SIZES = [16, 20, 24, 32, 40, 48, 64, 96, 128, 256]


def save_ico(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Pillow writes every requested size from the master; 256 is PNG, smaller frames BMP.
    master.save(path, format="ICO", sizes=[(s, s) for s in ICO_SIZES])


def main():
    save_ico(ASSETS / "icon.ico")
    save_ico(PROD / "icon.ico")
    # Generic / macOS-art source PNGs (macOS .icns itself is produced on macOS from these).
    save_png(HERE / "art-512.png", 512)
    save_png(HERE / "icon-1024.png", 1024)
    for s in (16, 22, 24, 32, 48, 64, 128, 256):
        save_png(HERE / "linux" / f"{s}.png", s)
    save_png(PROD / "icon.png", 512)
    save_png(PROD / "art-512.png", 512)
    save_png(PROD / "32x32.png", 32)
    save_png(PROD / "64x64.png", 64)
    save_png(PROD / "128x128.png", 128)
    save_png(PROD / "128x128@2x.png", 256)
    for s in (16, 22, 24, 32, 48, 64, 128, 256):
        save_png(PROD / "linux" / f"{s}.png", s)
    # inspection sheet at the requested sizes (written beside this script, not packaged)
    sheet = Image.new("RGBA", (900, 300), (245, 245, 245, 255))
    x = 20
    for s in (16, 24, 32, 48, 64, 128, 256):
        sheet.alpha_composite(at(s), (x, 20))
        x += s + 16
    out = HERE / "athelia-icon-inspect.png"
    sheet.convert("RGB").save(out)
    print("icon written; inspect:", out)


if __name__ == "__main__":
    main()
