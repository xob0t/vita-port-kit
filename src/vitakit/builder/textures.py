"""Import textures the way Unity 2018.2's TextureImporter does for the PS Vita build.

    stream = Stream('sharedassets1.assets.resS', bytearray())
    data = texture(asset, file_name, stream)     # Texture2D release dict; image bytes appended to stream
    data = sprite(asset, placement, file_name, file_id)  # a Sprite: a single sprite's (21300000) or a sheet's

What the reference build shows (check_imported.py verifies it; check_textures.py
checks RGBA4444 and mipmaps against an editor build of generated images):
- Format: the importer's PSP2 override if it is on, else the default platform's setting
  (automatic: DXT5/DXT1 when compressed, RGBA32/RGB24 when not, by whether the image has
  alpha). The PS Vita compresses only power-of-two textures: any other size falls back to
  RGBA32 (DXT5) or RGB24 (DXT1). RGBA4444 (format 13) is taken at any size.
- Pixels are stored bottom row first, linear (not swizzled or tiled, at any size). With "alpha is
  transparency" the RGB of fully transparent texels is filled from the nearest visible texel
  (dilate()), so filtering at sprite edges does not bleed black.
- RGBA4444: one little-endian u16 per texel, R in the top nibble, A in the bottom, each channel
  the 8-bit value's top 4 bits (truncated, not rounded: v >> 4).
- Mipmaps: the levels one after another, largest first, down to 1x1 (floor(log2(max(w, h))) + 1
  of them, at any size), from mip_levels(). Built here for uncompressed power-of-two textures only.
- In an AssetBundle the .resS ends padded to a multiple of 4 bytes too (bundles.stream_file()).
- Alpha8 (format 1): the alpha channel, one byte per texel.
- Readable textures keep their pixels in the object ("image data"); every other one streams
  them from <file>.resS, appended in path ID order, each at a multiple of 4 bytes (a 1x1 RGB24
  texture is followed by 1 byte of padding; the .resS holds nothing else).
- m_LightmapFormat is 6 ("always padded") for sprites, 0 otherwise; m_ColorSpace is sRGBTexture.

What a port can ask for instead (port.toml [builder]): texture_resize stores an image at the
importer's maxTextureSize, and at powers of two when it is compressed (target_size), where Unity 2018.2 would refuse
or leave it uncompressed; texture_mipmaps = false stores one level whatever the importer says; dxt1_punch_alpha
writes DXT1 asked for an image with alpha with one-bit alpha (bc1a.py). Its hooks can repack sprite textures
(texture_repack) and name the textures UGUI draws (ui_sprite_guids), which texture_resize then stores at one scale.
"""

import hashlib
import math
import os
import struct
from functools import cache
from pathlib import Path

import numpy as np
from PIL import Image

from . import hooks, unityyaml
from .paths import OPTIONS, PROJECT, WORK

ALPHA8, RGB24, RGBA32, DXT1, DXT5, RGBA4444 = 1, 3, 4, 10, 12, 13
CUBEMAP_FILE_ID = 8900000
COMPRESSED = {DXT1: RGB24, DXT5: RGBA32}  # and what each falls back to when the PS Vita cannot use it
BUILD_TARGET = 'PSP2'
SPRITE = 8  # textureType
ALWAYS_PADDED = 6
CACHE = WORK / 'textures'
CACHE_VERSION = 4  # bump when the pixels change for the same input
FAR = 1 << 30
# Sprite pivots by the importer's alignment (9 is the custom spritePivot).
ALIGNMENTS = [(0.5, 0.5), (0, 1), (0.5, 1), (1, 1), (0, 0.5), (1, 0.5), (0, 0), (0.5, 0), (1, 0)]
SPRITE_FILE_ID = 21300000
TEXTURE_FILE_ID = 2800000


class Stream:
    """A .resS file being written (data: the bytearray build.py keeps in build.streams[name]).
    Textures append their image data in path ID order."""

    def __init__(self, name, data):
        self.name = name
        self.data = data

    def add(self, data):
        self.data += bytes(-len(self.data) % 4)
        offset = len(self.data)
        self.data += data
        return {'offset': offset, 'size': len(data), 'path': self.name}


def importer(asset):
    return meta(asset.meta_path)['TextureImporter']


@cache
def meta(path):
    # unityyaml.meta cannot open the str path AssetDB stores
    return unityyaml.meta(Path(path))


def platform(settings, target):
    for p in settings.get('platformSettings') or []:
        if p.get('buildTarget') == target:
            return p
    return None


def has_alpha(rgba, settings):
    return settings.get('alphaUsage', '1') != '0' and bool((rgba[..., 3] < 255).any())


def is_pot(n):
    return n & (n - 1) == 0


def wants_compression(settings):
    """Whether the importer asks for DXT on the PS Vita (texture_format before its power-of-two fallback)."""
    override = platform(settings, BUILD_TARGET)
    if override and override.get('overridden') == '1':
        requested = int(override.get('textureFormat', -1))
        return requested in COMPRESSED if requested >= 0 else override.get('textureCompression', '1') != '0'
    default = platform(settings, 'DefaultTexturePlatform') or {}
    requested = int(default.get('textureFormat', -1))
    return requested in COMPRESSED if requested >= 0 else default.get('textureCompression', '1') != '0'


