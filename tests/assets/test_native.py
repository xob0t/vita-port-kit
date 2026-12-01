"""The native helpers' build script (src/vitakit/assets/native/clock/build.py), without the PS Vita SDK: where it looks
for its tools, what it writes where, and the sources and bootstrap it would compile."""

from pathlib import Path

import pytest

from vitakit import assets, home

NAMES = assets.Names('Demo', 'Recovered.Demo')


@pytest.fixture(scope='module')
def build():
    return assets.module('native/clock/build.py')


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


def test_unity_data_override(build, tmp_path):
    assert build.unity_data('2018.2.19f1', str(tmp_path)) == tmp_path
    assert build.unity_data('2018.2.19f1', None, {'VITAKIT_UNITY_DATA': str(tmp_path)}) == tmp_path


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
