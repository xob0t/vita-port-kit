"""Build the <Prefix>Trophy native plugin for the PS Vita (trophy.c): <Prefix>Trophy.suprx and its
bootstrap module (<Prefix>Trophy.suprx.b.suprx), with the official SDK's psp2snc.

The sources are the kit's, rendered with the port's names (vitakit.assets.render: KitTrophy -> ExampleTrophy) into
<out>/src and compiled from there, so the module's bytes don't depend on where the kit or the port is checked out.

Where things are:
    the SDK         --sdk, else SCE_PSP2_SDK_DIR (the process's, else the user's or the machine's as stored in the
                    registry), else <vitakit home>/psp2-sdk/sdk (vitakit.common.vita_sdk)
    Unity's data    --unity-data, else VITAKIT_UNITY_DATA, else <vitakit home>/unity-<version> or vitakit.home.EDITORS
                    (preferring the candidate that has PSP2Player's Il2CppAssemblies_stub_weak.a)
    the output      --out, else VITAKIT_NATIVE_OUT, else <port>/work/native/trophy (junctions resolved)
    the names       --prefix (e.g. Example), else the port's port.toml [assets] (vitakit.assets.Names.of)

    python <this file> [--prefix Example] [--out <folder>] [--force]

or, from Python: build(names, out=...) -> the output folder; outputs(names) -> the two files to copy.
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from vitakit import assets, common, home
from vitakit import port as ports

HERE = Path(__file__).resolve().parent
SOURCES = ('trophy.c',)
TARGET_UNITY = '2018.2.19f1'
EXPORT = re.compile(r'^PRX_EXPORT int (\w+)\(', re.MULTILINE)

# NP and NP_TROPHY are loaded dynamically via sceSysmoduleLoadModule inside KitTrophyInit, so their imports are weak.
SDK_LIBS = (
    'libSceNpTrophy_stub_weak.a',
    'libSceNpManager_stub_weak.a',
    'libSceCommonDialog_stub.a',
    'libSceSysmodule_stub.a',
    'libSceKernel_stub.a',
)

BRIDGE = r"""#include <stddef.h>
#include <kernel.h>
#include <moduleinfo.h>
SCE_MODULE_INFO({module}_b, SCE_MODULE_ATTR_NONE, 1, 1);
{declarations}
typedef int (*EXTERNFUNCTION)();
static struct FunctionMap {{ const char* name; EXTERNFUNCTION address; }} s_FunctionNames[] = {{
{entries}
}};
extern "C" __declspec(dllimport) void RegisterModule(const char* module_name, void* exports,
  size_t exports_count, SceSize size, void* arg);
extern "C" int module_start(SceSize sz, const void* arg) {{
  RegisterModule("{module}", s_FunctionNames, sizeof(s_FunctionNames) / sizeof(s_FunctionNames[0]),
    sz, (void*)arg);
  return SCE_KERNEL_START_SUCCESS;
}}
"""


class BuildError(RuntimeError):
    pass


def module_name(names):
    """The plugin's module name, which [DllImport("<name>")] names: <prefix>Trophy."""
    return f'{names.prefix}Trophy'


def outputs(names):
    """The files the player needs in Media/Plugins."""
    module = module_name(names)
    return [f'{module}.suprx', f'{module}.suprx.b.suprx']


def sdk_dir(explicit=None):
    """The PS Vita SDK's folder (its host_tools and target): --sdk, else vitakit.common.vita_sdk()."""
    return Path(explicit) if explicit else common.vita_sdk()


WEAK_STUB = Path('PlaybackEngines') / 'PSP2Player' / 'Data' / 'Modules' / 'Il2CppAssemblies_stub_weak.a'


def unity_data(version, explicit=None, environ=None):
    """Unity's Editor/Data folder for this version: see the module's doc."""
    environ = os.environ if environ is None else environ
    if value := explicit or environ.get('VITAKIT_UNITY_DATA'):
        return Path(value)
    candidates = [home.tool(f'unity-{version}') / 'Editor' / 'Data', home.EDITORS / version / 'Editor' / 'Data']
    return next(
        (c for c in candidates if (c / WEAK_STUB).is_file()),
        next((c for c in candidates if c.is_dir()), candidates[0]),
    )


def out_dir(explicit=None, environ=None, port=None):
    """The output folder: see the module's doc. Never inside the kit's package."""
    environ = os.environ if environ is None else environ
    if value := explicit or environ.get('VITAKIT_NATIVE_OUT'):
        folder = Path(value)
    else:
        port = port or ports.current()
        folder = Path(os.path.realpath(port.work)) / 'native' / 'trophy'
    if Path(os.path.realpath(folder)).is_relative_to(Path(os.path.realpath(assets.ROOT))):
        raise BuildError(f"{folder} is inside the kit; the plugin is built into the port's work folder")
    return folder


def rendered_sources(names, sources=SOURCES):
    """{file name: text}: the kit's sources with the port's names."""
    return {name: assets.render((HERE / name).read_text(encoding='utf-8'), names) for name in sources}