def max_size(settings):
    """The importer's maxTextureSize for the PS Vita: its override's, else its own."""
    return int((platform(settings, BUILD_TARGET) or {}).get('maxTextureSize') or settings.get('maxTextureSize', 2048))


def nearest_pot(n, limit):
    """The power of two nearest n on a log scale, at most limit."""
    return min(limit, 1 << max(0, round(math.log2(max(1, n)))))


def npot_scale(n, mode, limit):
    """Unity's TextureImporterNPOTScale (1: ToNearest linear half-up, 2: ToLarger, 3: ToSmaller), capped at limit."""
    if n <= 1:
        return 1
    if is_pot(n):
        return min(limit, n)
    lo = 1 << (n.bit_length() - 1)
    hi = lo << 1
    if mode == 2:
        return min(limit, hi)
    if mode == 3:
        return min(limit, lo)
    return min(limit, lo if (n - lo) < (hi - n) else hi)


def target_size(width, height, settings, resize=None):
    """The size an image is stored at:
    - False: its own size.
    - 'importer': Unity 2018.2's TextureImporter rules (maxTextureSize, then nPOTScale for non-sprites, leaving
      nPOTScale=0 sprites at their original size so YAML sprites keep their pixel rects).
    - True: maxTextureSize, and powers of two whenever compressed or nPOTScale is set (Rubinite / SUPERHOT)."""
    mode = RESIZE if resize is None else resize
    if not mode:
        return width, height
    size = max_size(settings)
    scale = min(1.0, size / max(width, height))
    w, h = max(1, round(width * scale)), max(1, round(height * scale))
    npot = int(settings.get('nPOTScale', '0'))
    pot_scaled = npot != 0 and settings.get('textureType') != str(SPRITE)
    if mode == 'importer':
        if pot_scaled and not (is_pot(w) and is_pot(h)):
            limit = 1 << int(math.log2(size))
            w, h = npot_scale(w, npot, limit), npot_scale(h, npot, limit)
        return w, h
    if (wants_compression(settings) or pot_scaled) and not (is_pot(w) and is_pot(h)):
        limit = 1 << int(math.log2(size))
        w, h = nearest_pot(w, limit), nearest_pot(h, limit)
    return w, h


def resample(rgba, width, height):
    """rgba (bottom row first) resized to width x height, filtered with premultiplied alpha so see-through texels
    don't darken the edges."""
    if rgba.shape[1] == width and rgba.shape[0] == height:
        return rgba
    image = Image.fromarray(np.ascontiguousarray(rgba[::-1]), 'RGBA').convert('RGBa')
    image = image.resize((width, height), Image.Resampling.LANCZOS).convert('RGBA')
    return np.ascontiguousarray(np.asarray(image)[::-1])


def texture_format(settings, width, height, alpha):
    override = platform(settings, BUILD_TARGET)
    if override and override.get('overridden') == '1' and int(override.get('textureFormat', -1)) >= 0:
        fmt = int(override['textureFormat'])
    elif override and override.get('overridden') == '1':
        # Automatic format: the override's compression decides (as wants_compression reads it).
        compressed = override.get('textureCompression', '1') != '0'
        fmt = (DXT5 if alpha else DXT1) if compressed else (RGBA32 if alpha else RGB24)
    else:
        default = platform(settings, 'DefaultTexturePlatform') or {}
        requested = int(default.get('textureFormat', -1))
        if requested >= 0:
            fmt = requested
        elif default.get('textureCompression', '1') != '0':
            fmt = DXT5 if alpha else DXT1
        else:
            fmt = RGBA32 if alpha else RGB24
    if fmt in COMPRESSED and not (is_pot(width) and is_pot(height)):
        # [builder] dxt1_punch_alpha keeps the alpha of a DXT1 image with alpha: RGBA32, not RGB24.
        fmt = RGBA32 if PUNCH_ALPHA and fmt == DXT1 and alpha else COMPRESSED[fmt]
    if fmt not in (ALPHA8, RGB24, RGBA32, DXT1, DXT5, RGBA4444):
        raise NotImplementedError(f'texture format {fmt}')
    return fmt


def dilate(rgba):
    """Fill the RGB of fully transparent texels as Unity's "alpha is transparency" does: each
    takes the colour of the visible texel nearest to it in Manhattan distance; on a tie the one
    in the lowest row wins (rows are bottom-up), then the leftmost. Matches all 205 RGBA32
    textures of the reference.

    Computed exactly in two separable passes: the nearest visible texel within each row, then a
    1D distance transform down and up each column that keeps the lower row on ties."""
    visible = rgba[..., 3] != 0
    if visible.all() or not visible.any():
        return rgba
    h, w = visible.shape
    cols = np.arange(w)
    left = np.maximum.accumulate(np.where(visible, cols, -1), axis=1)
    right = np.minimum.accumulate(np.where(visible, cols, FAR)[:, ::-1], axis=1)[:, ::-1]
    to_left = np.where(left >= 0, cols - left, FAR)
    to_right = np.where(right < FAR, right - cols, FAR)
    use_left = to_left <= to_right
    distance = np.where(use_left, to_left, to_right)
    source_x = np.where(use_left, left, right)
    rows = np.broadcast_to(np.arange(h)[:, None], (h, w))

    def sweep(order, keep_tie):
        d, sy, sx = distance.copy(), rows.copy(), source_x.copy()
        for prev, y in order:
            carried = d[prev] + 1
            take = carried <= d[y] if keep_tie else carried < d[y]
            d[y] = np.where(take, carried, d[y])
            sy[y] = np.where(take, sy[prev], sy[y])
            sx[y] = np.where(take, sx[prev], sx[y])
        return d, sy, sx

    # carried up from lower rows (they win ties), and down from higher rows (they lose them)
    up_d, up_y, up_x = sweep([(y - 1, y) for y in range(1, h)], True)
    down_d, down_y, down_x = sweep([(y + 1, y) for y in range(h - 2, -1, -1)], False)
    use_up = up_d <= down_d
    source_y = np.where(use_up, up_y, down_y)
    source_x = np.where(use_up, up_x, down_x)
    out = rgba.copy()
    hidden = ~visible
    out[hidden, :3] = rgba[source_y[hidden], source_x[hidden], :3]
    return out


