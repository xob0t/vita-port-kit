import subprocess
import sys
from pathlib import Path

import pytest

from vitakit import common, home


def test_port_names(make_port):
    root = make_port()
    assert root == common.ROOT
    assert root / 'work' == common.WORK
    assert root / 'artifacts' / 'downgrade' == common.ARTIFACTS
    assert root / 'tools' / 'downgrade' == common.HERE
    assert common.TARGET == '2018.2.19f1'
    assert common.SOURCE_VERSION == '2019.4.13f1'
    assert common.STEAM_APP_ID == '123450'
    assert common.STEAM_GAME == common.STEAM / 'steamapps' / 'common' / 'Example'
    assert common.GOG_GAME == common.GOG_GAMES / 'Example'
    with pytest.raises(AttributeError):
        _ = common.NOT_A_NAME


def test_from_import_of_port_names(make_port):
    root = make_port()
    from vitakit.common import DEFAULT_GAME, WORK

    assert root / 'work' == WORK
    assert common.default_game() == DEFAULT_GAME


def test_folders(make_port):
    root = make_port()
    assert common.project_folder('2018.2.19f1', 'vita') == root / 'work' / 'example-2018.2.19f1-vita'
    assert common.project_folder('2018.2.19f1', 'windows') == root / 'work' / 'example-2018.2.19f1'
    assert common.rewritten_folder('2018.2.19f1', 'vita') == root / 'work' / 'assemblies-2018.2.19f1-vita'
    assert common.build_folder('vita') == root / 'builds' / 'example-2018.2.19f1-vita'
    assert common.build_folder('vita', unity=True) == root / 'builds' / 'example-2018.2.19f1-vita-unity'
    assert (
        common.build_folder('windows', 'il2cpp', scenes=True) == root / 'builds' / 'example-2018.2.19f1-il2cpp-scenes'
    )


def test_rewritten_folder_without_suffix(make_port):
    root = make_port('[downgrade]\nassemblies_suffix = false')
    assert common.rewritten_folder('2018.2.19f1', 'vita') == root / 'work' / 'assemblies-2018.2.19f1'


def test_default_game(make_port, monkeypatch, tmp_path):
    make_port()
    steam, gog = tmp_path / 'steam' / 'Example', tmp_path / 'gog' / 'Example'
    monkeypatch.setattr(common, 'STEAM', tmp_path / 'steam-root')
    monkeypatch.setattr(common, 'GOG_GAMES', tmp_path / 'gog')
    steam = common.STEAM / 'steamapps' / 'common' / 'Example'
    assert common.default_game() == steam  # neither has it: Steam's
    gog.mkdir(parents=True)
    (gog / 'Example.exe').write_bytes(b'')
    assert common.default_game() == gog  # only GOG's has it
    monkeypatch.setenv('EXAMPLE_GAME', str(tmp_path / 'elsewhere'))
    assert common.default_game() == tmp_path / 'elsewhere'


def test_vita_host_order(make_port, monkeypatch):
    make_port('host_fallbacks = ["ALT_VITA_HOST"]\n')
    assert common.vita_host_setting() == (None, None)
    monkeypatch.setenv('ALT_VITA_HOST', '10.0.0.1')
    assert common.vita_host_setting() == ('ALT_VITA_HOST', '10.0.0.1')
    monkeypatch.setenv('VITA_HOST', '10.0.0.2')
    assert common.vita_host_setting() == ('VITA_HOST', '10.0.0.2')
    monkeypatch.setenv('EXAMPLE_VITA_HOST', '10.0.0.3')
    assert common.vita_host() == '10.0.0.3'
    assert common.VITA_HOST == '10.0.0.3'


def test_vita_host_missing(make_port):
    make_port()
    with pytest.raises(SystemExit, match='EXAMPLE_VITA_HOST'):
        common.vita_host()


def test_tools_in_the_shared_home():
    assert common.CECIL == home.HOME / 'mono.cecil-0.10.0-beta6' / 'Mono.Cecil.dll'
    assert common.ASSETRIPPER.parent == home.HOME / 'assetripper-2.0.0'
    assert common.DOTNET == home.HOME / 'dotnet-8.0.425'
    assert common.unity_files('2018.2.19f1') == home.HOME / 'unity-2018.2.19f1'
    assert common.EXTERNAL == home.HOME
    assert common.uscsandbox_folder('ab' * 32).name == 'uscsandbox-563391b84911-abababababab'


