from pathlib import Path
from types import SimpleNamespace

import pytest

from vitakit import setup
from vitakit.downgrade import doctor


def test_extract_command():
    archive, out = Path('D:/sdk.7z'), Path('D:/out')
    assert setup.extract_command(Path('D:/sdk.zip'), out, '7z.exe', None) is None
    assert setup.extract_command(archive, out, '7z.exe', 'tar.exe')[:2] == ['7z.exe', 'x']
    assert setup.extract_command(archive, out, None, 'tar.exe') == ['tar.exe', '-xf', str(archive), '-C', str(out)]
    with pytest.raises(SystemExit, match='No tool'):
        setup.extract_command(archive, out, None, None)


def test_msi_files(tmp_path):
    (tmp_path / 'a' / 'b').mkdir(parents=True)
    (tmp_path / 'a' / 'TMServer.msi').write_bytes(b'')
    (tmp_path / 'a' / 'b' / 'PublishingTools.MSI').write_bytes(b'')
    found = setup.msi_files([tmp_path, tmp_path / 'a'])
    assert [p.name for p in found] == ['TMServer.msi', 'PublishingTools.MSI']
    assert [p.name for p in setup.msi_files([tmp_path], depth=1)] == ['TMServer.msi']  # a/, not a/b/


def test_unity_pref_name():
    # djb2 (xor) of the key, as Unity names EditorPrefs values in the registry.
    value = 5381
    for byte in b'CacheServerMode':
        value = ((value * 33) ^ byte) & 0xFFFFFFFF
    assert setup.unity_pref_name('CacheServerMode') == f'CacheServerMode_h{value}'


def test_sdk_default_is_not_a_drive_root(kit_home):
    assert doctor.VITA_SDK_FOLDER.name == 'psp2-sdk'
    assert doctor.VITA_SDK_FOLDER.parent != Path(doctor.VITA_SDK_FOLDER.anchor)
    installer = setup.Setup(SimpleNamespace(vita_sdk_dir='C:\\'))
    with pytest.raises(SystemExit, match='root of a drive'):
        installer.sdk_destination()
    installer = setup.Setup(SimpleNamespace(vita_sdk_dir=str(kit_home / 'sdk')))
    assert installer.sdk_destination() == kit_home / 'sdk'


def test_sdk_candidates_honour_the_variable(monkeypatch, tmp_path):
    monkeypatch.setattr(
        doctor, 'env', lambda name: (str(tmp_path / 'mine'), False) if name == 'SCE_PSP2_SDK_DIR' else (None, False)
    )
    candidates = doctor.sdk_candidates()
    assert candidates[0] == tmp_path / 'mine'
    assert doctor.VITA_SDK_FOLDER / 'sdk' in candidates
    assert Path(r'C:\vitasdk\sdk') in candidates  # looked for, never written


def fake_tool(tmp_path, monkeypatch, verify):
    tool = setup.Adoptable('fake-1.0', ['fake'], verify, 'a fake tool')
    monkeypatch.setattr(setup, 'ADOPTABLE', [tool])
    port = tmp_path / 'port'
    source = port / 'tools' / 'external' / 'fake'
    (source / 'sub').mkdir(parents=True)
    (source / 'tool.exe').write_bytes(b'x' * 10)
    (source / 'sub' / 'data').write_bytes(b'y' * 5)
    (source / '__pycache__').mkdir()
    (port / 'tools' / 'external' / 'downgrade-bin').mkdir()
    return port, source


def test_adopt_copies_a_verified_tool(tmp_path, monkeypatch, kit_home):
    port, source = fake_tool(tmp_path, monkeypatch, lambda folder: '' if (folder / 'tool.exe').exists() else 'no exe')
    results = {name: (outcome, size) for name, outcome, size in setup.adopt(port)}
    assert results['fake-1.0'][0].startswith('copied from')
    assert results['fake-1.0'][1] == 15
    assert results['downgrade-bin'][0].startswith('left in the port')
    assert (kit_home / 'fake-1.0' / 'sub' / 'data').read_bytes() == b'y' * 5
    assert not (kit_home / 'fake-1.0' / '__pycache__').exists()
    assert (source / 'tool.exe').exists()  # copied, not moved
    assert 'fake-1.0' in (kit_home / setup.ADOPTED_LOG).read_text(encoding='utf-8')
    again = {name: outcome for name, outcome, _ in setup.adopt(port)}
    assert again['fake-1.0'].startswith('already in')