def encoder():
    """quicktex (rgbcx, Unity-like quality) when installed, else etcpak (UnityPy's dependency)."""
    try:
        import quicktex
        from quicktex.s3tc import bc1, bc3
    except ImportError:
        import etcpak

        def encode_etcpak(rgba, fmt):
            h, w = rgba.shape[:2]
            return (etcpak.compress_bc3 if fmt == DXT5 else etcpak.compress_bc1)(rgba.tobytes(), w, h)

        return 'etcpak', encode_etcpak

    # quality levels: BC3 at 5 already beats Unity's DXT5; BC1 is cheap enough for the best
    encoders = {DXT1: bc1.BC1Encoder(18, bc1.BC1Encoder.ColorMode.FourColor), DXT5: bc3.BC3Encoder(5)}

    def encode(rgba, fmt):
        h, w = rgba.shape[:2]
        return encoders[fmt].encode(quicktex.RawTexture.frombytes(rgba.tobytes(), w, h)).tobytes()

    return 'quicktex bc1 18 bc3 5', encode


ENCODER_NAME, ENCODE = encoder()
RESIZE = OPTIONS['texture_resize']
MIPMAPS = OPTIONS['texture_mipmaps']
PUNCH_ALPHA = OPTIONS['dxt1_punch_alpha']


def load_rgba(path):
    with Image.open(path) as img:
        return np.ascontiguousarray(np.asarray(img.convert('RGBA'))[::-1])


CACHE_USE = {'cache': 0, 'encoded': 0}  # pixels()'s calls by where the data came from, for build.py's line


def pixels(path, settings, fmt, rgba, mips=1, size=None, punch=False, repacked=None, canvas=None):
    """The image data Unity stores for one texture, its mip levels one after another (cached under
    work/builder/textures). size: the (width, height) to store it at (target_size), the image's own when None;
    punch: DXT1 with one-bit alpha (bc1a.py); repacked: a texture_repack layout (the sprites' parts moved closer;
    size is then the layout's scaled size); canvas: the (width, height) of the stored texture when the image,
    resampled to size, only fills its lower left (uniform_scale), the rest transparent black."""
    srgb = settings['mipmaps'].get('sRGBTexture', '1') != '0'
    recipe = (CACHE_VERSION, fmt, settings.get('alphaIsTransparency'), mips, srgb, ENCODER_NAME)
    recipe += ((size,) if size else ()) + (('bc1a',) if punch else ())
    recipe += (('repack', repacked.key) if repacked else ()) + (('canvas', canvas) if canvas else ())
    key = hashlib.sha1(path.read_bytes() + repr(recipe).encode())
    cached = CACHE / f'{key.hexdigest()}.bin'
    width, height = canvas or (repacked.size if repacked else None) or size or (rgba.shape[1], rgba.shape[0])
    size_bytes = image_size(width, height, fmt, mips)
    if cached.exists():
        data = cached.read_bytes()
        if len(data) == size_bytes:
            CACHE_USE['cache'] += 1
            return data
        # cut short (a build stopped while an earlier version wrote it straight to its name): encoded again
    CACHE_USE['encoded'] += 1
    if settings.get('alphaIsTransparency') == '1':
        rgba = dilate(rgba)
    if size:
        rgba = resample(rgba, *size)
        if settings.get('alphaIsTransparency') == '1':
            rgba = dilate(rgba)
    if repacked:  # the boxes of the resampled image into the layout's texture (the texture_repack hook)
        rgba = hooks.get('texture_repack').compose(rgba, repacked)
    if canvas:  # uniform_scale's image in the lower left of the stored texture (bottom row first)
        full = np.zeros((canvas[1], canvas[0], 4), np.uint8)
        full[: rgba.shape[0], : rgba.shape[1]] = rgba
        rgba = full
    levels = mip_levels(rgba, srgb, mips) if mips > 1 else [rgba]
    data = b''.join(encode_level(level, fmt, punch) for level in levels)
    if len(data) != size_bytes:
        raise RuntimeError(
            f'{path.name}: {len(data)} bytes of format {fmt}, {width}x{height}, {mips} mips; expected {size_bytes}'
        )
    CACHE.mkdir(parents=True, exist_ok=True)
    # Written beside it and renamed, so the cache never holds a file cut short.
    part = cached.with_name(f'{cached.name}.{os.getpid()}.part')
    part.write_bytes(data)
    os.replace(part, cached)
    return data


