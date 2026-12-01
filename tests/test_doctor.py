from pathlib import Path

from vitakit.downgrade import doctor


def test_parse_sdk_version():
    assert doctor.parse_sdk_version('#define SCE_PSP2_SDK_VERSION 0x03570071') == (3, 570, 71)
    assert doctor.parse_sdk_version('nothing') is None
    assert doctor.format_sdk_version((3, 570, 71)) == '3.570.071'


def test_parse_library_folders():
    new = (
        '"libraryfolders"\n{\n "0"\n {\n  "path"  "C:\\\\Program Files (x86)\\\\Steam"\n }\n'
        ' "1"\n {\n  "path"  "D:\\\\Games"\n }\n}'
    )
    assert doctor.parse_library_folders(new) == [r'C:\Program Files (x86)\Steam', r'D:\Games']
    old = '"LibraryFolders"\n{\n\t"1"\t\t"E:\\\\SteamLibrary"\n}'
    assert doctor.parse_library_folders(old) == [r'E:\SteamLibrary']


def test_game_candidates():
    texts = {Path('A') / 'steamapps' / 'libraryfolders.vdf': '"path" "B"'}
    found = doctor.game_candidates(['A', 'A'], texts.get, 'Example')
    assert found == [Path('A/steamapps/common/Example'), Path('B/steamapps/common/Example')]


def test_signers():
    assert doctor.signer_is_unity('Valid', 'Unity Technologies ApS')
    assert doctor.signer_is_unity('Valid', 'Unity Technologies SF')
    assert doctor.signer_is_unity('Valid', 'Unity Technologies')
    assert not doctor.signer_is_unity('NotSigned', 'Unity Technologies ApS')
    assert not doctor.signer_is_unity('Valid', 'CN=Unity Technologies ApS, O=Unity Technologies ApS')
    assert not doctor.signer_is_unity('Valid', 'Someone Else')
    assert doctor.signer_is_microsoft('Valid', 'Microsoft Corporation')
    assert not doctor.signer_is_microsoft('UnknownError', 'Microsoft Corporation')
    assert not doctor.signer_is_microsoft('Valid', 'CN=x, O=Microsoft Corporation')


def test_license_log_problem():
    assert doctor.license_log_problem('No valid Unity Editor license found', 0, 'windows').startswith('No valid')
    assert doctor.license_log_problem('', 3, 'windows') == 'the editor exited with code 3'
    assert doctor.license_log_problem('fine', 0, 'vita') == 'the editor did not load its PS Vita module'
    assert doctor.license_log_problem('Register platform support module: C:/x/PSP2Player', 0, 'vita') is None


def test_find_sdk_root(tmp_path):
    sdk = tmp_path / 'PSVITA' / 'sdk'
    (sdk / doctor.SDK_TOOLS[0]).parent.mkdir(parents=True)
    (sdk / doctor.SDK_TOOLS[0]).write_bytes(b'')
    assert doctor.find_sdk_root(tmp_path) == sdk
    assert doctor.find_sdk_root(tmp_path, depth=1) is None


def test_sdk_status(tmp_path):
    for tool in doctor.SDK_TOOLS:
        (tmp_path / tool).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / tool).write_bytes(b'')
    (tmp_path / doctor.SDK_VERSION_FILE).parent.mkdir(parents=True)
    (tmp_path / doctor.SDK_VERSION_FILE).write_text('#define SCE_PSP2_SDK_VERSION 0x03550011', encoding='utf-8')
    problem, shown = doctor.sdk_status(tmp_path)
    assert shown == '3.550.011'
    assert 'Unity needs 3.570' in problem


def test_summarize():
    lines, failed = doctor.summarize(
        [
            doctor.Check('A', True, 'fine'),
            doctor.Check('B', False, 'gone', 'fix it'),
            doctor.Check('C', False, required=False),
        ]
    )
    assert failed == 1
    assert 'fix: fix it' in str(lines[2])


def test_check_home(kit_home, monkeypatch):
    (kit_home / 'unity-2018.2.19f1').mkdir()
    monkeypatch.setattr(doctor.home, 'HOME', kit_home)
    check = doctor.check_home()
    assert check.ok
    assert str(kit_home) in check.detail
    assert 'unity-2018.2.19f1' in check.detail


def test_unity_version():
    assert doctor.unity_version(b'\0' * 20 + b'5.5.1f1\0') == '5.5.1f1'
    assert doctor.unity_version(b'\0' * 20 + b'2019.4.13f1\0') == '2019.4.13f1'
    assert doctor.unity_version(b'\0' * 20 + b'6000.3.23f1\0') == '6000.3.23f1'
    assert doctor.unity_version(b'\0' * 40) is None


