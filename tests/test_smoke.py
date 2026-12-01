"""Every module of the kit imports, and the port-reading entry points of each area work, in a fresh interpreter run
from a port folder in %TEMP% with a port.toml that has every table (the three areas were written apart: this catches a
name one imports from another that doesn't exist). Synthetic port.toml profiles verify table schemas across modes."""

import os
import re
import subprocess
import sys
import tomllib

import pytest

from vitakit import assets, port
from vitakit.builder import options

SAMPLE = """
[game]
name = "Example"
slug = "example"
exe = "Example.exe"
steam_folder = "Example"
steam_app_id = "123450"
gog_folder = "Example"
env_prefix = "EXAMPLE"
source_unity = "2019.4.13f1"

[target]
unity = "2018.2.19f1"

[assets]
prefix = "Example"
game_assembly = "Recovered.Example"

[builder]
content_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"
app_version = "01.23"
hooks = "tools/builder/port_hooks.py"

[downgrade]
desktop = "example-runs"
uscsandbox_patches = ["swizzle", "staterefs", "tiers"]

[vita]
title_id = "EXMP00001"
saves_folder = "Example"

[setup]
vita = "builder"

[paths]
longest = { vita = 137 }

[doctor]
gog_id = "1234567890"

[doctor.game_code]
"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" = "Steam build 1"

[livearea.sources]
"library.jpg" = ["library_600x900_2x.jpg", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"]

[livearea.images]
"icon0.png" = { source = "library.jpg", crop = [225, 240, 355, 370] }
"""

HOOKS = """
from vitakit.builder import hooks, shader_object

calls = []
hooks.register('finish', calls.append)
shader_object.SHORTHANDS['multi_compile_test_port'] = [['TEST_KW']]
"""

SMOKE = r"""
import importlib, pkgutil, sys, traceback

import vitakit

failed = []
names = sorted(m.name for m in pkgutil.walk_packages(vitakit.__path__, 'vitakit.'))
for name in names:
    try:
        importlib.import_module(name)
    except BaseException:
        failed.append(name + ': ' + traceback.format_exc(limit=3))

def check(what, function):
    try:
        function()
    except BaseException:
        failed.append(what + ': ' + traceback.format_exc(limit=4))

from vitakit import assets, common, port, version
from vitakit.builder import editor_settings, hooks, options, paths
from vitakit.downgrade import doctor, livearea, lock, pipeline, run_player, vita
from vitakit.downgrade.rules import shaders

p = port.current()
check('native clock build', lambda: assets.module('native/clock/build.py').outputs(assets.Names.of(p)))
check('common names', lambda: [common.ROOT, common.WORK, common.HERE, common.DEFAULT_GAME, common.MAX_ROOT,
                               common.vita_sdk(), common.rewritten_folder('2018.2.19f1', 'vita')])
check('builder', lambda: (options.current()['content_id'], paths.SDK == common.vita_sdk(),
                          hooks.get('finish') is not None, editor_settings.build_script()['psp2AppVersion'] == '01.23'))
check('pipeline', lambda: (pipeline.Pipeline().compat_name == 'ExampleCompat', pipeline.Pipeline().editor_scripts(),
                           pipeline.Pipeline().non_code_inputs(), pipeline.source('compat/Diag.cs'),
                           pipeline.Pipeline().app_version() == '01.23'))
check('shaders', lambda: shaders.patch_files())
check('doctor', lambda: doctor.doctor_table()['gog_id'])
check('livearea', lambda: livearea.table()['images'])
check('vita', lambda: vita.console()['saves'])
check('lock', lambda: lock.BUILD_LOCKS)
check('run_player', lambda: assets.path('mute_players.ps1'))
check('version', lambda: version.of_port(p).version == '01.23')
print(len(names), 'modules')
print('\n'.join(failed))
sys.exit(1 if failed else 0)
"""


