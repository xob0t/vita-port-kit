from pathlib import Path

import pytest

from vitakit.downgrade.rules import current_bytes, current_text, project, shaders, sprites


def test_current_bytes(tmp_path):
    (tmp_path / 'a.txt').write_text('export', encoding='utf-8')
    (tmp_path / 'copy').write_text('copied', encoding='utf-8')
    assert current_text(tmp_path, {}, Path('a.txt')) == 'export'
    assert current_bytes(tmp_path, {Path('a.txt'): b'rule'}, Path('a.txt')) == b'rule'
    assert current_text(tmp_path, {Path('a.txt'): tmp_path / 'copy'}, Path('a.txt')) == 'copied'


def test_link_xml():
    text = project.link_xml(
        [Path('Rewired_Windows.dll'), Path('Assembly-CSharp.dll')],
        'vita',
        {'vita': {'UnityEngine.PSVitaModule': ['UnityEngine.PSVita.Diagnostics']}},
        {'vita': {'Rewired_Windows'}},
    )
    assert '<assembly fullname="Assembly-CSharp" preserve="all"/>' in text
    assert 'Rewired_Windows' not in text
    assert '<type fullname="UnityEngine.PSVita.Diagnostics" preserve="all"/>' in text
    assert 'Rewired_Windows' in project.link_xml([Path('Rewired_Windows.dll')], 'windows')


def test_product_guid():
    text = 'PlayerSettings:\n  productGUID:\n    data[0]: 1\n    data[1]: 0\n    data[2]: 0\n    data[3]: 16\n  x: 1\n'
    assert '  productGUID: 1000000000000000000000000' in project.product_guid(text)
    with pytest.raises(SystemExit):
        project.product_guid('PlayerSettings:\n')


def test_set_keys():
    text = 'A:\n  a: 1\n  b: 2\n'
    assert project.set_keys(text, {'a': '5'}, 'A') == 'A:\n  a: 5\n  b: 2\n'
    assert project.set_keys(text, {'c': '3'}, 'A', missing='append').endswith('  c: 3\n')
    with pytest.raises(SystemExit, match='has no c'):
        project.set_keys(text, {'c': '3'}, 'A')
    levels = 'Q:\n    q: 1\n    q: 2\n'
    assert project.set_keys(levels, {'q': '0'}, 'Q', '    ', repeated='all') == 'Q:\n    q: 0\n    q: 0\n'
    with pytest.raises(SystemExit, match='2 entries'):
        project.set_keys(levels, {'q': '0'}, 'Q', '    ')


def test_settings_overlay(tmp_path):
    settings = tmp_path / 'ProjectSettings'
    settings.mkdir()
    (settings / 'ProjectSettings.asset').write_text(
        'PlayerSettings:\n  productGUID:\n    data[0]: 0\n    data[1]: 0\n    data[2]: 0\n    data[3]: 0\n'
        '  usePlayerLog: 0\n',
        encoding='utf-8',
    )
    (settings / 'DynamicsManager.asset').write_text('  m_AutoSimulation: 0\n', encoding='utf-8')
    overlay = project.settings_overlay(tmp_path, 'vita', platform_player={'vita': {'psp2PowerMode': '2'}})
    text = overlay[Path('ProjectSettings/ProjectSettings.asset')].decode()
    assert '  usePlayerLog: 1' in text
    assert '  displayResolutionDialog: 0' in text
    assert '  psp2PowerMode: 2' in text
    assert overlay[Path('ProjectSettings/DynamicsManager.asset')] == b'  m_AutoSimulation: 1\n'


def test_mask_logic_and_dot_literals():
    assert shaders.mask_logic('x = uint4(a) & uint4(b);') == 'x = (a) * (b);'
    text, count = shaders.narrow_dot_literals('r = dot(float4(1.0, 2.0, 3.0, 0.0), t.xyz);')
    assert (text, count) == ('r = dot(float3(1.0, 2.0, 3.0), t.xyz);', 1)


def test_macros_take_the_ports_prefix(make_port):
    make_port()
    program = 'CGPROGRAM\nsampler3D _Volume;\nfloat4 f() { return tex3D(_Volume, 0); }\nENDCG'
    out = shaders.no_3d_samplers_on_psp2(program)
    assert 'EXAMPLE_TEX3D(_Volume' in out
    assert '#define EXAMPLE_TEX3D(s, c) float4(1, 1, 1, 1)' in out
    repeated = 'CGPROGRAM\nfloat4 _A;\nfloat4 _A;\nENDCG'
    assert '#ifndef EXAMPLE_DECLARED__A' in shaders.guard_repeated_declarations(repeated)


def test_linear_fog(make_port):
    make_port()
    text = (
        'CGPROGRAM\n#pragma shader_feature FOG_LINEAR\n'
        'tmp0.x = tmp1.z / _ProjectionParams.y;\n'
        'tmp0.x = 1.0 - tmp0.x;\n'
        'tmp0.x = tmp0.x * _ProjectionParams.z;\n'
        'tmp0.x = max(tmp0.x, 0.0);\n'
        'o.fog = tmp0.x * unity_FogParams.z;\nENDCG'
    )
    out, features, rewritten = shaders.linear_fog('Test', text)
    assert (features, rewritten) == (1, 1)
    assert '#pragma multi_compile __ FOG_LINEAR' in out
    assert 'EXAMPLE_Z_0_FAR_FROM_CLIPSPACE(tmp1.z)' in out
    assert '#ifndef EXAMPLE_Z_0_FAR_FROM_CLIPSPACE' in out


def test_sprite_reorder():
    text = (
        'TextureImporter:\n  fileIDToRecycleName:\n    21300000: b\n    21300002: a\n  spriteSheet:\n    sprites:\n'
        '    - serializedVersion: 2\n      name: b\n      rect: {}\n'
        '    - serializedVersion: 2\n      name: a\n      rect: {}\n'
        '    outline: []\n'
    )
    new, ids = sprites.reorder(text, ['a', 'b'], 21300010)
    assert new.index('name: a') < new.index('name: b')
    assert ids == {21300002: 21300010, 21300000: 21300012}
    assert sprites.reorder(text, ['a', 'c']) is None


def test_mesh_outline():
    out = sprites.mesh_outline((0, 0, 2, 2), [0, 0, 2, 0, 0, 2])
    assert out == '      outline:\n      - - {x: -1, y: -1}\n        - {x: 1, y: -1}\n        - {x: -1, y: 1}\n'
    assert sprites.mesh_outline((0, 0, 2, 2), []) == '      outline: []\n'
    assert sprites.unquoted("'a b'") == 'a b'


def test_uscsandbox_patches_from_port_toml(make_port):
    make_port()
    assert shaders.port_patches() == ('swizzle', 'staterefs', 'tiers')
    assert [p.name for p in shaders.patch_files()] == [
        'uscsandbox-swizzle.patch',
        'uscsandbox-staterefs.patch',
        'uscsandbox-tiers.patch',
    ]
    make_port('[downgrade]\nuscsandbox_patches = ["swizzle"]\n')
    assert shaders.port_patches() == ('swizzle',)
    assert [p.name for p in shaders.patch_files()] == ['uscsandbox-swizzle.patch']