def bridge_source(names, texts):
    """BRIDGE for every PRX_EXPORT function of the sources."""
    exports = [name for text in texts.values() for name in EXPORT.findall(text)]
    return BRIDGE.format(
        module=module_name(names),
        declarations='\n'.join(f'extern "C" int {name}();' for name in exports),
        entries='\n'.join(f'  {{ "{name}", &{name} }},' for name in exports),
    )


def _run(*command, cwd):
    result = subprocess.run([str(c) for c in command], cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode:
        raise BuildError(f'{Path(command[0]).name} failed ({result.returncode}):\n{result.stdout}{result.stderr}')
    return result.stdout


def build(names=None, *, out=None, sdk=None, unity=None, sources=SOURCES, force=False, port=None):
    """Builds the plugin (unless up to date) and returns the output folder holding outputs(names)."""
    if names is None or (out is None and not os.environ.get('VITAKIT_NATIVE_OUT')):
        port = port or ports.current()
    names = names or assets.Names.of(port)
    out = out_dir(out, port=port)
    sdk = sdk_dir(sdk)
    bin_dir = sdk / 'host_tools' / 'build' / 'bin'
    if not (bin_dir / 'psp2snc.exe').exists():
        raise BuildError(f'No psp2snc in {bin_dir}; set SCE_PSP2_SDK_DIR')
    data = Path(unity) if unity else unity_data(port.target_unity if port else TARGET_UNITY)
    modules = data / 'PlaybackEngines' / 'PSP2Player' / 'Data' / 'Modules'
    weak = modules / 'Il2CppAssemblies_stub_weak.a'
    if not weak.is_file():
        raise BuildError(f'No {weak}: is the PS Vita build module installed? (--unity-data, VITAKIT_UNITY_DATA)')
    texts = rendered_sources(names, sources)
    module = module_name(names)
    digest = hashlib.sha256(module.encode() + bytes(1))
    for name, text in texts.items():
        digest.update(f'{name} '.encode() + hashlib.sha256(text.encode()).digest())
    for path in [Path(__file__), bin_dir / 'psp2snc.exe', weak]:
        label = path.name if path.parent == HERE else path
        digest.update(f'{label} {path.stat().st_size} '.encode() + hashlib.sha256(path.read_bytes()).digest())
    stamp = out / 'build.stamp'
    made = [out / name for name in outputs(names)]
    if not force and stamp.exists() and stamp.read_text() == digest.hexdigest() and all(p.exists() for p in made):
        print(f'{made[0]}: up to date')
        return out
    stamp.unlink(missing_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    src = out / 'src'
    shutil.rmtree(src, ignore_errors=True)
    src.mkdir()
    objects = []
    for name, text in texts.items():
        (src / name).write_text(text, encoding='utf-8', newline='\n')
        obj = out / Path(name).with_suffix('.o').name
        _run(bin_dir / 'psp2snc.exe', '-O2', '-Xmserrors', '-c', src / name, '-o', obj, cwd=out)
        objects.append(obj)
    stubs = out / 'stubs'
    shutil.rmtree(stubs, ignore_errors=True)
    stubs.mkdir()
    libs = [sdk / 'target' / 'lib' / lib for lib in SDK_LIBS]
    _run(
        bin_dir / 'psp2snc.exe',
        '-Wl,--oformat=prx',
        f'-Wl,--prx-stub-output-dir={stubs}',
        *objects,
        *libs,
        f'-Wl,-Map={out / f"{module}.map"}',
        '-o',
        made[0],
        cwd=out,
    )
    plugin_stub = stubs / f'{module}_stub.a'
    bridge = out / 'bridge.cpp'
    bridge.write_text(bridge_source(names, texts), encoding='utf-8')
    _run(bin_dir / 'psp2snc.exe', '-O2', '-Xmserrors', '-c', bridge, '-o', out / 'bridge.o', cwd=out)
    _run(
        bin_dir / 'psp2snc.exe',
        '-Wl,--oformat=prx',
        '-Wl,--disable-warning=0431',
        out / 'bridge.o',
        plugin_stub,
        weak,
        '-o',
        made[1],
        cwd=out,
    )
    stamp.write_text(digest.hexdigest())
    print(f'{made[0]}; stubs: {", ".join(sorted(p.name for p in stubs.iterdir()))}')
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--prefix', help="the port's prefix (Example: ExampleTrophy); default: port.toml [assets]")
    parser.add_argument('--out', help='the output folder (default: <port>/work/native/trophy)')
    parser.add_argument('--sdk', help='the PS Vita SDK folder (default: SCE_PSP2_SDK_DIR)')
    parser.add_argument('--unity-data', help="Unity 2018.2's Editor/Data folder")
    parser.add_argument('--force', action='store_true', help='build even when the output is up to date')
    args = parser.parse_args(argv)
    port = None
    if args.prefix:
        names = assets.Names(args.prefix, 'Recovered.KitGame')
    else:
        port = ports.current()
        names = assets.Names.of(port)
    try:
        build(names, out=args.out, sdk=args.sdk, unity=args.unity_data, force=args.force, port=port)
    except (BuildError, ports.PortNotFound) as error:
        sys.exit(str(error))


if __name__ == '__main__':
    main()
