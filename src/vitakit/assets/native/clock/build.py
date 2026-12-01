"""Build the <Prefix>Clock native plugin for the PS Vita (clock.c, threads.c): <Prefix>Clock.suprx and its
<Prefix>Clock_stub.a, with the official SDK's psp2snc. Also the bootstrap module the editor would make from the two
(<Prefix>Clock.suprx.b.suprx): IL2CPP's [DllImport] on the PS Vita (libil2cpp/os/PSP2/dlopen.cpp) loads
app0:/Media/Plugins/<name>.suprx, then <name>.suprx.b.suprx, whose module_start registers the name and address of each
function with RegisterModule. The pipeline copies both into the player's Media/Plugins.

The sources are the kit's, rendered with the port's names (vitakit.assets.render: KitClock -> ExampleClock) into
<out>/src and compiled from there, so the module's bytes don't depend on where the kit or the port is checked out.

The SDK's libScePower_stub.a has no clock functions. Each of its function stubs is an object that names the function
and holds its NID; scePowerSetConfigurationMode's name has the same length (28) as scePowerSetArmClockFrequency and
the other 28-character clock functions, so a copy of its object with the name and NID replaced imports each of them
(the firmware's user ScePower library exports them); the 32-character crossbar ones are copies of
scePowerGetBatteryRemainCapacity's. The NIDs object (absolute _NID_ symbols) gets the same treatment, its other names
made unique per copy.

Where things are:
    the SDK         --sdk, else SCE_PSP2_SDK_DIR (the process's, else the user's or the machine's as stored in the
                    registry, for a shell opened before setup set it), else <vitakit home>/psp2-sdk/sdk
                    (vitakit.common.vita_sdk, as the builder and setup)
    Unity's data    --unity-data, else VITAKIT_UNITY_DATA, else <vitakit home>/unity-<version> or vitakit.home.EDITORS
                    (preferring the candidate that has PSP2Player's Il2CppAssemblies_stub_weak.a)
    the output      --out, else VITAKIT_NATIVE_OUT, else <port>/work/native/clock (junctions resolved)
    the names       --prefix (e.g. Example), else the port's port.toml [assets] (vitakit.assets.Names.of)

    python <this file> [--prefix Example] [--out <folder>] [--sources clock.c [threads.c]] [--force]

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
SOURCES = ('clock.c', 'threads.c')
# The editor whose PS Vita module the bootstrap links against, without a port to say (port.toml's [target] unity).
TARGET_UNITY = '2018.2.19f1'
# The functions the plugin exports: what the sources declare PRX_EXPORT.
EXPORT = re.compile(r'^PRX_EXPORT int (\w+)\(', re.MULTILINE)

# The SDK stub each new one is copied from, by name length.
BASES = {
    28: (b'scePowerSetConfigurationMode', 0x3CE187B6),
    32: (b'scePowerGetBatteryRemainCapacity', 0x94F5A53F),
}
# The functions to import, by NID (vitasdk's db, vita-headers db/360/ScePower.yml, user library ScePower;
# the bus and crossbar ones checked against wiki.henkaku.xyz's ScePower page): name lengths must be in BASES.
FUNCTIONS = {
    b'scePowerSetArmClockFrequency': 0x74DB5AE5,
    b'scePowerGetArmClockFrequency': 0xABC6F88F,
    b'scePowerSetGpuClockFrequency': 0x717DB06C,
    b'scePowerGetGpuClockFrequency': 0x1B04A1D6,
    b'scePowerGetBusClockFrequency': 0x478FE6F5,
    b'scePowerSetGpuXbarClockFrequency': 0xA7739DBE,
    b'scePowerGetGpuXbarClockFrequency': 0x0A750DEE,
}

# The editor's bootstrap source for a plugin (UnityEditor.PSP2.Extensions), for the module's exports.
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
    """The plugin's module name, which [DllImport("<name>")] names: <prefix>Clock."""
    return f'{names.prefix}Clock'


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
        # Junctions resolved: a worktree's or a build snapshot's work/ may be the main checkout's.
        folder = Path(os.path.realpath(port.work)) / 'native' / 'clock'
    if Path(os.path.realpath(folder)).is_relative_to(Path(os.path.realpath(assets.ROOT))):
        raise BuildError(f"{folder} is inside the kit; the plugin is built into the port's work folder")
    return folder


