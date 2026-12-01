"""DXT1 (BC1) with one-bit alpha, for sprites whose alpha is only ever 0 or 255 (memperf; docs/performance.md, Memory).

Most of the game's sprites are pixel art with hard edges: of the DXT5 textures the fights load, about two thirds (by
memory) have no texel of partial alpha. DXT5 spends 8 of its 16 bytes a block on alpha; BC1 can say "transparent" in
its three-colour mode (colour0 <= colour1: index 3 is transparent black), half the memory for the same colours.

encode(rgba, encode_dxt1) -> bytes: blocks without a transparent texel are the four-colour blocks encode_dxt1 (the
builder's quicktex encoder) makes; blocks with one are written here in three-colour mode: endpoints the darkest and
the brightest of the block's opaque texels, each opaque texel the nearest of the two and their midpoint, transparent
ones (alpha < 128) index 3. decode(data, width, height) is the format's decoder, for checks.

is_binary(rgba): whether a texture qualifies: at most BINARY_PARTIAL of its visible texels have partial alpha.
"""

import numpy as np

BINARY_PARTIAL = 0.001
THRESHOLD = 128


def is_binary(rgba):
    a = rgba[..., 3]
    visible = int((a > 0).sum())
    if visible == 0:
        return False
    partial = int(((a > 0) & (a < 255)).sum())
    return partial <= BINARY_PARTIAL * visible


def _blocks(image, h, w):
    """(rows/4, cols/4, 16, C) view of an (h, w, C) array, texels in block order (row-major within the block)."""
    c = image.shape[2]
    return image.reshape(h // 4, 4, w // 4, 4, c).transpose(0, 2, 1, 3, 4).reshape(h // 4, w // 4, 16, c)


def _to565(rgb):
    rgb = rgb.astype(np.int32)
    r = (rgb[..., 0] * 31 + 127) // 255
    g = (rgb[..., 1] * 63 + 127) // 255
    b = (rgb[..., 2] * 31 + 127) // 255
    return (r << 11) | (g << 5) | b


def _from565(c):
    c = c.astype(np.int32)
    r, g, b = (c >> 11) & 31, (c >> 5) & 63, c & 31
    return np.stack([(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], axis=-1)


def encode(rgba, encode_dxt1):
    h, w = rgba.shape[:2]
    if h % 4 or w % 4:
        raise ValueError(f'bc1a: {w}x{h} is not a multiple of 4')
    four = np.frombuffer(encode_dxt1(rgba), dtype='<u4').reshape(h // 4, w // 4, 2).copy()
    blocks = _blocks(rgba, h, w)
    transparent = blocks[..., 3] < THRESHOLD  # (bh, bw, 16)
    mixed = transparent.any(axis=2)
    if not mixed.any():
        return four.tobytes()
    sel = blocks[mixed]  # (n, 16, 4)
    clear = transparent[mixed]  # (n, 16)
    rgb = sel[..., :3].astype(np.int32)
    lum = rgb @ np.array([77, 150, 29])
    big = np.iinfo(np.int64).max
    lum_lo = np.where(clear, big, lum)
    lum_hi = np.where(clear, -1, lum)
    lo = np.take_along_axis(rgb, lum_lo.argmin(axis=1)[:, None, None], axis=1)[:, 0]
    hi = np.take_along_axis(rgb, lum_hi.argmax(axis=1)[:, None, None], axis=1)[:, 0]
    c_lo, c_hi = _to565(lo), _to565(hi)
    c0, c1 = np.minimum(c_lo, c_hi), np.maximum(c_lo, c_hi)  # colour0 <= colour1: three-colour mode
    p0, p1 = _from565(c0), _from565(c1)
    p2 = (p0 + p1) // 2
    palette = np.stack([p0, p1, p2], axis=1)  # (n, 3, 3)
    dist = ((rgb[:, :, None, :] - palette[:, None, :, :]) ** 2).sum(axis=3)  # (n, 16, 3)
    index = dist.argmin(axis=2).astype(np.uint32)
    index = np.where(clear, 3, index)
    bits = (index << (2 * np.arange(16, dtype=np.uint32))).sum(axis=1).astype(np.uint32)
    # all-transparent blocks: endpoints 0, every index 3
    colors = c0.astype(np.uint32) | (c1.astype(np.uint32) << 16)
    four[mixed] = np.stack([colors, bits], axis=1)
    return four.tobytes()


def decode(data, w, h):
    """RGBA (h, w, 4) of BC1 data, three-colour blocks' index 3 transparent black."""
    raw = np.frombuffer(data, dtype='<u4').reshape(h // 4, w // 4, 2)
    c0, c1 = raw[..., 0] & 0xFFFF, raw[..., 0] >> 16
    e0, e1 = _from565(c0), _from565(c1)
    four = c0 > c1
    p2 = np.where(four[..., None], (2 * e0 + e1) // 3, (e0 + e1) // 2)
    p3 = np.where(four[..., None], (e0 + 2 * e1) // 3, 0)
    palette = np.stack([e0, e1, p2, p3], axis=2)  # (bh, bw, 4, 3)
    alpha = np.stack([np.full(four.shape, 255)] * 3 + [np.where(four, 255, 0)], axis=2)  # (bh, bw, 4)
    index = (raw[..., 1][..., None] >> (2 * np.arange(16, dtype=np.uint32))) & 3  # (bh, bw, 16)
    rgb = np.take_along_axis(palette, index[..., None].astype(np.int64), axis=2)
    a = np.take_along_axis(alpha, index.astype(np.int64), axis=2)
    out = np.concatenate([rgb, a[..., None]], axis=3).astype(np.uint8)  # (bh, bw, 16, 4)
    return out.reshape(h // 4, w // 4, 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(h, w, 4)
