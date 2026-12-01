"""The native helpers' build scripts (native/clock/build.py, native/trophy/build.py), without requiring the PS Vita SDK
(plus an optional SDK build and psp2bin export check when the SDK and Unity PSP2 module are installed)."""

import subprocess
from pathlib import Path

import pytest

from vitakit import assets, common, home

NAMES = assets.Names('Demo', 'Recovered.Demo')


@pytest.fixture(scope='module')
def build():
    return assets.module('native/clock/build.py')


@pytest.fixture(scope='module')
def trophy_build():
    return assets.module('native/trophy/build.py')


def test_sdk_from_environment_then_registry_then_home(build, monkeypatch):
    from vitakit import common

    assert build.sdk_dir('X:/given') == Path('X:/given')
    stored = {}
    monkeypatch.setattr(common, 'registry_env', lambda name, scope: stored.get((name, scope)))
    monkeypatch.setenv('SCE_PSP2_SDK_DIR', 'X:/env')
    stored[('SCE_PSP2_SDK_DIR', 'user')] = 'X:/reg'
    assert build.sdk_dir() == Path('X:/env')
    monkeypatch.delenv('SCE_PSP2_SDK_DIR')
    assert build.sdk_dir() == Path('X:/reg')
    stored.clear()
    fallback = build.sdk_dir()
    assert fallback == home.HOME / 'psp2-sdk' / 'sdk'
    assert fallback.parent != Path(fallback.anchor)  # never a drive's root


def test_output_goes_to_the_port_never_the_package(build, tmp_path):
    assert build.out_dir(str(tmp_path / 'x'), {}) == tmp_path / 'x'
    assert build.out_dir(None, {'VITAKIT_NATIVE_OUT': str(tmp_path / 'y')}) == tmp_path / 'y'
    with pytest.raises(build.BuildError):
        build.out_dir(str(assets.ROOT / 'native' / 'clock' / 'out'), {})


def test_unity_data_override(build, trophy_build, tmp_path, monkeypatch):
    assert build.unity_data('2018.2.19f1', str(tmp_path)) == tmp_path
    assert build.unity_data('2018.2.19f1', None, {'VITAKIT_UNITY_DATA': str(tmp_path)}) == tmp_path

    editors = tmp_path / 'editors'
    kit_home = tmp_path / 'kit-home'
    monkeypatch.setattr(home, 'EDITORS', editors)
    monkeypatch.setattr(home, 'HOME', kit_home)
    monkeypatch.setenv('VITA_PORT_KIT_HOME', str(kit_home))

    version = '2018.2.19f1'
    weak_rel = Path('PlaybackEngines') / 'PSP2Player' / 'Data' / 'Modules' / 'Il2CppAssemblies_stub_weak.a'
    installed = editors / version / 'Editor' / 'Data'
    extracted = kit_home / f'unity-{version}' / 'Editor' / 'Data'
    installed.mkdir(parents=True)
    (extracted / weak_rel).parent.mkdir(parents=True)
    (extracted / weak_rel).write_bytes(b'stub')

    # Installed editor exists without PSP2 module; extracted files in kit home have it -> must pick extracted.
    for mod in (build, trophy_build):
        assert mod.unity_data(version, None, {}) == extracted

    # Both have the PSP2 stub -> extracted (HOME/unity-<version>) comes first, matching common.editor_data and paths.
    (installed / weak_rel).parent.mkdir(parents=True)
    (installed / weak_rel).write_bytes(b'stub')
    for mod in (build, trophy_build):
        assert mod.unity_data(version, None, {}) == extracted

    # Only installed has the PSP2 stub (extracted dir exists without it) -> must pick installed.
    (extracted / weak_rel).unlink()
    for mod in (build, trophy_build):
        assert mod.unity_data(version, None, {}) == installed


def test_sources_render_with_the_port_names(build):
    texts = build.rendered_sources(NAMES)
    assert set(texts) == {'clock.c', 'threads.c'}
    assert 'SCE_MODULE_INFO(DemoClock,' in texts['clock.c']
    assert 'Kit' not in texts['clock.c'].replace('KitExit', '')  # every placeholder replaced
    assert 'PRX_EXPORT int DemoExit(' in texts['clock.c']
    assert 'PRX_EXPORT int DemoThreadQuery(' in texts['threads.c']


def test_bridge_registers_every_export(build):
    texts = build.rendered_sources(NAMES)
    bridge = build.bridge_source(NAMES, texts)
    exports = [name for text in texts.values() for name in build.EXPORT.findall(text)]
    assert 'SCE_MODULE_INFO(DemoClock_b,' in bridge
    assert 'RegisterModule("DemoClock",' in bridge
    assert len(exports) == len(set(exports)) > 10
    for name in exports:
        assert f'{{ "{name}", &{name} }},' in bridge
    # The C# side's [DllImport("DemoClock")] functions are all exported.
    for name in ('DemoClockSetArm', 'DemoClockGetArm', 'DemoClockSetGpu', 'DemoClockGetGpu', 'DemoClockGetBus',
                 'DemoClockSetXbar', 'DemoClockGetXbar', 'DemoExit', 'DemoThreadSelf', 'DemoWatchStart'):  # fmt: skip
        assert name in exports


