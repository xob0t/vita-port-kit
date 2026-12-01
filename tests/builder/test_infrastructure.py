"""The kit's side of the builder: options, hooks, paths; and parsers that need no game files."""

import itertools
import struct
import types
from pathlib import Path

import pytest

from vitakit import home
from vitakit.builder import hooks, il2cpp, managers, options, paths, shader_object, shaderlab


def test_options_defaults_and_unknown_keys():
    values = options.load({'content_id': 'X'})
    assert values['imported_order'] == 'fileid'
    assert values['missing_scripts'] == 'error'
    assert values['texture_mipmaps'] is True
    with pytest.raises(options.OptionError, match='unknown'):
        options.load({'contentid': 'X'})
    with pytest.raises(options.OptionError):
        options.load({'imported_order': 'name'})


def test_paths_from_the_port_and_the_kit_home():
    assert paths.SLUG == 'ex'
    assert paths.PORT.work / 'ex-2018.2.19f1-vita' == paths.PROJECT
    assert paths.PORT.builds / 'ex-2018.2.19f1-vita' == paths.OUT
    assert paths.PORT.builds / 'ex-2018.2.19f1-vita-unity' == paths.REFERENCE
    assert paths.PORT.work / 'builder' == paths.WORK
    # Unity's extracted files: the kit's home, else an installed editor's; never the port's tools/external.
    assert paths.EDITOR_DATA in (
        home.tool('unity-2018.2.19f1') / 'Editor' / 'Data',
        home.EDITORS / '2018.2.19f1' / 'Editor' / 'Data',
    )
    assert 'external' not in paths.EDITOR_DATA.parts


def test_sdk_default_is_in_the_kit_home(monkeypatch):
    import importlib

    from vitakit import common

    monkeypatch.setattr(common, 'setting', lambda name: None)
    try:
        fresh = importlib.reload(paths)
        assert fresh.SDK == home.HOME / 'psp2-sdk' / 'sdk'
        assert fresh.SDK.anchor != str(fresh.SDK.parent)  # not a drive root
        monkeypatch.setattr(common, 'setting', lambda name: r'D:\sdk' if name == 'SCE_PSP2_SDK_DIR' else None)
        assert Path(r'D:\sdk') == importlib.reload(paths).SDK
    finally:
        monkeypatch.undo()
        importlib.reload(paths)


def test_build_incomplete_marker_is_beside_the_folder(tmp_path):
    assert paths.build_incomplete(tmp_path / 'ex-vita') == tmp_path / 'ex-vita.incomplete'


def test_execution_order_from_port_toml():
    assert managers.EXECUTION_ORDER[('UnityEngine.UI', 'ToggleGroup')] == 10
    assert managers.EXECUTION_ORDER[('UnityEngine.EventSystems', 'EventSystem')] == -1000


def test_hooks_file_registers(tmp_path):
    hooks_file = tmp_path / 'builder_hooks.py'
    hooks_file.write_text(
        'from vitakit.builder import hooks\n'
        'calls = []\n'
        "hooks.register('finish', calls.append)\n"
        "hooks.add('il2cpp_patch', 'patch one')\n"
        "hooks.add('il2cpp_patch', 'patch two')\n",
        encoding='utf-8',
    )
    try:
        hooks.reset()
        hooks.load(hooks_file)
        hooks.get('finish')('out')
        import sys

        assert sys.modules['vitakit_port_builder_hooks'].calls == ['out']
        assert hooks.get('il2cpp_patch') == ['patch one', 'patch two']
        assert hooks.get('package') is None
        with pytest.raises(KeyError):
            hooks.register('no such hook', None)
    finally:
        hooks.reset()
        hooks.load()


def test_build_lock_is_nothing_without_the_option():
    with paths.build_lock('test'):
        pass


def test_il2cpp_compiler_flags_take_the_patches_defines():
    patch = types.SimpleNamespace(compiler_flags=lambda: ' -DONE', stamp=lambda: 'one', patch=lambda: None)
    try:
        hooks.reset()
        hooks._loaded = True  # no hooks file
        assert il2cpp.compiler_flags() == '-O3'
        hooks.add('il2cpp_patch', patch)
        assert il2cpp.compiler_flags() == '-O3 -DONE'
    finally:
        hooks.reset()
        hooks.load()


def elf(sections, size=None):
    """A little-endian ELF32 file with these (type, offset, size) section headers."""
    shoff = 64
    data = bytearray(shoff + 40 * len(sections))
    data[:6] = b'\x7fELF\x01\x01'
    struct.pack_into('<I', data, 0x20, shoff)
    struct.pack_into('<HH', data, 0x2E, 40, len(sections))
    for i, (kind, offset, length) in enumerate(sections):
        struct.pack_into('<I', data, shoff + 40 * i + 4, kind)
        struct.pack_into('<II', data, shoff + 40 * i + 16, offset, length)
    return bytes(data[:size] if size else data)