def test_adopt_refuses_another_version(tmp_path, monkeypatch, kit_home):
    port, _ = fake_tool(tmp_path, monkeypatch, lambda folder: 'version 9, not 1.0')
    results = {name: outcome for name, outcome, _ in setup.adopt(port)}
    assert 'version 9' in results['fake-1.0']
    assert not (kit_home / 'fake-1.0').exists()


def test_adopt_dry_run(tmp_path, monkeypatch, kit_home):
    port, _ = fake_tool(tmp_path, monkeypatch, lambda folder: '')
    results = {name: outcome for name, outcome, _ in setup.adopt(port, dry_run=True)}
    assert results['fake-1.0'].startswith('would copy')
    assert not (kit_home / 'fake-1.0').exists()


def test_verify_unity_files(tmp_path):
    from vitakit.downgrade import pipeline

    data = tmp_path / 'Editor' / 'Data'
    for relative in doctor.EDITOR_DATA_CHECKED + doctor.EDITOR_DATA_CHECKED_VITA:
        (data / relative).parent.mkdir(parents=True, exist_ok=True)
        (data / relative).write_bytes(b'')
    player = data / 'PlaybackEngines' / 'PSP2Player' / 'PSP2Player_Il2cpp.self'
    assert 'not 2018.2.19f1' in setup.verify_unity_files(tmp_path)
    content = bytearray(pipeline.VITA_PATCHER_USSE_OFFSET + 8)
    at = pipeline.VITA_PATCHER_USSE_OFFSET
    content[at - 4 : at + 4] = pipeline.VITA_PATCHER_USSE_UNITY.to_bytes(4, 'little') * 2
    player.write_bytes(content)
    assert setup.verify_unity_files(tmp_path) == ''


def test_verify_dotnet(tmp_path):
    assert setup.verify_dotnet(tmp_path) == 'no dotnet.exe'
    (tmp_path / 'dotnet.exe').write_bytes(b'')
    (tmp_path / 'sdk' / '8.0.100').mkdir(parents=True)
    assert 'no SDK 8.0.425' in setup.verify_dotnet(tmp_path)
    (tmp_path / 'sdk' / '8.0.425').mkdir()
    assert setup.verify_dotnet(tmp_path) == ''


def test_verify_vgmstream_and_helper(tmp_path, kit_home, monkeypatch):
    import hashlib
    import zipfile

    from vitakit import common

    assert setup.verify_vgmstream(tmp_path) == 'no vgmstream-cli.exe'
    exe = tmp_path / 'vgmstream-cli.exe'
    exe.write_bytes(b'fake-vgmstream')
    assert 'differs from vgmstream' in setup.verify_vgmstream(tmp_path)

    fake_hash = hashlib.sha256(b'fake-vgmstream').hexdigest()
    monkeypatch.setattr(setup, 'VGMSTREAM_CLI_SHA256', fake_hash)
    assert 'lacks' in setup.verify_vgmstream(tmp_path)
    for dll in setup.VGMSTREAM_DLLS:
        (tmp_path / dll).write_bytes(b'')
    assert setup.verify_vgmstream(tmp_path) == ''

    # common.vgmstream() extracts the pinned archive into <HOME>/vgmstream-<version>.
    target = kit_home / f'vgmstream-{common.VGMSTREAM_VERSION}' / 'vgmstream-cli.exe'
    monkeypatch.setattr(common, 'VGMSTREAM', target)

    def fake_download(_url, dest, _digest):
        with zipfile.ZipFile(dest, 'w') as zf:
            zf.writestr('vgmstream-cli.exe', b'cli')
            zf.writestr('avcodec-vgmstream-59.dll', b'dll')
        return dest

    monkeypatch.setattr(common, 'download', fake_download)
    assert common.vgmstream() == target
    assert target.read_bytes() == b'cli'
    assert (target.parent / 'avcodec-vgmstream-59.dll').read_bytes() == b'dll'