def image_size(width, height, fmt, mips=1):
    """The bytes of a texture's data in format fmt: its mip levels, each side halved down to 1."""
    total = 0
    for level in range(mips):
        w, h = max(1, width >> level), max(1, height >> level)
        if fmt in (DXT1, DXT5):
            total += ((w + 3) // 4) * ((h + 3) // 4) * (8 if fmt == DXT1 else 16)
        else:
            total += w * h * {RGBA32: 4, RGB24: 3, RGBA4444: 2, ALPHA8: 1}[fmt]
    return total


def encode_level(rgba, fmt, punch=False):
    if fmt == ALPHA8:
        return np.ascontiguousarray(rgba[..., 3]).tobytes()
    if punch:
        from . import bc1a

        return bc1a.encode(rgba, lambda image: ENCODE(image, DXT1))
    if fmt == RGBA32:
        return rgba.tobytes()
    if fmt == RGB24:
        return np.ascontiguousarray(rgba[..., :3]).tobytes()
    if fmt == RGBA4444:
        return rgba4444(rgba)
    h, w = rgba.shape[:2]
    if h < 4 or w < 4:
        rgba = np.ascontiguousarray(np.pad(rgba, ((0, max(0, 4 - h)), (0, max(0, 4 - w)), (0, 0)), mode='edge'))
    return ENCODE(rgba, fmt)


def rgba4444(rgba):
    """Unity's RGBA4444 from 8-bit RGBA: one little-endian u16 per texel, R in the top nibble, A in the
    bottom, each channel's top 4 bits (the editor truncates; an 8-bit n * 17 comes back as n)."""
    q = (rgba >> 4).astype(np.uint16)
    return ((q[..., 0] << 12) | (q[..., 1] << 8) | (q[..., 2] << 4) | q[..., 3]).astype('<u2').tobytes()


def mip_count(width, height):
    return max(width, height).bit_length()


def mip_levels(rgba, srgb, count):
    """The image (rows bottom first, power-of-two sides) and its mip levels, as Unity 2018.2's importer
    makes them for a Texture2D (mipMapMode 0, box): in float32 from v * (1 / 255), RGB in linear light
    when sRGB (alpha always linear), each level halved from the unrounded one before it, horizontally
    then vertically, and rounded half up to 8 bits. check_textures.py matches this byte for byte.
    Odd sizes take another filter (not a box over n // 2 pairs, nor linear interpolation), so mip_count's
    caller refuses them."""
    f32 = np.float32
    current = rgba.astype(f32) * f32(1 / 255)
    if srgb:
        current[..., :3] = srgb_to_linear(current[..., :3]).astype(f32)
    levels = [rgba]
    while len(levels) < count:
        current = halve(halve(current, 1), 0)
        out = current.copy()
        if srgb:
            out[..., :3] = linear_to_srgb(current[..., :3]).astype(f32)
        levels.append(np.clip(np.floor(out * f32(255) + f32(0.5)), 0, 255).astype(np.uint8))
    return levels


def halve(a, axis):
    """a (float32) at half its even size along axis, or as it is at size 1: pairs averaged."""
    if a.shape[axis] == 1:
        return a
    a = np.moveaxis(a, axis, 0)
    return np.moveaxis((a[0::2] + a[1::2]) * np.float32(0.5), 0, axis)


def texture_settings(settings):
    """The importer's sampler settings; its "unset" values (-1, and -100 for the mip bias) are built as
    Unity's defaults: bilinear, anisotropy 1, no bias, Repeat."""
    t = settings.get('textureSettings') or {}

    def value(key, unset, default, kind=int):
        v = kind(t.get(key, unset))
        return default if v == unset else v

    return {
        'm_FilterMode': value('filterMode', -1, 1),
        'm_Aniso': value('aniso', -1, 1),
        'm_MipBias': value('mipBias', -100.0, 0.0, float),
        'm_WrapU': value('wrapU', -1, 0),
        'm_WrapV': value('wrapV', -1, 0),
        'm_WrapW': value('wrapW', -1, 0),
    }


def texture(asset, file_name, stream, project=PROJECT):
    """The Texture2D of an imported image. Non-readable textures append their pixels to stream
    (a Stream for file_name's .resS)."""
    settings = importer(asset)
    path = project / asset.path
    rgba = load_rgba(path)
    height, width = rgba.shape[:2]
    alpha = has_alpha(rgba, settings)
    lay = stored = None
    if RESIZE:
        stored = target_size(width, height, settings)
        lay = stored_layout(asset, settings, (width, height))  # repacked (the texture_repack hook), else None
        width, height = lay.size if lay else stored
    else:
        size = max_size(settings)
        if max(width, height) > size:
            raise NotImplementedError(f'{asset.path}: downscaling to {size}')
        scaled = settings.get('nPOTScale', '0') != '0' and settings.get('textureType') != str(SPRITE)
        if scaled and not (is_pot(width) and is_pot(height)):
            raise NotImplementedError(f'{asset.path}: non-power-of-two scaling')
    # [builder] texture_mipmaps = false: one level, for games whose 2D textures are all drawn at about their size.
    wants_mips = MIPMAPS and settings['mipmaps'].get('enableMipMap', '0') != '0'
    mips = mip_count(width, height) if wants_mips else 1
    if mips > 1 and not (is_pot(width) and is_pot(height)):
        raise NotImplementedError(f'{asset.path}: mipmaps of a non-power-of-two texture')
    fmt = texture_format(settings, width, height, alpha)
    # DXT1 asked for an image with alpha ([builder] dxt1_punch_alpha; alpha only 0 or 255): one-bit alpha (bc1a.py)
    punch = PUNCH_ALPHA and fmt == DXT1 and alpha
    if punch and (width % 4 or height % 4 or mips > 1):
        fmt, punch = RGBA32, False
    uniform = None if lay else uniform_scale(asset, settings, (rgba.shape[1], rgba.shape[0]))
    if uniform:  # a texture UGUI draws, at one scale (the ui_sprite_guids hook)
        size = (max(1, round(rgba.shape[1] * uniform)), max(1, round(rgba.shape[0] * uniform)))
        data = pixels(path, settings, fmt, rgba, mips, size, punch, None, (width, height))
    else:
        data = pixels(path, settings, fmt, rgba, mips, lay.scaled if lay else stored, punch, lay)
    readable = settings.get('isReadable') == '1'
    if readable:
        image, streamed = data, {'offset': 0, 'size': 0, 'path': ''}
    else:
        image, streamed = b'', stream.add(data)
    return {
        'm_Name': asset.name_of(TEXTURE_FILE_ID),
        'm_ForcedFallbackFormat': RGBA32,
        'm_DownscaleFallback': False,
        'm_Width': width,
        'm_Height': height,
        'm_CompleteImageSize': len(data),
        'm_TextureFormat': fmt,
        'm_MipCount': mips,
        'm_IsReadable': readable,
        'm_StreamingMipmaps': settings.get('streamingMipmaps', '0') == '1',
        'm_StreamingMipmapsPriority': int(settings.get('streamingMipmapsPriority', 0)),
        'm_ImageCount': 1,
        'm_TextureDimension': 2,
        'm_TextureSettings': texture_settings(settings),
        'm_LightmapFormat': ALWAYS_PADDED if settings.get('textureType') == str(SPRITE) else 0,
        'm_ColorSpace': int(settings['mipmaps'].get('sRGBTexture', 1)),
        'image data': image,
        'm_StreamData': streamed,
    }


def stored_layout(asset, settings, image_size):
    """The texture_repack hook's layout a texture the project stage marked is stored with, or None."""
    repack = hooks.get('texture_repack')
    if repack is None or not repack.marked(settings):
        return None
    return repack.layout(asset.path, settings, image_size)


def uniform_scale(asset, settings, image_size):
    """For a sprite texture UGUI draws (the ui_sprite_guids hook) that target_size stores at another size than its
    image, the one scale it is stored at on both axes: the smaller of target_size's two, at most 1, the image
    resampled to that in the lower left of the same stored texture (no more memory); its sprites then have their
    rect, border, offset and pixels per unit in the stored texture's pixels, as Unity writes a texture its importer
    shrank (sprite()). None for every other texture (and a repacked one), and without texture_resize."""
    if not RESIZE or settings.get('textureType') != str(SPRITE):
        return None
    repack = hooks.get('texture_repack')
    if repack is not None and repack.marked(settings):
        return None
    guids = hooks.get('ui_sprite_guids')
    if guids is None or asset.guid not in guids():
        return None
    width0, height0 = image_size
    width, height = target_size(width0, height0, settings)
    if (width, height) == (width0, height0):
        return None
    return min(width / width0, height / height0, 1.0)


def srgb_to_linear(c):
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def linear_to_srgb(c):
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * c ** (1 / 2.4) - 0.055)