def test_editor_data_prefers_by_mode(make_port, monkeypatch, tmp_path):
    monkeypatch.setattr(common, 'unity_files', lambda version: tmp_path / 'extracted')
    monkeypatch.setattr(common, 'editor_folder', lambda version: tmp_path / 'editor' / 'Editor')
    (tmp_path / 'extracted' / 'Editor' / 'Data').mkdir(parents=True)
    (tmp_path / 'editor' / 'Editor' / 'Data').mkdir(parents=True)
    make_port()
    assert common.editor_data('x') == tmp_path / 'extracted' / 'Editor' / 'Data'
    make_port('[setup]\nvita = "editor"')
    assert common.editor_data('x') == tmp_path / 'editor' / 'Editor' / 'Data'


def test_run_both_forms(make_port, capsys):
    root = make_port()
    common.run([sys.executable, '-c', 'pass'])
    with pytest.raises(subprocess.CalledProcessError):
        common.run([sys.executable, '-c', 'raise SystemExit(3)'])
    common.run('A step', [sys.executable, '-c', 'print("hello")'], 'probe')
    assert 'hello' in (root / 'artifacts' / 'downgrade' / 'tools' / 'probe.log').read_text(encoding='utf-8')


def test_max_root(make_port, monkeypatch):
    make_port()
    assert common.max_root() == 259 - 1 - 137
    assert common.max_root(['windows']) is None
    make_port('[paths]\nlongest = { vita = 114, il2cpp = 150 }\nlong_paths_off = 188')
    monkeypatch.setattr(common, 'long_paths_enabled', lambda: True)
    assert common.max_root(['vita']) == 144
    assert common.max_root(['vita', 'il2cpp']) == 108
    monkeypatch.setattr(common, 'long_paths_enabled', lambda: False)
    assert common.max_root(['vita']) == 70


def test_root_too_long(make_port):
    make_port()
    assert common.root_too_long(root='a' * 121) == ''
    assert 'characters long' in common.root_too_long(root='a' * 122)
    # UTF-16 units: a character outside the BMP counts twice, as Windows counts it.
    assert common.root_too_long(root='a' * 119 + '\U0001f600') == ''
    assert common.root_too_long(root='a' * 120 + '\U0001f600')
    assert common.root_too_long(['vita'], extracting=True, root='a' * 10) == ''


def test_hash_algorithm():
    assert common.hash_algorithm('a' * 40) == 'sha1'
    assert common.hash_algorithm('a' * 128) == 'sha512'
    assert common.hash_algorithm('a' * 64) == 'sha256'
    assert common.hash_algorithm(None) == 'sha256'


def test_apply_patch(tmp_path):
    folder = tmp_path / 'tree'
    folder.mkdir()
    (folder / 'a.txt').write_bytes(b'one\r\ntwo\r\nthree\r\n')
    patch = tmp_path / 'change.patch'
    patch.write_text(
        'A comment.\n--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three\n', encoding='utf-8'
    )
    common.apply_patch(patch, folder)
    assert (folder / 'a.txt').read_bytes() == b'one\r\nTWO\r\nthree\r\n'
    with pytest.raises(SystemExit, match='does not match'):
        common.apply_patch(patch, folder)


def test_meta_helpers(tmp_path):
    assert common.meta_of(Path('a.b.png')) == Path('a.b.png.meta')
    assert common.guid_for('plugin', 'ExampleCompat') == common.guid_for('plugin', 'ExampleCompat')
    assert 'folderAsset: yes' in common.stable_meta('folder', 'x', 'DefaultImporter')
    meta = tmp_path / 'x.meta'
    meta.write_text('fileFormatVersion: 2\nguid: ' + 'a' * 32 + '\n', encoding='utf-8')
    assert common.meta_guid(meta) == 'a' * 32


def test_shader_name_after_comments():
    assert common.SHADER_NAME.match('// decompiled\n// by USCSandbox\nShader "A/B" {')[1] == 'A/B'
    assert common.SHADER_NAME.match('Shader "Plain" {')[1] == 'Plain'


def test_split_at_dashes():
    assert common.split_at_dashes(['a', '--', 'b']) == (['a'], ['b'])
    assert common.split_at_dashes(['a']) == (['a'], [])


def test_plain_and_digest():
    assert common.plain({3, 1, 2}) == 'set[1, 2, 3]'
    assert common.plain(object()) is None

    def function(x):
        return x + common.SCAN_BAR

    assert common.code_digest(function) == common.code_digest(function)


