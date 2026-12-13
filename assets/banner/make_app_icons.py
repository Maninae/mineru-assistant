"""Render the web app's icon set from the banner's aurora fox, so the home-screen icon matches the brand.

    /usr/bin/python3 assets/banner/make_app_icons.py   ->  app/static/icons/

Writes apple-touch-icon-180.png, icon-192.png, icon-512.png, icon-512-maskable.png, and the two SVG
wrappers (favicon.svg, apple-touch-icon.svg), keeping every file name the app already references.
Needs Pillow. After running it, bump SHELL_CACHE in app/static/sw.js so installed apps refetch.

- The fox is the stroke mask (`mask.png`) coloured by the logo source (`logo_source.jpg`) on the banner's navy.
- The SVGs embed a small PNG: the strokes are a raster gradient, so there is no vector original to draw.
- iOS ignores icon changes on an existing home-screen shortcut; remove and re-add it to see a new icon.
"""
import base64
import io
from pathlib import Path

from PIL import Image, ImageFilter

BANNER_DIR = Path(__file__).resolve().parent
ICON_DIR = BANNER_DIR.parent.parent / "app" / "static" / "icons"
STROKE_MASK_PNG = BANNER_DIR / "mask.png"
LOGO_SOURCE_JPG = BANNER_DIR / "logo_source.jpg"

GROUND_RGB = (26, 24, 58)  # #1a183a, the banner's navy
MASTER_PX = 1024           # rendered large, then downsampled for each size
GLOW_BLUR_FRACTION = 0.027  # of the tile width
GLOW_OPACITY = 0.55
# Strokes fill most of a full-bleed tile (iOS and "any" icons are cropped to the platform's own shape).
FULL_BLEED_STROKE_SCALE = 0.80
# Maskable icons may be cropped to a circle 80% of the tile wide, so the fox stays inside that.
MASKABLE_STROKE_SCALE = 0.60
SVG_EMBED_PX = 128


def render_fox_tile(stroke_scale: float) -> Image.Image:
    """Return a square RGB tile: glowing fox strokes centred on navy, the strokes `stroke_scale` of the tile wide."""
    logo = Image.open(LOGO_SOURCE_JPG).convert("RGB")
    stroke_mask = Image.open(STROKE_MASK_PNG).convert("L").resize(logo.size, Image.LANCZOS)
    strokes = logo.copy()
    strokes.putalpha(stroke_mask)
    strokes = strokes.crop(stroke_mask.getbbox())

    resize_ratio = (MASTER_PX * stroke_scale) / max(strokes.size)
    strokes = strokes.resize(
        (round(strokes.width * resize_ratio), round(strokes.height * resize_ratio)), Image.LANCZOS
    )
    stroke_layer = Image.new("RGBA", (MASTER_PX, MASTER_PX), (0, 0, 0, 0))
    stroke_layer.paste(strokes, ((MASTER_PX - strokes.width) // 2, (MASTER_PX - strokes.height) // 2))

    glow_layer = stroke_layer.filter(ImageFilter.GaussianBlur(MASTER_PX * GLOW_BLUR_FRACTION))
    glow_layer.putalpha(glow_layer.getchannel("A").point(lambda alpha: round(alpha * GLOW_OPACITY)))

    tile = Image.new("RGBA", (MASTER_PX, MASTER_PX), GROUND_RGB + (255,))
    tile.alpha_composite(glow_layer)
    tile.alpha_composite(stroke_layer)
    return tile.convert("RGB")


def write_png(tile: Image.Image, size_px: int, file_name: str) -> None:
    """Downsample the tile to size_px and save it into the app's icon folder."""
    tile.resize((size_px, size_px), Image.LANCZOS).save(ICON_DIR / file_name, optimize=True)


def write_svg_wrapper(tile: Image.Image, file_name: str) -> None:
    """Save an SVG that shows the tile as an embedded PNG (keeps the app's .svg icon paths working)."""
    png_bytes = io.BytesIO()
    tile.resize((SVG_EMBED_PX, SVG_EMBED_PX), Image.LANCZOS).save(png_bytes, format="PNG", optimize=True)
    encoded_png = base64.b64encode(png_bytes.getvalue()).decode("ascii")
    svg_text = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {SVG_EMBED_PX} {SVG_EMBED_PX}" '
        f'width="{SVG_EMBED_PX}" height="{SVG_EMBED_PX}">\n'
        f'  <image width="{SVG_EMBED_PX}" height="{SVG_EMBED_PX}" href="data:image/png;base64,{encoded_png}"/>\n'
        "</svg>\n"
    )
    (ICON_DIR / file_name).write_text(svg_text)


def main() -> None:
    """Build every icon file the web app references."""
    full_bleed_tile = render_fox_tile(FULL_BLEED_STROKE_SCALE)
    maskable_tile = render_fox_tile(MASKABLE_STROKE_SCALE)
    write_png(full_bleed_tile, 180, "apple-touch-icon-180.png")
    write_png(full_bleed_tile, 192, "icon-192.png")
    write_png(full_bleed_tile, 512, "icon-512.png")
    write_png(maskable_tile, 512, "icon-512-maskable.png")
    write_svg_wrapper(full_bleed_tile, "favicon.svg")
    write_svg_wrapper(full_bleed_tile, "apple-touch-icon.svg")
    for built_file in sorted(ICON_DIR.iterdir()):
        print(f"{built_file.stat().st_size:>8}  {built_file.name}")


if __name__ == "__main__":
    main()