def mip_chain(image, srgb):
    """An image (H x W x channels, uint8) and its mip levels down to 1x1: Unity's box filter (mipMapMode 0),
    each level from the one before, averaged in linear light for an sRGB texture, rounded."""
    levels = [image]
    while max(levels[-1].shape[:2]) > 1:
        a = levels[-1].astype(np.float64) / 255
        if srgb:
            a = srgb_to_linear(a)
        if a.shape[0] > 1:
            a = (a[0::2] + a[1::2]) / 2
        if a.shape[1] > 1:
            a = (a[:, 0::2] + a[:, 1::2]) / 2
        if srgb:
            a = linear_to_srgb(a)
        levels.append(np.round(a * 255).astype(np.uint8))
    return levels


def cubemap(asset, file_name, stream, project=PROJECT):
    """The Cubemap of an image imported with textureShape 2 (a strip of six faces, e.g. 64x384 or 128x768,
    uncompressed or DXT1/DXT5 with optional mipmaps). Each face top row first, its mip levels after it,
    face after face."""
    settings = importer(asset)
    with Image.open(project / asset.path) as img:
        rgba = np.asarray(img.convert('RGBA'))
    height, width = rgba.shape[:2]
    if height == 6 * width:
        faces = [rgba[i * width : (i + 1) * width] for i in range(6)]
    elif width == 6 * height:
        faces = [rgba[:, i * height : (i + 1) * height] for i in range(6)]
    else:
        raise NotImplementedError(f'{asset.path}: a cubemap that is not a strip of six faces')
    size = faces[0].shape[0]
    fmt = texture_format(settings, size, size, has_alpha(rgba, settings))
    if fmt not in (RGB24, RGBA32, DXT1, DXT5):
        raise NotImplementedError(f'{asset.path}: cubemap format {fmt}')
    mipmaps = MIPMAPS and settings['mipmaps'].get('enableMipMap', '0') != '0'
    mips = mip_count(size, size) if mipmaps else 1
    srgb = settings['mipmaps'].get('sRGBTexture', '1') != '0'
    face_data = []
    if fmt in (RGB24, RGBA32):
        channels = 3 if fmt == RGB24 else 4
        for face in faces:
            levels = mip_chain(np.ascontiguousarray(face[..., :channels]), srgb) if mips > 1 else [face[..., :channels]]
            face_data.append(b''.join(np.ascontiguousarray(level).tobytes() for level in levels))
    else:
        for face in faces:
            levels = mip_levels(np.ascontiguousarray(face), srgb, mips) if mips > 1 else [np.ascontiguousarray(face)]
            face_data.append(b''.join(encode_level(level, fmt) for level in levels))
    data = b''.join(face_data)
    readable = settings.get('isReadable') == '1'
    if readable:
        image, streamed = data, {'offset': 0, 'size': 0, 'path': ''}
    else:
        image, streamed = b'', stream.add(data)
    return {
        'm_Name': asset.name_of(CUBEMAP_FILE_ID),
        'm_ForcedFallbackFormat': RGBA32,
        'm_DownscaleFallback': False,
        'm_Width': size,
        'm_Height': size,
        'm_CompleteImageSize': len(face_data[0]),
        'm_TextureFormat': fmt,
        'm_MipCount': mips,
        'm_IsReadable': readable,
        'm_StreamingMipmaps': settings.get('streamingMipmaps', '0') == '1',
        'm_StreamingMipmapsPriority': int(settings.get('streamingMipmapsPriority', 0)),
        'm_ImageCount': 6,
        'm_TextureDimension': 2,
        'm_TextureSettings': texture_settings(settings),
        'm_LightmapFormat': 0,
        'm_ColorSpace': int(srgb),
        'image data': image,
        'm_StreamData': streamed,
        'm_SourceTextures': [{'m_FileID': 0, 'm_PathID': 0}] * 6,
    }


