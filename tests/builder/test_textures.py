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


def test_target_size_importer_mode_respects_npot_and_sprites():
    # nPOTScale=1 (ToNearest, linear half-up): 384 -> 512, 381 -> 256; 128x93 -> 128x64
    s = settings(nPOTScale='1', psp2={'overridden': '1', 'textureFormat': str(textures.DXT1), 'maxTextureSize': '2048'})
    assert textures.target_size(384, 381, s, resize='importer') == (512, 256)
    assert textures.target_size(128, 93, s, resize='importer') == (128, 64)
    # nPOTScale=2 (ToLarger) and 3 (ToSmaller)
    assert textures.target_size(93, 93, {**s, 'nPOTScale': '2'}, resize='importer') == (128, 128)
    assert textures.target_size(93, 93, {**s, 'nPOTScale': '3'}, resize='importer') == (64, 64)
    # Sprite textures (textureType=8) with nPOTScale=0 stay at their original NPOT dimensions
    sp = settings(
        textureType='8',
        nPOTScale='0',
        psp2={'overridden': '1', 'textureFormat': str(textures.DXT1), 'maxTextureSize': '2048'},
    )
    assert textures.target_size(180, 180, sp, resize='importer') == (180, 180)
    # Oversize textures still downscale to maxTextureSize
    assert textures.target_size(4096, 2048, {**sp, 'maxTextureSize': '1024'}, resize='importer') == (2048, 1024)


def test_compressed_mipmaps_pad_small_levels(tmp_path, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(textures, 'CACHE', tmp_path / 'cache')
    path = tmp_path / 'tex.png'
    rgba = np.full((8, 8, 4), (200, 100, 50, 255), dtype=np.uint8)
    Image.fromarray(rgba, 'RGBA').save(path)
    s = settings(mipmaps={'sRGBTexture': '1', 'enableMipMap': '1'})
    data = textures.pixels(path, s, textures.DXT1, rgba, mips=4)
    # 8x8 (32 B) + 4x4 (8 B) + 2x2 (8 B) + 1x1 (8 B) = 56 bytes
    assert len(data) == textures.image_size(8, 8, textures.DXT1, 4) == 56


def test_compressed_cubemap_with_mipmaps(tmp_path):
    from PIL import Image

    from vitakit.builder import assets

    img_path = tmp_path / 'Cube.png'
    meta_path = tmp_path / 'Cube.png.meta'
    Image.fromarray(np.full((6 * 8, 8, 4), (100, 150, 200, 255), dtype=np.uint8), 'RGBA').save(img_path)
    meta_path.write_text(
        'fileFormatVersion: 2\nguid: 11111111111111111111111111111111\nTextureImporter:\n'
        '  mipmaps:\n    enableMipMap: 1\n    sRGBTexture: 1\n  isReadable: 0\n  textureType: 0\n'
        '  textureShape: 2\n  alphaUsage: 0\n  platformSettings:\n'
        '  - buildTarget: PSP2\n    maxTextureSize: 2048\n    textureFormat: 10\n    overridden: 1\n',
        encoding='utf-8',
    )
    a = assets.Asset('11111111111111111111111111111111', 'Cube.png', '.png', str(meta_path), classes={8900000: 89})
    st = textures.Stream('test.resS', bytearray())
    out = textures.cubemap(a, 'test', st, project=tmp_path)
    assert out['m_Width'] == 8 and out['m_Height'] == 8
    assert out['m_TextureFormat'] == textures.DXT1
    assert out['m_MipCount'] == 4
    assert out['m_CompleteImageSize'] == 56
    assert out['m_StreamData']['size'] == 6 * 56
    assert len(st.data) == 6 * 56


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