def test_winapi_hardening(tmp_path, monkeypatch):
    import sys

    if sys.platform != 'win32':
        pytest.skip('Windows-only ctypes API')
    from vitakit.downgrade import winapi

    dism = Path(winapi.system_program('dism.exe'))
    assert dism.is_absolute()
    assert dism.name.lower() == 'dism.exe'
    assert dism.parent.name.lower() == 'system32'

    unsigned = tmp_path / 'plain.txt'
    unsigned.write_text('hello', encoding='utf-8')
    assert winapi.authenticode(unsigned) == ('NotSupportedFileFormat', '', '')

    # Revocation requested: an offline/unknown chain status turns a Valid result into UnknownError.
    monkeypatch.setattr(winapi.wintrust, 'WinVerifyTrust', lambda _hwnd, _act, _data: 0)
    monkeypatch.setattr(winapi, 'signer_cert', lambda _state: None)
    monkeypatch.setattr(winapi, 'revocation_checked', lambda _state: False)
    assert winapi.authenticode(unsigned, revocation=True) == ('UnknownError', '', '')
    monkeypatch.setattr(winapi, 'revocation_checked', lambda _state: True)
    assert winapi.authenticode(unsigned, revocation=True) == ('Valid', '', '')

    # run_elevated must raise when ShellExecuteEx returns no process handle.
    monkeypatch.setattr(winapi.shell32, 'ShellExecuteExW', lambda _ptr: 1)
    with pytest.raises(RuntimeError, match='without a process to wait for'):
        winapi.run_elevated(str(dism), '')

    # run_elevated must raise when WaitForSingleObject fails.
    def fake_exec(ptr):
        ptr._obj.hProcess = 123
        return 1

    closed = []
    monkeypatch.setattr(winapi.shell32, 'ShellExecuteExW', fake_exec)
    monkeypatch.setattr(winapi.kernel32, 'WaitForSingleObject', lambda _h, _t: 0xFFFFFFFF)
    monkeypatch.setattr(winapi.kernel32, 'CloseHandle', lambda h: closed.append(h) or 1)
    with pytest.raises(OSError, match='Waiting for'):
        winapi.run_elevated(str(dism), '')
    assert closed == [123]

    # run_elevated must raise when exit code is STILL_ACTIVE.
    def fake_exit_code(_h, out_ptr):
        out_ptr._obj.value = winapi.STILL_ACTIVE
        return 1

    closed.clear()
    monkeypatch.setattr(winapi.kernel32, 'WaitForSingleObject', lambda _h, _t: winapi.WAIT_OBJECT_0)
    monkeypatch.setattr(winapi.kernel32, 'GetExitCodeProcess', fake_exit_code)
    with pytest.raises(RuntimeError, match='still running'):
        winapi.run_elevated(str(dism), '')
    assert closed == [123]


def test_lf():
    assert setup.lf(b'a\r\nb\n') == b'a\nb\n'


def test_downloaded_sdk_settles_where_the_tools_look(tmp_path):
    """archive.org's PSVITA.zip extracts to PSVITA/sdk: setup moves PSVITA's folders up, so the SDK is
    <psp2-sdk>/sdk, common.vita_sdk()'s default (the builder's and the native plugin's)."""
    destination = tmp_path / 'psp2-sdk'
    sdk = destination / 'PSVITA' / 'sdk'
    (sdk / 'host_tools').mkdir(parents=True)
    (destination / 'PSVITA' / 'Installers').mkdir()
    assert setup.settle_sdk(destination, sdk) == destination / 'sdk'
    assert (destination / 'sdk' / 'host_tools').is_dir()
    assert (destination / 'Installers').is_dir()  # beside the SDK, where install_target_manager looks
    assert not (destination / 'PSVITA').exists()
    assert setup.settle_sdk(destination, destination / 'sdk') == destination / 'sdk'


def test_sdk_left_where_a_name_would_clash(tmp_path):
    destination = tmp_path / 'psp2-sdk'
    sdk = destination / 'PSVITA' / 'sdk'
    sdk.mkdir(parents=True)
    (destination / 'sdk').mkdir()
    assert setup.settle_sdk(destination, sdk) == sdk


def test_one_sdk_default(kit_home, monkeypatch):
    """The builder, the native plugin's build, setup and the doctor agree on the SDK without SCE_PSP2_SDK_DIR."""
    from vitakit import common
    from vitakit.downgrade import doctor as fresh_doctor

    monkeypatch.setattr(common, 'setting', lambda name: '')
    assert common.vita_sdk() == kit_home / 'psp2-sdk' / 'sdk'
    assert common.vita_sdk().parent != Path(common.vita_sdk().anchor)
    assert fresh_doctor.VITA_SDK == fresh_doctor.VITA_SDK_FOLDER / 'sdk'
    assert fresh_doctor.VITA_SDK in fresh_doctor.sdk_candidates()
    monkeypatch.setattr(common, 'setting', lambda name: 'X:/mine' if name == 'SCE_PSP2_SDK_DIR' else '')
    assert common.vita_sdk() == Path('X:/mine')