def test_check_game(make_port, tmp_path):
    make_port('[doctor]\n[doctor.game_code]')
    game = tmp_path / 'game'
    assert 'no Example.exe' in doctor.check_game(game).detail
    data = game / 'Example_Data'
    (data / 'Managed').mkdir(parents=True)
    (game / 'Example.exe').write_bytes(b'')
    (data / 'globalgamemanagers').write_bytes(b'\0' * 20 + b'2019.4.13f1\0')
    assert 'not a Mono build' in doctor.check_game(game).detail
    (data / 'Managed' / 'Assembly-CSharp.dll').write_bytes(b'code')
    check = doctor.check_game(game)
    assert check.ok


def test_space_needed(make_port):
    make_port('[doctor]\nfirst_build_gb = { vita = 20 }\nrip_gb = 5')
    assert doctor.space_needed(['vita']) == 20
    assert doctor.space_needed(['vita', 'windows']) == 20 + 13 - 5


def test_port_targets(make_port, monkeypatch):
    import pytest

    make_port('')
    assert doctor.port_targets() == doctor.TARGETS
    make_port('[setup]\ntargets = ["vita"]\n')
    assert doctor.port_targets() == ('vita',)
    seen = []
    monkeypatch.setattr(doctor, 'checks_for', lambda targets, *a, **kw: seen.append(targets) or [])
    assert doctor.main([]) == 0
    assert seen == [('vita',)]
    make_port('[setup]\ntargets = ["bogus"]\n')
    with pytest.raises(SystemExit, match='bogus'):
        doctor.port_targets()


def test_check_python_defaults_and_overrides(make_port):
    assert 'av' not in doctor.PYTHON_MODULES
    make_port('')
    check = doctor.check_python()
    assert check.ok
    assert 'PyAV' not in check.detail
    assert 'UnityPy' in check.detail

    make_port('[doctor]\nextra_python_modules = { nonexistent_extra_pkg_xyz = "NonexistentPkg" }\n')
    extra = doctor.check_python()
    assert not extra.ok
    assert 'NonexistentPkg' in extra.detail

    make_port('[doctor]\npython_modules = { numpy = "numpy" }\n')
    override = doctor.check_python()
    assert override.ok
    assert override.detail == 'numpy'


def test_preflight_and_stage_checks(make_port, monkeypatch, tmp_path):
    import os

    import pytest

    make_port('')
    assert doctor.target_of('vita', 'mono') == 'vita'
    assert doctor.target_of('windows', 'il2cpp') == 'il2cpp'
    assert doctor.target_of('windows', 'mono') == 'windows'

    checks = doctor.stage_checks('deploy', 'vita', 'mono', tmp_path)
    assert len(checks) == 1 and checks[0].name == 'Console address' and checks[0].required

    monkeypatch.delenv('SCE_PSP2_SDK_DIR', raising=False)
    monkeypatch.setattr(doctor, 'env', lambda name: ('X:/sdk', True) if name == 'SCE_PSP2_SDK_DIR' else (None, False))
    monkeypatch.setattr(doctor, 'stage_checks', lambda *a, **kw: [doctor.Check('ok', True)])
    doctor.preflight('rip', 'windows', 'mono', tmp_path)
    assert os.environ.get('SCE_PSP2_SDK_DIR') == 'X:/sdk'

    monkeypatch.setattr(doctor, 'stage_checks', lambda *a, **kw: [doctor.Check('Missing tool', False, 'gone', 'fix')])
    with pytest.raises(SystemExit) as exc:
        doctor.preflight('build', 'vita', 'mono', tmp_path)
    assert exc.value.code == 1


def test_check_assetripper_custom_port_path(make_port, kit_home, monkeypatch, tmp_path):
    stock = kit_home / f'assetripper-{doctor.ASSETRIPPER_VERSION}' / 'AssetRipper.GUI.Free.exe'
    stock.parent.mkdir(parents=True)
    stock.write_bytes(b'stock')
    monkeypatch.setattr(doctor, 'ASSETRIPPER', stock)

    # Default port uses the stock copy in the kit home.
    make_port('')
    default = doctor.check_assetripper()
    assert default.ok
    assert str(stock.parent) in default.detail

    # Port with [paths] assetripper checks that file, NOT the stock copy.
    root = make_port('[paths]\nassetripper = "tools/external/ar-patched/AssetRipper.GUI.Free.exe"\n')
    custom = root / 'tools' / 'external' / 'ar-patched' / 'AssetRipper.GUI.Free.exe'
    missing = doctor.check_assetripper()
    assert not missing.ok
    assert str(custom) in missing.detail
    rip_checks = doctor.stage_checks('rip', 'vita', 'mono', tmp_path)
    ar_check = next(c for c in rip_checks if 'AssetRipper' in c.name)
    assert not ar_check.ok and str(custom) in ar_check.detail

    custom.parent.mkdir(parents=True)
    custom.write_bytes(b'patched')
    present = doctor.check_assetripper()
    assert present.ok
    assert str(custom) in present.detail