def test_clock_alone(build):
    texts = build.rendered_sources(NAMES, ['clock.c'])
    assert list(texts) == ['clock.c']
    assert build.outputs(NAMES) == ['DemoClock.suprx', 'DemoClock.suprx.b.suprx']


def test_every_import_name_has_a_stub_to_copy(build):
    for name in build.FUNCTIONS:
        assert len(name) in build.BASES


def test_trophy_output_and_rendering(trophy_build, tmp_path):
    assert trophy_build.out_dir(str(tmp_path / 'x'), {}) == tmp_path / 'x'
    assert trophy_build.out_dir(None, {'VITAKIT_NATIVE_OUT': str(tmp_path / 'y')}) == tmp_path / 'y'
    with pytest.raises(trophy_build.BuildError):
        trophy_build.out_dir(str(assets.ROOT / 'native' / 'trophy' / 'out'), {})

    assert trophy_build.outputs(NAMES) == ['DemoTrophy.suprx', 'DemoTrophy.suprx.b.suprx']
    texts = trophy_build.rendered_sources(NAMES)
    assert list(texts) == ['trophy.c']
    src = texts['trophy.c']
    assert 'SCE_MODULE_INFO(DemoTrophy,' in src
    assert 'KitTrophy' not in src

    # Native teardown synchronization & safe dialog/handle shutdown invariants.
    assert 'SceKernelLwMutexWork' in src
    assert 'sceKernelCreateLwMutex' in src
    assert 'sceNpTrophyAbortHandle' in src
    reset_body = src.split('static int reset_state_locked(void)', 1)[1].split('\n}\n', 1)[0]
    assert reset_body.index('s_ready = 0;') < reset_body.index('sceNpTrophyAbortHandle')
    assert reset_body.index('sceNpTrophyAbortHandle') < reset_body.index('sceNpTrophyDestroyContext')
    assert reset_body.index('SCE_COMMON_DIALOG_STATUS_FINISHED') < reset_body.index('sceNpTrophySetupDialogTerm')
    assert reset_body.index('sceNpTrophySetupDialogTerm') < reset_body.index('sceNpTrophyDestroyContext')

    bridge = trophy_build.bridge_source(NAMES, texts)
    exports = trophy_build.EXPORT.findall(src)
    expected = [
        'DemoTrophyInit',
        'DemoTrophyPollSetup',
        'DemoTrophyUnlockedMask',
        'DemoTrophyUnlock',
        'DemoTrophyTerm',
    ]
    assert exports == expected
    assert 'SCE_MODULE_INFO(DemoTrophy_b,' in bridge
    assert 'RegisterModule("DemoTrophy",' in bridge
    for name in expected:
        assert f'{{ "{name}", &{name} }},' in bridge


def test_trophy_sdk_build_and_exports(trophy_build, tmp_path):
    sdk = common.vita_sdk()
    psp2snc = sdk / 'host_tools' / 'build' / 'bin' / 'psp2snc.exe'
    psp2bin = sdk / 'host_tools' / 'build' / 'bin' / 'psp2bin.exe'
    unity = trophy_build.unity_data(trophy_build.TARGET_UNITY)
    weak = unity / 'PlaybackEngines' / 'PSP2Player' / 'Data' / 'Modules' / 'Il2CppAssemblies_stub_weak.a'
    if not psp2snc.is_file() or not psp2bin.is_file():
        pytest.skip('PS Vita SDK not installed')
    if not weak.is_file():
        pytest.skip('Unity 2018.2 PSP2Player Il2CppAssemblies_stub_weak.a not installed')

    out = trophy_build.build(NAMES, out=tmp_path / 'trophy', sdk=sdk, unity=unity, force=True)
    suprx = out / 'DemoTrophy.suprx'
    bootstrap = out / 'DemoTrophy.suprx.b.suprx'
    assert suprx.is_file() and bootstrap.is_file()

    summary = subprocess.run([str(psp2bin), '-ms', str(suprx)], capture_output=True, text=True, check=True).stdout
    assert 'Name:                   DemoTrophy' in summary
    assert 'Exports:                5 (5 functions)' in summary
    for export in (
        'DemoTrophyInit',
        'DemoTrophyPollSetup',
        'DemoTrophyUnlockedMask',
        'DemoTrophyUnlock',
        'DemoTrophyTerm',
    ):
        assert export in summary
    for imp in (
        'sceNpTrophyAbortHandle',
        'sceKernelCreateLwMutex',
        'sceKernelLockLwMutex',
        'sceKernelUnlockLwMutex',
        'sceKernelDeleteLwMutex',
        'sceKernelDelayThread',
    ):
        assert imp in summary

    boot_summary = subprocess.run(
        [str(psp2bin), '-ms', str(bootstrap)], capture_output=True, text=True, check=True
    ).stdout
    assert 'Name:                   DemoTrophy_b' in boot_summary
    assert 'RegisterModule' in boot_summary