def test_vita_only_setup_implies_vita_and_skips_editor(make_port, monkeypatch):
    """A port with [setup] targets = ["vita"] runs setup for vita without needing --vita, and never installs the
    editor."""
    root = make_port('[setup]\ntargets = ["vita"]\nmodule = "port_setup_extra"\n')
    here = root / 'tools' / 'downgrade'
    here.mkdir(parents=True, exist_ok=True)
    (here / 'port_setup_extra.py').write_text(
        'DOWNLOADS = {"extra": ("https://example.invalid/extra.zip", "0" * 64)}\n'
        'called = []\n'
        'def steps(s):\n'
        '    called.append(s.args.vita)\n',
        encoding='utf-8',
    )
    import sys

    try:
        assert 'extra' in setup.port_downloads()
        called = []
        for method in (
            'python',
            'unity',
            'unity_files',
            'vc_runtime',
            'assetripper',
            'dotnet',
            'cecil',
            'game',
            'vita_sdk',
            'unigate',
            'cache_server',
            'license',
        ):
            monkeypatch.setattr(setup.Setup, method, lambda self, *a, _m=method: called.append((_m, a)))
        setup.main(['--dry-run'])
        names = [name for name, _ in called]
        assert 'unity_files' in names
        assert 'vita_sdk' in names
        assert 'unity' not in names
        assert 'unigate' not in names
        assert sys.modules['port_setup_extra'].called == [True]
    finally:
        sys.modules.pop('port_setup_extra', None)


def test_build_vita_windows_forwards_windows_and_installs_editor(make_port, monkeypatch, capsys):
    """build.py --vita --windows forwards --windows to setup.py, and setup.py installs the editor for Windows alongside
    the builder's PS Vita files."""
    from vitakit import build

    make_port()
    build.main(['--vita', '--windows', '--dry-run'])
    out = capsys.readouterr().out
    setup_line = next(line for line in out.splitlines() if line.startswith('setup:'))
    assert '--vita' in setup_line
    assert '--windows' in setup_line

    called = []
    for method in (
        'python',
        'unity',
        'unity_files',
        'vc_runtime',
        'assetripper',
        'dotnet',
        'cecil',
        'game',
        'vita_sdk',
        'unigate',
        'cache_server',
        'license',
    ):
        monkeypatch.setattr(setup.Setup, method, lambda self, *a, _m=method: called.append((_m, a)))
    setup.main(['--vita', '--windows', '--dry-run'])
    assert ('unity', ('editor',)) in called
    assert ('unity_files', ()) in called
    assert ('vita_sdk', ()) in called
    assert ('unigate', ()) in called
    assert ('license', ('windows',)) in called


def test_verify_assetripper_rejects_missing_version_info(tmp_path, monkeypatch):
    """A corrupt or non-PE AssetRipper.GUI.Free.exe has no version resource and must be rejected by adopt."""
    assert setup.verify_assetripper(tmp_path) == f'no {setup.ASSETRIPPER.name}'
    exe = tmp_path / setup.ASSETRIPPER.name
    exe.write_bytes(b'not a valid PE executable')
    assert setup.verify_assetripper(tmp_path) != ''

    monkeypatch.setattr(doctor, 'file_version', lambda _path: (1, 9, 0, 0))
    assert 'not 2.0.0' in setup.verify_assetripper(tmp_path)

    monkeypatch.setattr(doctor, 'file_version', lambda _path: (2, 0, 0, 0))
    assert setup.verify_assetripper(tmp_path) == ''


def test_setup_assetripper_skips_stock_when_port_names_custom(make_port, kit_home, monkeypatch):
    stock = kit_home / f'assetripper-{setup.ASSETRIPPER_VERSION}' / 'AssetRipper.GUI.Free.exe'
    stock.parent.mkdir(parents=True)
    stock.write_bytes(b'stock')
    monkeypatch.setattr(setup, 'ASSETRIPPER', stock)

    root = make_port('[paths]\nassetripper = "tools/external/ar-patched/AssetRipper.GUI.Free.exe"\n')
    custom = root / 'tools' / 'external' / 'ar-patched' / 'AssetRipper.GUI.Free.exe'
    messages = []
    installer = setup.Setup(SimpleNamespace(dry_run=False))
    monkeypatch.setattr(installer, 'say', lambda step, msg: messages.append((step, msg)))
    monkeypatch.setattr(setup, 'download', lambda *a, **kw: pytest.fail('must not download stock AssetRipper'))

    installer.assetripper()
    assert len(messages) == 1
    assert 'skipped stock' in messages[0][1]
    assert 'already installed' not in messages[0][1]
    assert str(custom) in messages[0][1]

    custom.parent.mkdir(parents=True)
    custom.write_bytes(b'patched')
    messages.clear()
    installer.assetripper()
    assert messages == [('assetripper', f'using port AssetRipper ({custom})')]