def test_scan_cache(make_port, tmp_path):
    make_port()
    folder = tmp_path / 'export'
    folder.mkdir()
    (folder / 'a.txt').write_text('a', encoding='utf-8')
    (folder / 'b.bin').write_text('bb', encoding='utf-8')
    calls = []

    def size(path):
        calls.append(path.name)
        return path.stat().st_size

    first = common.scan('sizes', folder, lambda r: r.suffix == '.txt', size)
    assert first == {Path('a.txt'): 1}
    common.listing.cache_clear()
    second = common.scan('sizes', folder, lambda r: r.suffix == '.txt', size)
    assert second == first
    assert calls == ['a.txt']  # the second scan read the cache


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows junctions')
def test_walk_links(tmp_path):
    import _winapi

    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'f').write_text('x', encoding='utf-8')
    (tmp_path / 'tree').mkdir()
    _winapi.CreateJunction(str(tmp_path / 'target'), str(tmp_path / 'tree' / 'link'))
    assert common.walk(tmp_path / 'tree', links=True) == {Path('link'): common.LINK}
    assert Path('link/f') in common.walk(tmp_path / 'tree')


def test_build_switches(make_port, monkeypatch):
    make_port()
    monkeypatch.setattr(common, 'BUILD_SWITCHES', {})
    common.add_switches({'EXAMPLE_PROF': common.Switch('code', '0 1', '0', '0')}, before='EXAMPLE_GFX_JOBS')
    assert list(common.switches()) == ['EXAMPLE_PROF', 'EXAMPLE_GFX_JOBS']
    common.add_switches({'EXAMPLE_FIRST': common.Switch('code', '0 1', '1', '0')})
    assert list(common.switches()) == ['EXAMPLE_PROF', 'EXAMPLE_GFX_JOBS', 'EXAMPLE_FIRST']
    assert common.build_switches('vita') == {'EXAMPLE_PROF': '0', 'EXAMPLE_GFX_JOBS': 'on', 'EXAMPLE_FIRST': '1'}
    assert common.build_switches('windows', ('code',)) == {'EXAMPLE_PROF': '0', 'EXAMPLE_FIRST': '0'}
    monkeypatch.setenv('EXAMPLE_PROF', '2')
    with pytest.raises(SystemExit, match='EXAMPLE_PROF takes 0, 1'):
        common.build_switches('vita')


def test_vita_data_switch(make_port, monkeypatch):
    make_port('[downgrade]\nvita_data_switch = "EXAMPLE_VITA_DATA"')
    monkeypatch.setattr(common, 'BUILD_SWITCHES', {})
    common.add_switches(
        {
            'EXAMPLE_VITA_DATA': common.Switch('build', '0 1', '0', '0'),
            'EXAMPLE_MERGE': common.Switch('build', 'on off', 'on', 'off'),
            'EXAMPLE_STRIP': common.Switch('build', 'on off', 'EXAMPLE_MERGE', 'EXAMPLE_MERGE'),
        }
    )
    assert common.build_switches('windows')['EXAMPLE_MERGE'] == 'off'
    monkeypatch.setenv('EXAMPLE_VITA_DATA', '1')
    values = common.build_switches('windows')
    assert values['EXAMPLE_MERGE'] == 'on'
    assert values['EXAMPLE_STRIP'] == 'on'
    assert 'EXAMPLE_VITA_DATA=1*' in common.describe_switches(values)


def test_delete_and_finish(tmp_path):
    folder = tmp_path / 'tool'
    (folder / 'sub').mkdir(parents=True)
    (folder / 'sub' / 'f').write_bytes(b'12345')
    deleted, left = common.delete(folder)
    assert (deleted, left) == (5, [])
    assert not folder.exists()
    leftover = tmp_path / ('x' + common.DELETING)
    leftover.mkdir()
    common.finish_deleting(tmp_path)
    assert not leftover.exists()


def test_github_source_and_download(tmp_path, monkeypatch):
    import hashlib
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('repo-abc/README.md', 'hi')
        archive.writestr('repo-abc/src/a.py', 'x = 1')
    data = buffer.getvalue()

    def fetch(url, part):
        part.write_bytes(data)

    monkeypatch.setattr(common, 'fetch', fetch)
    folder = common.github_source('o/repo', 'abc', hashlib.sha256(data).hexdigest(), tmp_path / 'repo')
    assert (folder / 'src' / 'a.py').read_text(encoding='utf-8') == 'x = 1'
    with pytest.raises(SystemExit, match='not the pinned file'):
        common.download('https://example.invalid/f', tmp_path / 'f', '0' * 64)
    assert not (tmp_path / 'f.part').exists()