def f32(x):
    return struct.unpack('<f', struct.pack('<f', x))[0]


def sprite_entry(asset, settings, file_id):
    """(name, rect, alignment, pivot, border, outline, physics shape) of one sprite: the importer's own for a
    texture imported as one sprite, the sprites[] entry of that name for a sprite sheet."""
    if settings.get('spriteMode') == '2':
        name = asset.name_of(file_id)
        entry = next((s for s in settings['spriteSheet'].get('sprites') or [] if str(s.get('name')) == name), None)
        if entry is None:
            raise NotImplementedError(f'{asset.path}: no sprites[] entry for {file_id} ({name})')
        r = entry['rect']
        rect = tuple(float(r[k]) for k in ('x', 'y', 'width', 'height'))
        return (
            name,
            rect,
            int(entry.get('alignment', 0)),
            entry.get('pivot') or {},
            entry.get('border') or {},
            entry.get('outline') or [],
            entry.get('physicsShape') or [],
        )
    with Image.open(PROJECT / asset.path) as img:
        width, height = img.size
    sheet = settings.get('spriteSheet') or {}
    return (
        asset.name_of(SPRITE_FILE_ID),
        (0.0, 0.0, float(width), float(height)),
        int(settings.get('alignment', 0)),
        settings.get('spritePivot') or {},
        settings.get('spriteBorder') or {},
        sheet.get('outline') or [],
        sheet.get('physicsShape') or [],
    )


def outline_triangles(outline, path):
    """Triangles (x0, y0, x1, y1, x2, y2), relative to the rect's centre, from the importer's outline
    polygons: a triangle as it is (the port's sprite rule writes each sprite's mesh as one polygon per
    triangle, sprite_rules.mesh_outline), a larger polygon fanned out when convex. Unity drops
    triangles with no area, and so does this."""
    out = []
    for polygon in outline:
        points = [(float(p['x']), float(p['y'])) for p in polygon]
        if len(points) < 3:
            continue
        if len(points) > 3 and not convex(points):
            # The export's own outlines (sprites the game's files don't give a mesh for) can be concave: cut into
            # ears, as the editor's triangulation would.
            out.extend(t for t in ear_clip(points, path) if area2(t))
            continue
        for i in range(1, len(points) - 1):
            (ax, ay), (bx, by), (cx, cy) = points[0], points[i], points[i + 1]
            if (bx - ax) * (cy - ay) - (cx - ax) * (by - ay) != 0:
                out.append((ax, ay, bx, by, cx, cy))
    return out


def area2(t):
    """Twice the signed area of a triangle (x0, y0, x1, y1, x2, y2)."""
    return (t[2] - t[0]) * (t[5] - t[1]) - (t[4] - t[0]) * (t[3] - t[1])