def test_object_problem(tmp_path):
    good, short, other, bss = (tmp_path / n for n in ('good.obj', 'short.obj', 'other.obj', 'bss.obj'))
    good.write_bytes(elf([(1, 0, 52)]))
    short.write_bytes(elf([(1, 0, 52), (1, 0, 52)], size=100))
    other.write_bytes(b'MZ' + bytes(100))
    bss.write_bytes(elf([(8, 0, 1 << 20)]))
    assert il2cpp.object_problem(good) is None
    assert il2cpp.object_problem(bss) is None  # SHT_NOBITS takes no room in the file
    assert il2cpp.object_problem(short) == 'its section table runs past the end'
    assert il2cpp.object_problem(other) == 'not an ELF32 file'
    assert set(il2cpp.drop_broken_objects(tmp_path)) == {'short.obj', 'other.obj'}
    assert good.exists() and not short.exists()


def test_il2cpp_log_times_and_cache_poison(tmp_path):
    log = tmp_path / 'il2cpp.log'
    log.write_text('Total compilation time: 81234 milliseconds\nTotal link time: 9000 milliseconds\n')
    assert il2cpp.compile_times(log) == {'compile': 81.234, 'link': 9.0}
    assert not il2cpp.cache_poisoned(log)
    log.write_text('error L0073: reference to undefined symbol `x_gp_0_0_0_0`\n')
    assert il2cpp.cache_poisoned(log)


def test_methods_xml_without_unity_events(tmp_path):
    (tmp_path / 'Assets').mkdir()
    (tmp_path / 'Assets' / 'a.prefab').write_text('--- !u!1 &1\nGameObject:\n  m_Name: x\n')
    assert il2cpp.methods_xml(tmp_path, None) == '<linker>\r\n</linker>\r\n'


def test_code_outputs_are_not_data_files():
    assert il2cpp.is_code_output('Media/Modules/il2CppAssemblies.suprx')
    assert il2cpp.is_code_output('Media/Plugins/Clock.suprx')
    assert il2cpp.is_code_output('Media/Resources/mscorlib.dll-resources.dat')
    assert not il2cpp.is_code_output('Media/level0')
    assert il2cpp.hex_bytes('', 4, 'x') == [0, 0, 0, 0]
    assert il2cpp.hex_bytes('0x01 0xff', 2, 'x') == [1, 255]


def test_pragmas():
    text = '#pragma vertex vert\n  #pragma multi_compile _ FOO BAR // comment\n#pragma target 3.0\n'
    assert shaderlab.pragmas(text) == [
        ('vertex', ['vert']),
        ('multi_compile', ['_', 'FOO', 'BAR']),
        ('target', ['3.0']),
    ]


@pytest.mark.parametrize('materials', [(), ({'A'},), ({'A', 'C'}, {'B'}), ({'A', 'B', 'C', 'X'},)])
def test_variants_narrowed_like_the_full_product(materials):
    directives = [
        ('multi_compile', [None, 'X', 'Y']),
        ('shader_feature', [None, 'A']),
        ('shader_feature', [None, 'B']),
        ('multi_compile', ['P', 'Q']),
        ('shader_feature', [None, 'C']),
    ]
    snippet = types.SimpleNamespace(directives=directives)
    got = shader_object.enumerate_variants(snippet, [frozenset(m) for m in materials])
    features = {'A', 'B', 'C'}
    allowed = {frozenset()} | {frozenset(m) & features for m in materials}
    expected = []
    for combo in itertools.product(*(s for _, s in directives)):
        keywords = [k for k in combo if k]
        if frozenset(k for k in keywords if k in features) in allowed:
            expected.append(keywords)
    assert got == expected


def test_app_version_in_the_player_settings(monkeypatch):
    """psp2AppVersion (param.sfo's APP_VER) is vitakit.version's, not a fixed 01.00; [builder] app_version wins."""
    from vitakit.builder import editor_settings

    editor_settings.app_version.cache_clear()
    try:
        assert editor_settings.build_script()['psp2AppVersion'] == '01.00'  # the test port is no git checkout
        editor_settings.app_version.cache_clear()
        monkeypatch.setitem(editor_settings.OPTIONS, 'app_version', '01.43')
        assert editor_settings.build_script()['psp2AppVersion'] == '01.43'
        assert editor_settings.EDITOR_DEFAULTS['psp2MasterVersion'] == '01.00'
    finally:
        editor_settings.app_version.cache_clear()
