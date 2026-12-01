"""PS Vita trophy icon resolution, upscaling, LiveArea ICON0 composition, and generic placeholder generator.

No trophy images are committed in a port repository; all icons are resolved at build time into `<port>/work/trophies/`:
  - Steam achievement icons (64x64 or 256x256 JPGs) are converted to 240x240 RGBA PNG with Lanczos resampling.
    Lanczos is chosen over nearest-neighbour because 64->240 is a non-integer 3.75x scale (nearest-neighbour
    produces uneven 3px/4px bands) and 256->240 is a 0.9375x downscale (nearest-neighbour drops arbitrary rows
    and columns).
  - ICON0.PNG (320x176 RGBA) is composed by cover-cropping the game's LiveArea/store art when available, or
    drawn with the generic banner placeholder otherwise.
  - Platinum (which does not exist on Steam) and any offline/missing trophy icons are drawn at build time with
    a deterministic, grade-tinted Pillow medallion placeholder.
"""

from __future__ import annotations

import io
import math
import os
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from vitakit import common
from vitakit.downgrade import livearea

ICON0_SIZE = (320, 176)
TROPHY_ICON_SIZE = (240, 240)

# Grade palettes: (bg_top, bg_bottom, frame_outer, frame_inner, fill_circle, text_color)
_GRADE_PALETTES: dict[str, tuple[tuple[int, int, int], ...]] = {
    'P': ((14, 20, 34), (20, 30, 50), (168, 212, 240), (92, 138, 178), (22, 38, 62), (242, 236, 220)),
    'G': ((28, 22, 14), (42, 32, 16), (232, 184, 72), (164, 122, 42), (56, 42, 18), (246, 238, 214)),
    'S': ((20, 22, 28), (32, 36, 44), (196, 204, 214), (124, 134, 148), (40, 44, 54), (240, 242, 246)),
    'B': ((22, 16, 18), (38, 22, 18), (212, 140, 88), (144, 88, 52), (54, 30, 20), (242, 232, 214)),
}

# Candidate LiveArea/store art files (prefer wide full-color images close to 320x176's 1.82 aspect ratio).
_LIVEAREA_STORE_PREFERRED = ('capsule.jpg', 'header.jpg', 'hero.jpg', 'capsule_616x353.jpg', 'header.png')
_LIVEAREA_OUTPUT_PREFERRED = ('splash.png', 'pic0.png', 'bg0.png', 'icon0.png')

