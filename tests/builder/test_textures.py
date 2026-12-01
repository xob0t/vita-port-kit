"""Texture encoding without game files: formats, sizes, mipmaps, dilation, sprite meshes, one-bit-alpha DXT1."""

import numpy as np
import pytest

from vitakit.builder import bc1a, textures


def settings(psp2=None, default=None, **over):
    out = {'platformSettings': [], 'mipmaps': {'sRGBTexture': '1', 'enableMipMap': '0'}, 'textureType': '0'}
    if psp2 is not None:
        out['platformSettings'].append({'buildTarget': 'PSP2', **psp2})
    if default is not None:
        out['platformSettings'].append({'buildTarget': 'DefaultTexturePlatform', **default})
    return {**out, **over}


def test_format_automatic_by_alpha_and_compression():
    s = settings(default={'textureFormat': '-1', 'textureCompression': '1'})
    assert textures.texture_format(s, 64, 64, True) == textures.DXT5
    assert textures.texture_format(s, 64, 64, False) == textures.DXT1
    # The PS Vita compresses only power-of-two textures.
    assert textures.texture_format(s, 60, 64, True) == textures.RGBA32
    assert textures.texture_format(s, 60, 64, False) == textures.RGB24
    s = settings(default={'textureFormat': '-1', 'textureCompression': '0'})
    assert textures.texture_format(s, 64, 64, True) == textures.RGBA32


def test_format_psp2_override():
    s = settings(psp2={'overridden': '1', 'textureFormat': str(textures.RGBA4444)})
    assert textures.texture_format(s, 30, 30, True) == textures.RGBA4444
    # Overridden with an automatic format: the override's compression decides.
    s = settings(psp2={'overridden': '1', 'textureFormat': '-1', 'textureCompression': '0'}, default={})
    assert textures.texture_format(s, 64, 64, False) == textures.RGB24
    s = settings(psp2={'overridden': '1', 'textureFormat': '-1', 'textureCompression': '1'})
    assert textures.texture_format(s, 64, 64, True) == textures.DXT5
    with pytest.raises(NotImplementedError):
        textures.texture_format(settings(psp2={'overridden': '1', 'textureFormat': '25'}), 64, 64, True)


def test_image_sizes():
    assert textures.image_size(4, 4, textures.DXT1) == 8
    assert textures.image_size(5, 4, textures.DXT5) == 32
    assert textures.image_size(3, 2, textures.RGB24) == 18
    assert textures.image_size(2, 2, textures.ALPHA8) == 4
    # 8x8 RGBA32 with its mip levels: 8x8, 4x4, 2x2, 1x1
    assert textures.image_size(8, 8, textures.RGBA32, textures.mip_count(8, 8)) == 4 * (64 + 16 + 4 + 1)


def test_rgba4444_truncates_each_channel():
    rgba = np.array([[[0x12, 0x34, 0x56, 0x78], [0xFF, 0x00, 0x11, 0xEE]]], np.uint8)
    assert textures.rgba4444(rgba) == bytes([0x57, 0x13, 0x1E, 0xF0])


def test_mip_levels_box_filter():
    rgba = np.zeros((4, 4, 4), np.uint8)
    rgba[..., 3] = 255
    rgba[:, :2, 0] = 255  # left half red
    levels = textures.mip_levels(rgba, srgb=False, count=3)
    assert [lv.shape[:2] for lv in levels] == [(4, 4), (2, 2), (1, 1)]
    assert levels[1][..., 0].tolist() == [[255, 0], [255, 0]]
    assert levels[2][0, 0].tolist() == [128, 0, 0, 255]  # 127.5 rounds half up


def test_dilate_fills_transparent_texels_from_the_nearest_visible():
    rgba = np.zeros((1, 4, 4), np.uint8)
    rgba[0, 0] = (10, 20, 30, 255)
    rgba[0, 3] = (40, 50, 60, 255)
    out = textures.dilate(rgba)
    assert out[0, 1, :3].tolist() == [10, 20, 30]
    assert out[0, 2, :3].tolist() == [40, 50, 60]
    assert out[..., 3].tolist() == rgba[..., 3].tolist()


def test_ear_clip_cuts_a_concave_polygon():
    # an L shape, area 3
    points = [(0, 0), (2, 0), (2, 1), (1, 1), (1, 2), (0, 2)]
    triangles = textures.ear_clip(points, 'L')
    assert len(triangles) == len(points) - 2
    assert sum(abs(textures.area2(t)) for t in triangles) / 2 == pytest.approx(3)
    clockwise = textures.ear_clip(list(reversed(points)), 'L')
    assert sum(abs(textures.area2(t)) for t in clockwise) / 2 == pytest.approx(3)


def test_outline_triangles_fan_convex_and_clip_concave():
    square = [[{'x': x, 'y': y} for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))]]
    assert len(textures.outline_triangles(square, 'sq')) == 2
    concave = [[{'x': x, 'y': y} for x, y in ((0, 0), (2, 0), (2, 1), (1, 1), (1, 2), (0, 2))]]
    assert len(textures.outline_triangles(concave, 'L')) == 4


def test_target_size_only_with_texture_resize():
    s = settings(psp2={'overridden': '1', 'textureFormat': str(textures.DXT5), 'maxTextureSize': '256'})
    assert textures.target_size(1000, 300, s) == (1000, 300)  # the default: the image's own size
    assert textures.target_size(1000, 300, s, resize=True) == (256, 64)
    plain = settings(psp2={'overridden': '1', 'textureFormat': str(textures.RGBA32), 'maxTextureSize': '2048'})
    assert textures.target_size(1000, 300, plain, resize=True) == (1000, 300)


def test_texture_settings_unset_values_are_unitys_defaults():
    out = textures.texture_settings({'textureSettings': {'filterMode': '-1', 'aniso': '4', 'mipBias': '-100'}})
    assert out == {'m_FilterMode': 1, 'm_Aniso': 4, 'm_MipBias': 0.0, 'm_WrapU': 0, 'm_WrapV': 0, 'm_WrapW': 0}


def test_bc1a_round_trip_keeps_binary_alpha():
    rng = np.random.default_rng(1)
    rgba = rng.integers(0, 256, (8, 8, 4), dtype=np.uint8)
    rgba[..., 3] = np.where(rng.random((8, 8)) < 0.3, 0, 255)
    rgba[:4, :4, 3] = 255  # one block opaque: the four-colour encoder's

    def opaque(image):
        h, w = image.shape[:2]
        return bytes(8 * (h // 4) * (w // 4))  # all black, colour0 == colour1 == 0

    data = bc1a.encode(rgba, opaque)
    assert len(data) == 32
    decoded = bc1a.decode(data, 8, 8)
    assert ((decoded[..., 3] == 0) == (rgba[..., 3] < bc1a.THRESHOLD)).all()
    assert bc1a.is_binary(rgba)
