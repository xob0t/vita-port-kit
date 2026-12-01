"""Hooks: where a port puts its own code into the kit's builder.

A port names a Python file in port.toml (`[builder] hooks = "tools/builder/port_hooks.py"`); the builder runs it once,
before it builds anything, and the file registers what it provides:

    from vitakit.builder import hooks

    def finish(out):            # after the data and the code module
        ...

    hooks.register('finish', finish)

The file runs as a module of its own (not on sys.path); it may import the port's tools itself. It can also change
the builder's extension tables directly (shader_object.SHORTHANDS, animation.CUSTOM_BINDINGS, build.Build.IMPORTED,
...): it runs before any of them is read. docs/builder.md lists the hooks and the tables.

One value per name (register replaces it), or a list for the names in MANY (add appends).
"""

import importlib.util
import sys

from vitakit import port

# name -> what the builder does with it
KNOWN = {
    # finish(out): after the data and the code module, inside make.make (e.g. reproducible_player_data,
    # native_plugins, boot_config).
    'finish': 'make.make',
    # package(out): make.py --vpk.
    'package': 'make.py --vpk',
    # record(out, numbers): at the end of make.make, with {'data_files', 'data_seconds', 'code_times', 'code_seconds',
    # 'code_runs'}; record.data_files(out), if the callable has it, gives the count the code module beside the data
    # starts with when the folder has no data yet.
    'record': 'make.make',
    # a lock module: ours(name) -> bool, take(name, holder, wait, process=True) -> 0 on success, release(name, holder)
    # (the build_lock option).
    'lock': 'paths.build_lock',
    # texture_repack: a module with marked(settings), layout(asset_path, settings, (width, height)) -> a layout or
    # None (.size, .scaled, .scale, .key, .offset(sprite name)) and compose(rgba, layout) (textures.py).
    'texture_repack': 'textures.texture, textures.sprite',
    # ui_sprite_guids() -> the guids of the textures whose sprites UGUI draws, stored at one scale (textures.py,
    # texture_resize only).
    'ui_sprite_guids': 'textures.uniform_scale',
    # extra_scenes(project) -> [path or {'path': ..., 'guid': ..., 'enabled': '1'}]: scenes appended after
    # EditorBuildSettings.asset's enabled scenes (layout.build_scenes).
    'extra_scenes': 'layout.build_scenes',
    # process_scene(scene, info): transforms a loaded scene.Scene in build order before layout, preload and
    # serialization (layout.Layout, build.Build); may edit YAML docs and attach synthetic scene-local objects.
    'process_scene': 'layout.Layout, build.Build',
    # il2cpp_patch (many): objects with patch() (edits Unity's libil2cpp sources, inert without its define),
    # compiler_flags() -> str (appended to -O3) and stamp() -> str (into the code module's stamp).
    'il2cpp_patch': 'il2cpp.build',
}
MANY = {'il2cpp_patch'}

_hooks = {}
_loaded = False


def register(name, value):
    if name not in KNOWN:
        raise KeyError(f'unknown builder hook {name!r} (known: {", ".join(KNOWN)})')
    if name in MANY:
        _hooks.setdefault(name, []).append(value)
    else:
        _hooks[name] = value


add = register


def get(name, default=None):
    load()
    if name in MANY:
        return list(_hooks.get(name, []))
    return _hooks.get(name, default)


def load(path=None):
    """Run the port's hooks file (port.toml's [builder] hooks), once."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    before_hooks = {k: list(v) if k in MANY else v for k, v in _hooks.items()}
    before_module = sys.modules.get('vitakit_port_builder_hooks')
    try:
        if path is None:
            p = port.current()
            name = p.extra.get('builder', {}).get('hooks')
            if not name:
                return
            path = p.root / name
        if not path.is_file():
            raise FileNotFoundError(f'port.toml [builder] hooks: {path} does not exist')
        spec = importlib.util.spec_from_file_location('vitakit_port_builder_hooks', path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    except BaseException:
        _loaded = False
        _hooks.clear()
        _hooks.update(before_hooks)
        if before_module is None:
            sys.modules.pop('vitakit_port_builder_hooks', None)
        else:
            sys.modules['vitakit_port_builder_hooks'] = before_module
        raise


def reset():
    """Forget every hook (tests)."""
    global _loaded
    _hooks.clear()
    _loaded = False