def ear_clip(points, path):
    """Triangles of a simple polygon (either winding) by ear clipping."""
    area = sum(points[i - 1][0] * points[i][1] - points[i][0] * points[i - 1][1] for i in range(len(points)))
    ring = list(points) if area > 0 else list(reversed(points))  # counter-clockwise

    def cross(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def inside(p, a, b, c):
        return cross(a, b, p) >= 0 and cross(b, c, p) >= 0 and cross(c, a, p) >= 0

    out = []
    while len(ring) > 3:
        for i in range(len(ring)):
            a, b, c = ring[i - 1], ring[i], ring[(i + 1) % len(ring)]
            if cross(a, b, c) <= 0:
                continue
            if any(inside(p, a, b, c) for p in ring if p not in (a, b, c)):
                continue
            out.append((*a, *b, *c))
            del ring[i]
            break
        else:
            raise NotImplementedError(
                f'{path}: an outline polygon of {len(points)} points that ear clipping cannot cut'
            )
    out.append((*ring[0], *ring[1], *ring[2]))
    return out


def convex(points):
    signs = set()
    for i in range(len(points)):
        (ax, ay), (bx, by), (cx, cy) = points[i - 2], points[i - 1], points[i]
        cross = (bx - ax) * (cy - by) - (by - ay) * (cx - bx)
        if cross:
            signs.add(cross > 0)
    return len(signs) < 2


def mesh_bounds(positions, width, height):
    """(left, bottom, right, top) in whole pixels of the rect: the mesh's bounds (points relative to the
    rect's centre), rounded out and kept within the rect. textureRect is these, so a tight mesh's is
    smaller than the rect where the sprite's edges are see-through (the game copies text glyphs by it)."""
    xs = [p[0] + width / 2 for p in positions]
    ys = [p[1] + height / 2 for p in positions]
    left, bottom = max(0, math.floor(min(xs) + 1e-3)), max(0, math.floor(min(ys) + 1e-3))
    right, top = min(width, math.ceil(max(xs) - 1e-3)), min(height, math.ceil(max(ys) - 1e-3))
    return left, bottom, right, top


def sprite(asset, placement, file_name, file_id=SPRITE_FILE_ID, project=PROJECT):
    """The Sprite of an imported texture: the one sprite a single-sprite texture makes (file_id
    21300000), or one of a sprite sheet's (its recycled file_id). A full-rect sprite is a quad over its
    rect; a tight one is the mesh of its outline, which the port gives every sprite (the game's own
    triangles, sprite_rules.py). As the reference build has them: positions in units from the pivot, the
    UVs left zero (the player derives them from textureRect), settingsRaw 64 for a tight mesh, a zero
    submesh AABB."""
    from . import convert

    settings = importer(asset)
    name, rect, alignment, custom_pivot, border, outline, shape = sprite_entry(asset, settings, file_id)
    x, y, width, height = rect
    pivot = tuple(f32(float(custom_pivot[k])) for k in 'xy') if alignment == 9 else ALIGNMENTS[alignment]
    ppu = f32(float(settings.get('spritePixelsToUnits', 100)))
    px, py = f32(pivot[0] * width), f32(pivot[1] * height)
    tight = settings.get('spriteMeshType', '1') != '0'
    triangles = outline_triangles(outline, asset.path) if tight else []
    if not triangles:
        # A full rect, also for a tight sprite with no outline: the editor would trace one from the alpha, which
        # draws the same pixels with less overdraw.
        hw, hh = width / 2, height / 2
        triangles = [(-hw, hh, hw, hh, -hw, -hh), (-hw, -hh, hw, hh, hw, -hh)]
    vertex_of, positions, indices = {}, [], []
    for t in triangles:
        for i in range(0, 6, 2):
            point = (t[i], t[i + 1])
            if point not in vertex_of:
                vertex_of[point] = len(positions)
                positions.append(point)
            indices.append(vertex_of[point])
    # Outline points are relative to the rect's centre; positions are in units from the pivot.
    cx, cy = width / 2 - px, height / 2 - py
    data = b''.join(struct.pack('<3f', f32((ox + cx) / ppu), f32((oy + cy) / ppu), 0) for ox, oy in positions)
    # VertexData starts each stream on a 16-byte boundary; the second stream's UVs are left zero.
    vertex_data = data + bytes(-len(data) % 16 + 8 * len(positions))
    channels = [{'stream': 0, 'offset': 0, 'format': 0, 'dimension': 0} for _ in range(14)]
    channels[0]['dimension'] = 3
    channels[4].update(stream=1, dimension=2)
    file, texture_pid = placement.find(asset.guid, TEXTURE_FILE_ID)
    zero = {'x': 0.0, 'y': 0.0, 'z': 0.0}
    rect_dict = {'x': x, 'y': y, 'width': width, 'height': height}
    left, bottom, right, top = mesh_bounds(positions, width, height)
    texture_rect = {'x': x + left, 'y': y + bottom, 'width': float(right - left), 'height': float(top - bottom)}
    texture_rect_offset = {'x': float(left), 'y': float(bottom)}
    uv_transform = {'x': ppu, 'y': f32(x + px), 'z': ppu, 'w': f32(y + py)}
    k = None
    if RESIZE:
        # The image may be stored at another size (target_size): the rect stays in the image's own pixels, the
        # texture rect and the UV transform (pixels from units) go to the stored texture's.
        with Image.open(project / asset.path) as img:
            image_width, image_height = img.size
        stored_width, stored_height = target_size(image_width, image_height, settings)
        sx, sy = stored_width / image_width, stored_height / image_height
        dx = dy = 0.0
        lay = stored_layout(asset, settings, (image_width, image_height))  # repacked (the texture_repack hook)
        if lay:
            sx, sy = lay.scale
            dx, dy = lay.offset(name if settings.get('spriteMode') == '2' else None)
        # A texture UGUI draws is stored at one scale (uniform_scale), and its sprite's rect, border, offset and
        # pixels per unit are in the stored texture's pixels, as Unity writes them for a shrunk texture (UGUI's
        # padding and sliced UVs take rect, border and textureRect together). The mesh stays in units.
        k = None if lay else uniform_scale(asset, settings, (image_width, image_height))
        if k:
            sx = sy = k
        texture_rect = {
            'x': f32((x + left) * sx + dx),
            'y': f32((y + bottom) * sy + dy),
            'width': f32((right - left) * sx),
            'height': f32((top - bottom) * sy),
        }
        texture_rect_offset = {'x': f32(left * sx), 'y': f32(bottom * sy)}
        uv_transform = {
            'x': f32(ppu * sx),
            'y': f32((x + px) * sx + dx),
            'z': f32(ppu * sy),
            'w': f32((y + py) * sy + dy),
        }
    u = k or 1.0
    return {
        'm_Name': name,
        'm_Rect': {key: f32(value * u) for key, value in rect_dict.items()} if k else dict(rect_dict),
        # The pivot less the centre, as Unity takes them: in float32, in the texture's pixels.
        'm_Offset': {
            'x': f32((f32(x + px) - f32(x + width / 2)) * u),
            'y': f32((f32(y + py) - f32(y + height / 2)) * u),
        },
        'm_Border': {c: f32(float(border.get(c, 0)) * u) if k else float(border.get(c, 0)) for c in 'xyzw'},
        'm_PixelsToUnits': f32(ppu * u) if k else ppu,
        'm_Pivot': {'x': pivot[0], 'y': pivot[1]},
        'm_Extrude': int(settings.get('spriteExtrude', 1)),
        'm_IsPolygon': False,
        'm_RenderDataKey': (convert.guid_words(asset.guid), file_id),
        'm_AtlasTags': [],
        'm_SpriteAtlas': {'m_FileID': 0, 'm_PathID': 0},
        'm_RD': {
            'texture': {'m_FileID': 0, 'm_PathID': texture_pid, 'file': file},
            'alphaTexture': {'m_FileID': 0, 'm_PathID': 0},
            'm_SubMeshes': [
                {
                    'firstByte': 0,
                    'indexCount': len(indices),
                    'topology': 0,
                    'baseVertex': 0,
                    'firstVertex': 0,
                    'vertexCount': len(positions),
                    'localAABB': {'m_Center': dict(zero), 'm_Extent': dict(zero)},
                }
            ],
            'm_IndexBuffer': list(struct.pack(f'<{len(indices)}H', *indices)),
            'm_VertexData': {'m_VertexCount': len(positions), 'm_Channels': channels, 'm_DataSize': vertex_data},
            'm_Bindpose': [],
            'textureRect': texture_rect,
            'textureRectOffset': texture_rect_offset,
            'atlasRectOffset': {'x': -1.0, 'y': -1.0},
            'settingsRaw': 64 if tight else 0,
            'uvTransform': uv_transform,
            'downscaleMultiplier': 1.0,
        },
        'm_PhysicsShape': physics_shape_of(asset, settings, shape, (width, height), pivot, ppu),
        'm_Bones': [],
    }


def physics_shape_of(asset, settings, shape, size, pivot, ppu):
    """The sprite's physics shape: its own outline from the importer (relative to the rect's centre), else
    the fallback Unity traces from the alpha when generateFallbackPhysicsShape is on (physics_shape, for a
    single sprite). The ports turn both off (sprite_rules.py): their games' sprites have no 2D colliders."""
    if shape:
        w, h = size
        cx, cy = w / 2 - pivot[0] * w, h / 2 - pivot[1] * h
        return [
            [{'x': f32((float(p['x']) + cx) / ppu), 'y': f32((float(p['y']) + cy) / ppu)} for p in poly]
            for poly in shape
        ]
    if settings.get('spriteGenerateFallbackPhysicsShape', '1') == '0':
        return []
    if settings.get('spriteMode') == '2':
        raise NotImplementedError(f'{asset.path}: a fallback physics shape for a sprite sheet')
    return physics_shape(PROJECT / asset.path, settings, pivot, ppu)


def physics_shape(path, settings, pivot, ppu):
    """The fallback physics shape (generateFallbackPhysicsShape). Unity traces the alpha outline
    2 pixels out from the visible texels, within the sprite's rect, and simplifies it; this takes the
    convex hull of the same area, which has the same bounds (what the game reads, GuiUtils)."""
    if settings.get('spriteGenerateFallbackPhysicsShape', '1') == '0':
        return []
    rgba = load_rgba(path)
    h, w = rgba.shape[:2]
    ys, xs = np.nonzero(rgba[..., 3] > 0)
    if not len(ys):
        return []
    texels = zip(xs.tolist(), ys.tolist(), strict=True)
    corners = {(x + dx, y + dy) for x, y in texels for dx in (0, 1) for dy in (0, 1)}
    grown = {(min(max(x + dx, 0), w), min(max(y + dy, 0), h)) for x, y in convex_hull(sorted(corners))
             for dx in (-2, 2) for dy in (-2, 2)}  # fmt: skip
    hull = convex_hull(sorted(grown))
    px, py = pivot[0] * w, pivot[1] * h
    return [[{'x': f32((x - px) / ppu), 'y': f32((y - py) / ppu)} for x, y in hull]]


def convex_hull(points):
    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in points:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(points):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]