def test_every_module_imports_in_a_port(tmp_path):
    root = tmp_path / 'port'
    (root / 'tools' / 'builder').mkdir(parents=True)
    (root / 'port.toml').write_text(SAMPLE, encoding='utf-8')
    (root / 'tools' / 'builder' / 'port_hooks.py').write_text(HOOKS, encoding='utf-8')
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith('EXAMPLE_')},
        'VITAKIT_PORT_ROOT': str(root),
        'VITA_PORT_KIT_HOME': str(tmp_path / 'home'),
        'PYTHONDONTWRITEBYTECODE': '1',
    }
    result = subprocess.run(
        [sys.executable, '-c', SMOKE], cwd=root, env=env, capture_output=True, text=True, timeout=600, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert int(re.search(r'^(\d+) modules$', result.stdout, re.M)[1]) >= 90


def test_hooks_extending_shader_object_do_not_circular_import(tmp_path):
    """Importing shader_object before paths must not crash when port_hooks updates shader_object.SHORTHANDS."""
    root = tmp_path / 'port'
    (root / 'tools' / 'builder').mkdir(parents=True)
    (root / 'port.toml').write_text(SAMPLE, encoding='utf-8')
    (root / 'tools' / 'builder' / 'port_hooks.py').write_text(HOOKS, encoding='utf-8')
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith('EXAMPLE_')},
        'VITAKIT_PORT_ROOT': str(root),
        'VITA_PORT_KIT_HOME': str(tmp_path / 'home'),
        'PYTHONDONTWRITEBYTECODE': '1',
    }
    code = (
        'from vitakit.builder import shader_object; '
        "assert shader_object.directive_sets('multi_compile_test_port', []) == [['TEST_KW']]"
    )
    result = subprocess.run(
        [sys.executable, '-c', code], cwd=root, env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


# The keys the kit reads from each table (docs/downgrade.md, docs/builder.md, docs/assets.md).
KNOWN = {
    'assets': {'prefix', 'game_assembly', 'flag', 'env'},
    'builder': set(options.DEFAULTS),
    'downgrade': {
        'compat_name',
        'compat_guid',
        'player_exe',
        'scenes_option',
        'assemblies_suffix',
        'vita_data_switch',
        'desktop',
        'uscsandbox_patches',
        'patcher_usse',
    },
    'vita': {'title_id', 'data_folder', 'saves_folder', 'test_saves', 'shot_style', 'shot_flags', 'host_fallbacks'},
    'setup': {'vita', 'targets', 'vgmstream', 'command', 'module'},
    'paths': {'longest', 'long_paths_off'},
    'doctor': {
        'gog_id',
        'game_code_file',
        'first_build_gb',
        'rebuild_gb',
        'rip_gb',
        'python_modules',
        'extra_python_modules',
        'module',
        'game_code',
    },
    'livearea': {'module', 'sources', 'images'},
}

PORT_PROFILES = {
    'builder-full': SAMPLE,
    'editor-mode': """
[game]
name = "Editor Game"
slug = "edgame"
exe = "EditorGame.exe"
steam_folder = "Editor Game"
steam_app_id = "234560"
env_prefix = "EDGAME"
source_unity = "2020.3.48f1"

[target]
unity = "2018.2.19f1"

[assets]
prefix = "EdGame"
game_assembly = "Recovered.EditorGame"
flag = "edgame"

[downgrade]
assemblies_suffix = false
patcher_usse = false

[vita]
title_id = "EDGM00001"
saves_folder = "EditorGame"
shot_style = "prefix"

[setup]
vita = "editor"

[doctor]
extra_python_modules = { av = "PyAV" }
""",
    'vita-only-vgmstream': """
[game]
name = "Audio Game"
slug = "aud"
exe = "AudioGame.exe"
steam_folder = "Audio Game"
steam_app_id = "345670"
env_prefix = "AUD"
source_unity = "2022.3.20f1"

[target]
unity = "2018.2.19f1"

[assets]
prefix = "Aud"
game_assembly = "Recovered.AudioGame"

[builder]
content_id = "IV0000-AUDG00001_00-AUDIOGAMEVITA000"
shared_work = true
texture_resize = true
dxt1_punch_alpha = true
code_module_beside_data = true

[vita]
title_id = "AUDG00001"
data_folder = "AudioGame"
saves_folder = "AudioGame"
test_saves = true
host_fallbacks = ["ALT_VITA_HOST"]

[setup]
vita = "builder"
targets = ["vita"]
vgmstream = true
""",
}


@pytest.mark.parametrize('name', sorted(PORT_PROFILES))
def test_port_profiles(name, tmp_path, monkeypatch):
    text = PORT_PROFILES[name]
    data = tomllib.loads(text)
    for table, keys in data.items():
        if table in KNOWN:
            assert not set(keys) - KNOWN[table], f'{name} [{table}]: {set(keys) - KNOWN[table]}'
    (tmp_path / 'port.toml').write_text(text, encoding='utf-8')
    loaded = port.load(tmp_path)
    names = assets.Names.of(loaded)
    assert names.env == loaded.game.env_prefix
    if 'builder' in data:
        values = options.load(data['builder'])
        assert values['content_id'][7:16] == data['vita']['title_id']
    monkeypatch.setenv('VITAKIT_PORT_ROOT', str(tmp_path))
    monkeypatch.setattr(port, '_port', None)
    from vitakit.downgrade.pipeline import Pipeline

    assert Pipeline().compat_name == names.compat
    port._port = None