def rendered_sources(names, sources=SOURCES):
    """{file name: text}: the kit's sources with the port's names."""
    return {name: assets.render((HERE / name).read_text(encoding='utf-8'), names) for name in sources}


def bridge_source(names, texts):
    """BRIDGE for every PRX_EXPORT function of the sources: one missing from it would fail only on the
    console, as EntryPointNotFound at its first call."""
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


def patch(data: bytes, name: bytes, nid: int, mangle: bytes | None = None) -> bytes:
    base_name, base_nid = BASES[len(name)]
    old, new = base_nid.to_bytes(4, 'little'), nid.to_bytes(4, 'little')
    if data.count(old) < 1 or base_name not in data:
        raise BuildError('libScePower_stub.a is not the one this script knows')
    data = data.replace(base_name, name).replace(old, new)
    if mangle:
        # Every other _NID_ symbol of the NIDs object gets a name no other copy defines.
        data = data.replace(b'_NID_', mangle).replace(mangle + name, b'_NID_' + name)
    return data


def stub_library(sdk: Path, folder: Path, names) -> Path:
    bin_dir = sdk / 'host_tools' / 'build' / 'bin'
    stub = sdk / 'target' / 'lib' / 'libScePower_stub.a'
    extract = folder / 'power'
    shutil.rmtree(extract, ignore_errors=True)
    extract.mkdir(parents=True)
    _run(bin_dir / 'psp2snarl.exe', 'x', stub, cwd=extract)
    head = extract / '_ScePower-0001_head.o'
    nids = (extract / '_ScePower-0001_NIDS.o').read_bytes()
    functions = {n: (extract / f'_ScePower-0001_F00_{nid:08x}.o').read_bytes() for n, (_, nid) in BASES.items()}
    members = [head]
    for index, (name, nid) in enumerate(FUNCTIONS.items()):
        f = extract / f'_ScePower-0001_F00_{nid:08x}.o'  # psp2ld wants this name
        f.write_bytes(patch(functions[len(name)], name, nid))
        n = extract / f'_ScePower-0001_NIDS_{index}.o'
        n.write_bytes(patch(nids, name, nid, b'_N%d__' % index))
        members += [f, n]
    library = folder / f'lib{names.prefix}Power_stub.a'
    library.unlink(missing_ok=True)
    _run(bin_dir / 'psp2snarl.exe', 'crs', library, *members, cwd=folder)
    return library


def build(names=None, *, out=None, sdk=None, unity=None, sources=SOURCES, force=False, port=None):
    """Builds the plugin (unless it is there from the same inputs) and returns the output folder, which holds
    outputs(names). names: vitakit.assets.Names (default: the port's); sources: the kit's C files to build it from
    (clock.c alone for a port whose compat calls only the clock functions)."""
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
    # The module is rebuilt when a source, the names, this script, the SDK or the editor's stub changes.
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
    library = stub_library(sdk, out, names)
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
    _run(
        bin_dir / 'psp2snc.exe',
        '-Wl,--oformat=prx',
        f'-Wl,--prx-stub-output-dir={stubs}',
        *objects,
        library,
        sdk / 'target' / 'lib' / 'libSceKernel_stub.a',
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
    parser.add_argument('--prefix', help="the port's prefix (Example: ExampleClock); default: port.toml [assets]")
    parser.add_argument('--out', help='the output folder (default: <port>/work/native/clock)')
    parser.add_argument('--sdk', help='the PS Vita SDK folder (default: SCE_PSP2_SDK_DIR)')
    parser.add_argument('--unity-data', help="Unity 2018.2's Editor/Data folder")
    parser.add_argument('--sources', nargs='+', choices=SOURCES, default=list(SOURCES))
    parser.add_argument('--force', action='store_true', help='build even when the output is up to date')
    args = parser.parse_args(argv)
    port = None
    if args.prefix:
        names = assets.Names(args.prefix, 'Recovered.KitGame')  # the game's assembly is not in the C sources
    else:
        port = ports.current()
        names = assets.Names.of(port)
    try:
        build(
            names, out=args.out, sdk=args.sdk, unity=args.unity_data, sources=args.sources, force=args.force, port=port
        )
    except (BuildError, ports.PortNotFound) as error:
        sys.exit(str(error))


if __name__ == '__main__':
    main()