_FONT_CANDIDATES = (
    'segoeuib.ttf',
    'arialbd.ttf',
    'DejaVuSans-Bold.ttf',
    'LiberationSans-Bold.ttf',
)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    win_fonts = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Fonts'
    search_dirs = [win_fonts, Path('/usr/share/fonts/truetype/dejavu'), Path('/usr/share/fonts/truetype/liberation')]
    for name in _FONT_CANDIDATES:
        for folder in search_dirs:
            candidate = folder / name
            if candidate.is_file():
                try:
                    return ImageFont.truetype(str(candidate), size=size)
                except OSError:
                    continue
        try:
            return ImageFont.truetype(name, size=size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _vertical_gradient(size: tuple[int, int], top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
    width, height = size
    img = Image.new('RGBA', size)
    draw = ImageDraw.Draw(img)
    denom = max(height - 1, 1)
    for y in range(height):
        t = y / denom
        rgb = tuple(round(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        draw.line([(0, y), (width - 1, y)], fill=(*rgb, 255))
    return img


def _fit_text(draw: ImageDraw.ImageDraw, text: str, max_width: int, start_size: int, min_size: int = 12):
    for size in range(start_size, min_size - 1, -2):
        font = _load_font(size)
        bbox = draw.textbbox((0, 0), text, font=font)
        if bbox[2] - bbox[0] <= max_width:
            return font, bbox
    font = _load_font(min_size)
    return font, draw.textbbox((0, 0), text, font=font)


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    center: tuple[int, int],
    text: str,
    fill: tuple[int, int, int, int],
    font,
):
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    x = center[0] - w // 2 - bbox[0]
    y = center[1] - h // 2 - bbox[1]
    draw.text((x, y), text, fill=fill, font=font)


def _star_points(cx: float, cy: float, outer_r: float, inner_r: float, points: int = 5) -> list[tuple[float, float]]:
    coords: list[tuple[float, float]] = []
    for i in range(points * 2):
        angle = -math.pi / 2 + i * math.pi / points
        r = outer_r if i % 2 == 0 else inner_r
        coords.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    return coords


def _short_monogram(label: str, trophy_id: int) -> str:
    tokens = re.findall(r'[A-Za-z0-9]+', label.upper())
    if not tokens:
        return f'#{trophy_id}'
    if len(tokens) == 1:
        return tokens[0][:3]
    return ''.join(tok[0] for tok in tokens[:3])


def _short_plate(label: str, grade: str, trophy_id: int) -> str:
    if grade == 'P':
        return 'PLATINUM'
    clean = ' '.join(label.split()).upper()
    if not clean:
        return f'TROPHY {trophy_id:02d}'
    return clean if len(clean) <= 18 else clean[:17].rstrip() + '.'


def draw_trophy_placeholder(grade: str, label: str, trophy_id: int) -> Image.Image:
    """Render a deterministic 240x240 RGBA medallion placeholder for Platinum or offline/fallback trophies."""
    palette = _GRADE_PALETTES.get(grade, _GRADE_PALETTES['B'])
    bg_top, bg_bot, outer, inner, fill_circle, text_rgb = palette
    w, h = TROPHY_ICON_SIZE
    img = _vertical_gradient(TROPHY_ICON_SIZE, bg_top, bg_bot)
    draw = ImageDraw.Draw(img)

    # Double frame + corner studs
    draw.rectangle([6, 6, w - 7, h - 7], outline=(*outer, 255), width=4)
    draw.rectangle([14, 14, w - 15, h - 15], outline=(*inner, 255), width=2)
    for cx, cy in ((22, 22), (w - 26, 22), (22, h - 26), (w - 26, h - 26)):
        draw.rectangle([cx, cy, cx + 6, cy + 6], fill=(*outer, 255))

    # Central medallion
    cx, cy, radius = w // 2, 104, 62
    draw.ellipse(
        [cx - radius, cy - radius, cx + radius, cy + radius],
        fill=(*fill_circle, 255),
        outline=(*outer, 255),
        width=5,
    )
    r_in = radius - 9
    draw.ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], outline=(*inner, 255), width=2)

    if grade == 'P':
        draw.polygon(_star_points(cx, cy + 2, 36, 15), fill=(*text_rgb, 255))
    else:
        mono = _short_monogram(label, trophy_id)
        font, _ = _fit_text(draw, mono, max_width=76, start_size=40, min_size=18)
        _draw_centered_text(draw, (cx, cy), mono, (*text_rgb, 255), font)

    # Bottom nameplate bar
    plate_text = _short_plate(label, grade, trophy_id)
    draw.rectangle([24, 184, w - 25, 214], fill=(*bg_top, 255), outline=(*inner, 255), width=2)
    plate_font, _ = _fit_text(draw, plate_text, max_width=w - 64, start_size=18, min_size=11)
    _draw_centered_text(draw, (cx, 199), plate_text, (*outer, 255), plate_font)
    return img


def draw_icon0_placeholder(title: str) -> Image.Image:
    """Render a deterministic 320x176 RGBA banner placeholder when no LiveArea or store art is available."""
    w, h = ICON0_SIZE
    img = _vertical_gradient(ICON0_SIZE, (18, 16, 26), (34, 18, 24))
    draw = ImageDraw.Draw(img)

    outer = (224, 160, 72, 255)
    inner = (186, 74, 78, 255)
    band = (178, 98, 102, 255)
    cream = (242, 236, 218, 255)

    # Horizontal accent band
    draw.rectangle([0, 108, w - 1, 126], fill=band)

    # Double border
    draw.rectangle([4, 4, w - 5, h - 5], outline=outer, width=3)
    draw.rectangle([10, 10, w - 11, h - 11], outline=inner, width=1)

    display_title = ' '.join(title.split()).upper() or 'TROPHIES'
    title_font, _ = _fit_text(draw, display_title, max_width=w - 40, start_size=34, min_size=14)
    _draw_centered_text(draw, (w // 2, 54), display_title, cream, title_font)

    sub_font = _load_font(16)
    _draw_centered_text(draw, (w // 2, 92), 'TROPHIES', outer, sub_font)
    for dx in (-68, 68):
        cx, cy, r = w // 2 + dx, 92, 6
        draw.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)], fill=inner)

    return img


def encode_png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.convert('RGBA').save(buf, format='PNG')
    return buf.getvalue()


def convert_icon_image(path: Path, size: tuple[int, int]) -> Image.Image:
    """Open an image, convert to RGBA, and resize to `size` using Lanczos resampling."""
    with Image.open(path) as img:
        rgba = img.convert('RGBA')
        if rgba.size != size:
            rgba = rgba.resize(size, Image.Resampling.LANCZOS)
        return rgba


def _find_livearea_image(
    port_obj,
    *,
    icon_source: str | None = None,
    allow_fetch: bool = False,
) -> Path | None:
    """Locate an already-fetched LiveArea store or output image for ICON0.PNG composition."""
    livearea_dir = port_obj.work / 'livearea'
    store_dir = livearea_dir / 'store'

    if icon_source:
        for base in (store_dir, livearea_dir, port_obj.root):
            candidate = base / icon_source
            if candidate.is_file():
                return candidate

    # If the port has [livearea] configured and any expected store file is missing, fetch it (best-effort)
    # under `port_obj`'s bound port context so `--port DIR` works from any working directory.
    if allow_fetch and port_obj.section('livearea'):
        try:
            from vitakit import port as ports

            with ports.use(port_obj):
                expected_sources = livearea.sources()
                missing = {name: spec for name, spec in expected_sources.items() if not (store_dir / name).is_file()}
                if missing:
                    livearea.fetch(missing)
        except Exception as error:
            common.log(f'Trophies: note: LiveArea store art unavailable for ICON0.PNG ({error})')

    if icon_source:
        for base in (store_dir, livearea_dir, port_obj.root):
            candidate = base / icon_source
            if candidate.is_file():
                return candidate
        return None

    # Auto-detect best available wide store/LiveArea image.
    for name in _LIVEAREA_STORE_PREFERRED:
        candidate = store_dir / name
        if candidate.is_file():
            return candidate
    if store_dir.is_dir():
        # Any landscape image in store/ (excluding transparent logos).
        for candidate in sorted(store_dir.iterdir()):
            if candidate.is_file() and candidate.suffix.lower() in ('.jpg', '.jpeg', '.png'):
                if 'logo' in candidate.stem.lower():
                    continue
                try:
                    with Image.open(candidate) as img:
                        if img.width >= img.height:
                            return candidate
                except OSError:
                    continue
    for name in _LIVEAREA_OUTPUT_PREFERRED:
        candidate = livearea_dir / name
        if candidate.is_file():
            return candidate
    return None


def find_icon0_source(
    port_obj,
    *,
    explicit_icon: Path | None = None,
    icon_source: str | None = None,
    allow_fetch_livearea: bool = False,
) -> Path | None:
    """Locate the input image file that `compose_icon0` will use without decoding or encoding it."""
    if explicit_icon is not None and explicit_icon.is_file():
        return explicit_icon
    return _find_livearea_image(port_obj, icon_source=icon_source, allow_fetch=allow_fetch_livearea)


def compose_icon0(
    port_obj,
    *,
    title: str,
    explicit_icon: Path | None = None,
    icon_source: str | None = None,
    icon_crop: tuple[int, int, int, int] | None = None,
    allow_fetch_livearea: bool = False,
    pre_resolved_source: Path | None = None,
    source_already_checked: bool = False,
) -> tuple[Image.Image, Path | None]:
    """Compose ICON0.PNG (320x176 RGBA) from an explicit path, LiveArea/store art, or the generic placeholder.
    Returns `(image, source_path_or_None)`."""
    if explicit_icon is not None:
        if explicit_icon.is_file():
            try:
                return convert_icon_image(explicit_icon, ICON0_SIZE), explicit_icon
            except OSError as error:
                common.log(
                    f'Trophies: warning: could not read explicit [trophies].icon {explicit_icon} ({error}); '
                    'falling back to LiveArea/placeholder'
                )
        else:
            common.log(
                f'Trophies: warning: explicit [trophies].icon {explicit_icon} not found; '
                'falling back to LiveArea/placeholder'
            )

    source_path = (
        pre_resolved_source
        if source_already_checked
        else _find_livearea_image(port_obj, icon_source=icon_source, allow_fetch=allow_fetch_livearea)
    )
    if source_path is None and icon_source:
        common.log(
            f'Trophies: warning: [trophies].icon_source {icon_source!r} not found in LiveArea or port root; '
            'using placeholder'
        )
    if source_path is not None:
        try:
            with Image.open(source_path) as img:
                rgb = img.convert('RGB')
                composed = livearea.cover(rgb, ICON0_SIZE, box=icon_crop).convert('RGBA')
                return composed, source_path
        except OSError as error:
            common.log(f'Trophies: warning: could not read LiveArea image {source_path} ({error}); using placeholder')

    return draw_icon0_placeholder(title), None
