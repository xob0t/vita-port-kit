"""The game code: Unity's IL2CPP step of a PS Vita build, run without the editor.

    python -m vitakit.builder.il2cpp [--out dir] [--file-count N] [--force] [--compare [--reference player]]
    python -m vitakit.builder.il2cpp --list-unity-files

Unity's build turns the managed assemblies into Media/Modules/il2CppAssemblies.suprx with two of
its own tools, which run headless and need no license:

1. UnityLinker.exe strips the assemblies. Its roots are the assemblies whose classes the player can
   instantiate by name (every MonoBehaviour and ScriptableObject class, abstract and generic ones
   too, and every class with a [RuntimeInitializeOnLoadMethod]); those classes are preserved whole
   through a generated link.xml, next to Unity's per-module whitelists, the platform's
   native_link.xml and the project's own link.xml files.
2. il2cpp.exe converts what is left to C++ and writes global-metadata.dat and the class libraries'
   *-resources.dat; its PSP2 plugin compiles the C++ with psp2snc and links the module with psp2ld,
   together with ApplicationInfo.o, which Unity generates from the player settings (title ID, NP
   IDs, file count) and the player reads through the module's exports. MapFileParser turns the link
   map into SymbolMap.

The managed input is what Unity puts in Temp/StagingArea/Data/Managed: the project's plugin DLLs,
the engine modules of the PS Vita IL2CPP variation (UnityEngine.VideoModule there is a stub, unlike
the one under PSP2Player/Tools), the runtime variant of each extension the player ships, and the
class libraries of the unityjit profile those reference.

A build directory under work/builder/il2cpp keeps the staging area and psp2snc's object cache, so a
rebuild recompiles only C++ files whose content changed; when no input changed at all the previous
outputs are reused (the stamp covers the inputs, the tools, the plugin, the SDK's compiler and this file), once
the module passes module_problems. il2cpp keys each cached object on the compiler, its arguments, the source file's
path and the hashes of the source and its headers (Unity.IL2CPP.Building's CompilationInvocation.Hash), and after a
build deletes every file in the cache folder that build didn't use (CppProgramBuilder.CleanWorkingDirectory). il2cpp
gets the canonical paths of its tools and of the build directory, with the junctions resolved (canonical()), so a
port's main checkout, its worktrees and its build snapshots hand it the same paths and share one cache. Objects cut
short are dropped before il2cpp runs; a link that finds undefined symbols moves the cache aside and runs once more
with an empty one.

A port can patch libil2cpp's sources (e.g. for custom exception handling or lock tuning): its il2cpp_patch
hooks (hooks.py) patch the files, add their defines to the compiler flags and their own stamps to the module's.

Against Unity's own build of the same project, global-metadata.dat, the *-resources.dat files,
pthread.suprx and platform_native_link.xml come out identical, and so do the compiled objects but
for psp2snc's names of file-local symbols, which hash the source file's path. The module itself is
not reproducible, not even between two of Unity's builds: the plugin hands psp2ld the objects in
the order they finish compiling, which moves code around (and, through --strip-duplicates, changes
its size by a few KB). --compare therefore checks the module's sections, imports, exports, symbol
names and the ApplicationInfo symbols rather than its bytes.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from bisect import bisect_right
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import Path

import dnfile

from . import editor_settings, hooks, paths, unityyaml
from .paths import progress

IL2CPP_BUILD = paths.EDITOR_DATA / 'il2cpp' / 'build'
UNITY_LINKER = IL2CPP_BUILD / 'UnityLinker.exe'
IL2CPP = IL2CPP_BUILD / 'il2cpp.exe'
MAP_FILE_PARSER = paths.EDITOR_DATA / 'Tools' / 'MapFileParser' / 'MapFileParser.exe'
IL2CPP_ROOT = paths.EDITOR_DATA / 'il2cpp' / 'il2cpp_root'  # how il2cpp finds its folder
LIBIL2CPP = paths.EDITOR_DATA / 'il2cpp' / 'libil2cpp'
PLUGIN = paths.PSP2_PLAYER / 'Tools' / 'PSP2Il2CppPlugin.dll'
PSP2_IL2CPP = paths.PSP2_PLAYER / 'Tools' / 'il2cpp'  # the plugin's libil2cpp, bdwgc and pthread
PTHREAD_STUB = paths.PSP2_PLAYER / 'Tools' / 'pthread_stub.a'
NATIVE_LINK = paths.PSP2_PLAYER / 'Tools' / 'native_link.xml'
WHITELISTS = paths.PSP2_PLAYER / 'Whitelists'
ENGINE = paths.PSP2_PLAYER / 'Variations' / 'il2cpp' / 'Managed'
PTHREAD = paths.PSP2_PLAYER / 'Media' / 'Modules' / 'pthread.suprx'
CLASS_LIBRARIES = paths.EDITOR_DATA / 'MonoBleedingEdge' / 'lib' / 'mono' / 'unityjit'
EXTENSIONS = paths.EDITOR_DATA / 'UnityExtensions' / 'Unity'
# The extensions a PS Vita player ships (MonoManager lists them as type 8), in Unity's order.
PLAYER_EXTENSIONS = ['UnityEngine.UI', 'UnityEngine.Timeline', 'UnityEngine.Networking']
PSP2SNC = paths.SDK / 'host_tools' / 'build' / 'bin' / 'psp2snc.exe'
PSP2BIN = paths.SDK / 'host_tools' / 'build' / 'bin' / 'psp2bin.exe'
BUILD = paths.WORK / 'il2cpp'

SCRIPT_ROOTS = {'UnityEngine.MonoBehaviour', 'UnityEngine.ScriptableObject'}
RUNTIME_INITIALIZE = 'UnityEngine.RuntimeInitializeOnLoadMethodAttribute'
GENERICINST = 0x15
# Explicit il2cpp inputs besides the roots and UnityEngine.dll: Unity names every assembly of the
# stripped folder its class registry marks used, which for this player was the project's DLLs
# that MonoManager lists, mscorlib and the platform module.
ALWAYS_USED = {'mscorlib.dll', 'UnityEngine.PSVitaModule.dll'}
# Unity's defaults when the player settings leave a value empty.
DEFAULT_TITLE_ID = 'ABCD12345'
DEFAULT_COMMS_ID = 'DCBA54321_00'
# What the code step writes, relative to the output folder.
OUTPUTS = [
    'Media/Modules/il2CppAssemblies.suprx',
    'Media/Modules/pthread.suprx',
    'Media/Metadata/global-metadata.dat',
    'Media/Resources/mscorlib.dll-resources.dat',
    'Media/Resources/System.dll-resources.dat',
    'Media/Resources/System.Data.dll-resources.dat',
    'Media/SymbolMap',
    'Media/platform_native_link.xml',
    'SymbolFiles/il2CppAssemblies.suprx',
    'SymbolFiles/pthread.suprx',
]
CODE_FILES = {'Media/' + p for p in ('SymbolMap', 'platform_native_link.xml')}


def is_code_output(relative):
    """Whether a Media file is one the code step writes (so not counted in g_PSP2FileCount)."""
    return (
        relative in CODE_FILES
        # Media/Plugins: the native plugins a port's finish hook adds after the module, so a rebuild counts the same
        or relative.startswith(('Media/Modules/', 'Media/Metadata/', 'Media/Plugins/'))
        or relative.endswith('-resources.dat')
    )


def ordinal_ignore_case(path):
    return path.name.upper()


# --------------------------------------------------------------------------- assemblies


def table_name(index):
    return type(index.table).__name__


def compressed(data, pos):
    b = data[pos]
    if b & 0x80 == 0:
        return b, pos + 1
    if b & 0xC0 == 0x80:
        return ((b & 0x3F) << 8) | data[pos + 1], pos + 2
    return ((b & 0x1F) << 24) | (data[pos + 1] << 16) | (data[pos + 2] << 8) | data[pos + 3], pos + 4


def joined(ns, name):
    return f'{ns}.{name}' if ns else name


@dataclass
class Type:
    name: str  # full name as link.xml writes it: Namespace.Outer/Inner
    base: tuple | None  # (assembly name or None for this one, full name)
    runtime_initialize: bool = False


class Assembly:
    """An assembly's name and references, and (read on first use) its types."""

    def __init__(self, path: Path):
        self.path = path
        # Lazy: dnfile reads a table's rows when they're first used, which for mscorlib is the
        # difference between 0.3 and 4.5 seconds.
        t = self.tables = dnfile.dnPE(str(path), clr_lazy_load=True).net.mdtables
        self.name = str(t.Assembly[0].Name) if t.Assembly else path.stem
        self.references = [str(r.Name) for r in t.AssemblyRef or []]

    @cached_property
    def _enclosing(self):
        return {n.NestedClass.row_index: n.EnclosingClass.row_index for n in self.tables.NestedClass or []}

    def typedef_name(self, row_index: int):
        r = self.tables.TypeDef[row_index - 1]
        if row_index in self._enclosing:
            return f'{self.typedef_name(self._enclosing[row_index])}/{r.TypeName}'
        return joined(str(r.TypeNamespace or ''), str(r.TypeName))

    @cached_property
    def types(self):
        t = self.tables
        rows = list(t.TypeDef or [])
        types = [Type(self.typedef_name(i), self.type_ref(r.Extends)) for i, r in enumerate(rows, 1)]
        # A type's methods run from its MethodList index to the next type's; reading the raw index
        # saves dnfile building every method row.
        starts = [r.struct.MethodList_Index for r in rows]
        for ca in t.CustomAttribute or []:
            if table_name(ca.Parent) != 'MethodDef' or not starts:
                continue
            ctor = ca.Type
            if (
                table_name(ctor) == 'MemberRef'
                and table_name(ctor.row.Class) == 'TypeRef'
                and self.typeref_name(ctor.row.Class.row)[1] == RUNTIME_INITIALIZE
            ):
                types[bisect_right(starts, ca.Parent.row_index) - 1].runtime_initialize = True
        return types

    def typeref_name(self, row):
        name = joined(str(row.TypeNamespace or ''), str(row.TypeName))
        scope = row.ResolutionScope
        kind = table_name(scope) if scope is not None and scope.row_index else None
        if kind == 'TypeRef':
            assembly, outer = self.typeref_name(scope.row)
            return assembly, f'{outer}/{name}'
        return (str(scope.row.Name) if kind == 'AssemblyRef' else None), name

    def type_ref(self, index):
        """(assembly name or None, full name) of a TypeDefOrRef coded index; a generic instance
        names its generic type."""
        if index is None or not index.row_index:
            return None
        kind = table_name(index)
        if kind == 'TypeDef':
            return None, self.typedef_name(index.row_index)
        if kind == 'TypeRef':
            return self.typeref_name(index.row)
        sig = bytes(getattr(index.row.Signature, 'value', index.row.Signature) or b'')
        if len(sig) < 3 or sig[0] != GENERICINST:
            return None
        coded, _ = compressed(sig, 2)
        tag, row = coded & 3, coded >> 2
        if tag == 0 and row:
            return None, self.typedef_name(row)
        if tag == 1 and row:
            return self.typeref_name(self.tables.TypeRef[row - 1])
        return None


@cache
def load(path: Path) -> Assembly:
    return Assembly(path)


class Universe:
    """Assemblies resolving each other's base classes by full name (UnityEngine.dll only forwards
    to the modules, so a reference through it resolves by name alone)."""

    def __init__(self, assemblies):
        self.types = {}
        for a in assemblies:
            for ty in a.types:
                self.types.setdefault((a.name, ty.name), (a, ty))
                self.types.setdefault((None, ty.name), (a, ty))

    def is_script(self, assembly, ty):
        for _ in range(64):
            if ty.base is None:
                return False
            if ty.base[1] in SCRIPT_ROOTS:
                return True
            owner, full = ty.base
            found = self.types.get((owner or assembly.name, full)) or self.types.get((None, full))
            if found is None:
                return False
            assembly, ty = found
        return False


# --------------------------------------------------------------------------- inputs


def plugin_enabled(meta):
    """A project DLL goes in the player unless its importer leaves it to the editor or turns PSP2 off."""
    any_on, vita = True, None
    for entry in meta.get('PluginImporter', {}).get('platformData') or []:
        first = entry.get('first')
        if not isinstance(first, dict):
            continue
        ((name, key),) = first.items()
        enabled = str((entry.get('second') or {}).get('enabled', '0')) == '1'
        if name == 'Any':
            any_on = enabled
        elif 'PSP2' in (name, key):
            vita = enabled
    return vita if vita is not None else any_on


def project_plugins(project):
    out = []
    for meta in sorted((project / 'Assets').rglob('*.dll.meta')):
        if '/Editor/' in meta.as_posix():
            continue
        if plugin_enabled(unityyaml.meta(meta)):
            out.append(meta.with_suffix(''))
    return sorted(out, key=ordinal_ignore_case)


def extension_dlls():
    """The runtime variant of each player extension: the one built without UnityEditor."""
    out = []
    for name in PLAYER_EXTENSIONS:
        for path in sorted(EXTENSIONS.rglob(f'{name}.dll')):
            if 'Editor' not in path.parent.name and 'UnityEditor' not in load(path).references:
                out.append(path)
                break
        else:
            raise FileNotFoundError(f'no runtime {name}.dll under {EXTENSIONS}')
    return out


@dataclass
class Inputs:
    project: Path
    plugins: list  # project DLLs
    extensions: list  # Unity's extension DLLs
    engine: list  # UnityEngine.dll and the modules
    libraries: list  # class libraries

    @cached_property
    def assemblies(self):
        return {p.name: load(p) for p in self.plugins + self.extensions + self.engine + self.libraries}

    def files(self):
        """name -> source of every file of the Managed folder, the engine's .mdb files included."""
        out = {p.name: p for p in self.plugins + self.extensions + self.engine + self.libraries}
        for p in self.engine:
            mdb = p.with_name(p.name + '.mdb')
            if mdb.exists():
                out[mdb.name] = mdb
        return out

    def roots(self, saved: Path):
        """The assemblies with classes the player creates by name, in Unity's order (extensions
        first, then the project's DLLs), with those classes. Reading the types takes a while, so
        the answer is kept in `saved` for the same assemblies."""
        # A script's base classes are in the project, the extensions and the engine; the class
        # libraries (whose types take long to read) hold none.
        sources = self.plugins + self.extensions + self.engine
        # This file is part of the key, so a change to how roots are found invalidates it.
        key = digest(
            Path(__file__).read_bytes(), *(f'{p}:{hashlib.sha256(p.read_bytes()).hexdigest()}' for p in sources)
        )
        if saved.exists():
            data = json.loads(saved.read_text(encoding='utf-8'))
            if data['key'] == key:
                return [(self.assemblies[name], types) for name, types in data['roots']]
        out = self.read_roots(sources)
        saved.parent.mkdir(parents=True, exist_ok=True)
        roots = [(a.path.name, types) for a, types in out]
        saved.write_text(json.dumps({'key': key, 'roots': roots}), encoding='utf-8')
        return out

    def read_roots(self, sources):
        u = Universe(self.assemblies[p.name] for p in sources)
        project_refs = set()
        for p in self.plugins:
            project_refs |= set(self.assemblies[p.name].references)
        out = []
        for p in self.extensions + self.plugins:
            a = self.assemblies[p.name]
            if p in self.extensions and a.name not in project_refs:
                continue
            types = [ty.name for ty in a.types if ty.runtime_initialize or u.is_script(a, ty)]
            if types:
                out.append((a, types))
        return out


def gather(project=paths.PROJECT, swap=None):
    """The managed inputs. swap: {DLL name: path} taking the places of the project's plugins of those names (for
    code-only builds that replace specific assemblies)."""
    plugins = [(swap or {}).get(p.name, p) for p in project_plugins(project)]
    extensions = extension_dlls()
    engine = sorted(ENGINE.glob('*.dll'), key=ordinal_ignore_case)
    known = {p.stem for p in plugins + extensions + engine}
    libraries, todo = {}, [load(p) for p in plugins + extensions + engine]
    while todo:
        for ref in todo.pop().references:
            # netstandard (Rewired_Core references it) and what it forwards to are facades
            path = CLASS_LIBRARIES / f'{ref}.dll'
            if not path.exists():
                path = CLASS_LIBRARIES / 'Facades' / f'{ref}.dll'
            if ref in known or ref in libraries or not path.exists():
                continue
            libraries[ref] = path
            todo.append(load(path))
    unresolved = set()
    for p in [*plugins, *extensions, *engine, *libraries.values()]:
        unresolved |= set(load(p).references) - known - set(libraries) - {'UnityEditor'}
    if unresolved:
        raise FileNotFoundError(f'assemblies referenced but not found: {sorted(unresolved)}')
    return Inputs(project, plugins, extensions, engine, sorted(libraries.values(), key=ordinal_ignore_case))


# --------------------------------------------------------------------------- link.xml


def types_xml(roots):
    lines = ['<linker>']
    for a, types in roots:
        lines.append(f'<assembly fullname="{a.name}">')
        lines += [f'<type fullname="{t}" preserve="all"/>' for t in types]
        lines.append('</assembly>')
    lines.append('</linker>')
    return '\r\n'.join(lines) + '\r\n'


PERSISTENT_CALL = re.compile(rb'm_TargetAssemblyTypeName: ([^\r\n]*)\r?\n\s*m_MethodName: (\S+)')


def methods_xml(project, inputs):
    """Methods UnityEvents call by name, which the linker must keep (the editor's
    methods_pointedto_by_uievents.xml). Unity 2020+ data names each call's type (m_TargetAssemblyTypeName, kept in
    the export's YAML), so each method is kept by name on that type and its base types (the method may be declared
    on one). Assemblies are found by the type, since a port may rename some (e.g. Assembly-CSharp renamed to
    Recovered.Example). A project without such calls gets an empty list."""
    calls, unnamed = set(), 0
    for path in (project / 'Assets').rglob('*'):
        if path.suffix not in ('.unity', '.prefab', '.asset', '.controller', '.anim', '.playable'):
            continue
        data = path.read_bytes()
        if b'm_MethodName: ' not in data:
            continue
        found = PERSISTENT_CALL.findall(data)
        unnamed += data.count(b'm_MethodName: ') - len(found)
        calls.update((t.decode().strip(), m.decode()) for t, m in found if m)
    keep, missing = {}, set()
    if calls:
        universe = Universe([load(p) for p in inputs.plugins + inputs.extensions + inputs.engine])
    for type_name, method in calls:
        # 'Namespace.Type+Nested, Assembly', a generic one 'Base`1[[Arg, mscorlib, ...]], Assembly' (a game's data
        # can cut some of those off after 'mscorlib')
        name = type_name.split('[[')[0] if '[[' in type_name else type_name.split(',')[0]
        name = name.strip().replace('+', '/')
        found = universe.types.get((None, name))
        if found is None:
            missing.add(name)
            continue
        assembly, ty = found
        for _ in range(64):
            keep.setdefault(assembly.name, {}).setdefault(ty.name, set()).add(method)
            if ty.base is None:
                break
            owner, full = ty.base
            found = universe.types.get((owner or assembly.name, full)) or universe.types.get((None, full))
            if found is None:
                break
            assembly, ty = found
    if missing:
        print(f'methods.xml: {len(missing)} UnityEvent target types not in the build: {sorted(missing)[:5]}')
    if unnamed:
        print(f'methods.xml: {unnamed} UnityEvent calls without a target type name, not kept')
    lines = ['<linker>']
    for a in sorted(keep):
        lines.append(f'\t<assembly fullname="{a}">')
        for t in sorted(keep[a]):
            lines.append(f'\t\t<type fullname="{t}" preserve="nothing">')
            lines += [f'\t\t\t<method name="{m}" />' for m in sorted(keep[a][t])]
            lines.append('\t\t</type>')
        lines.append('\t</assembly>')
    lines.append('</linker>')
    return '\r\n'.join(lines) + '\r\n'


# Engine classes the player only creates from native code: none to keep beyond the whitelists.
MODULES_XML = '<linker><assembly fullname="UnityEngine" preserve="nothing"/></linker>'


def project_link_xmls(project):
    return sorted((project / 'Assets').rglob('link.xml'))


# --------------------------------------------------------------------------- ApplicationInfo


def hex_bytes(text, count, what):
    values = [int(v, 16) for v in re.findall(r'0x([0-9a-fA-F]{1,2})', text or '')]
    if values and len(values) != count:
        raise ValueError(f'{what}: {len(values)} values, expected {count}')
    return values or [0] * count


def application_info(project, file_count):
    """ApplicationInfo.cpp as Unity writes it from the PS Vita player settings."""
    s = editor_settings.player_settings(project)
    content_id = str(s.get('psp2ContentID') or '')
    title_id = content_id[7:16] if len(content_id) >= 16 else DEFAULT_TITLE_ID
    service_id = content_id[:19] if len(content_id) >= 19 else f'IV0000-{title_id}_00'
    comms = str(s.get('psp2NPCommsID') or '') or DEFAULT_COMMS_ID
    if not re.fullmatch(r'[A-Z0-9]{9}_\d\d', comms):
        raise ValueError(f'NP communications ID {comms!r} is not like ABCD12345_00')
    passphrase = hex_bytes(s.get('psp2NPCommsPassphrase'), 128, 'NP pass phrase')
    signature = hex_bytes(s.get('psp2NPCommsSig'), 160, 'NP signature')
    trophies = bool(str(s.get('psp2NPTrophyPackPath') or '').strip())

    def array(values):
        return ', '.join(f'0x{v:02x}' for v in values)

    chars = ','.join(f"'{c}'" for c in comms[:9])
    return '\n'.join([
        '#include <stdio.h>',
        '#include <np.h>',
        '#define STORAGE_CLASS  __declspec(dllexport)',
        f"STORAGE_CLASS SceNpCommunicationId g_PSP2TitleNPCommsId = {{{{ {chars} }},'\\0',{int(comms[10:])}, 0}};",
        f'STORAGE_CLASS SceNpCommunicationPassphrase g_PSP2TitleNPCommsPassphrase = {{{array(passphrase)}}};',
        f'STORAGE_CLASS SceNpCommunicationSignature g_PSP2TitleNPCommsSig = {{{array(signature)}}};',
        f'STORAGE_CLASS bool g_PSP2TitleNPHasTrophyPack = {"true" if trophies else "false"};',
        f'STORAGE_CLASS int g_PSP2TitleNPAgeRating = {int(s.get("psp2NPAgeRating") or 0)};',
        f'STORAGE_CLASS const char* g_PSP2TitleNPServiceId = "{service_id}";',
        f'STORAGE_CLASS const char* g_PSP2TitleId = "{title_id}";',
        'STORAGE_CLASS bool g_PSP2TitleTrial = false;',
        'STORAGE_CLASS bool g_PSP2HasPSArc = false;',
        f'STORAGE_CLASS int g_PSP2FileCount = {file_count};',
        '',
    ])  # fmt: skip


def data_file_count(out):
    """Files of Media the data build writes (the levels, assets, resources, unity default resources)."""
    media = out / 'Media'
    if not media.exists():
        return 0
    return sum(1 for p in media.rglob('*') if p.is_file() and not is_code_output(p.relative_to(out).as_posix()))


def file_count(out, inputs):
    """g_PSP2FileCount: Unity counts the files of Temp/StagingArea/Data while it writes
    Data/MiscCPP/ApplicationInfo.cpp, so the data files, Managed and that file itself (the platform
    link.xml is copied there later)."""
    return data_file_count(out) + len(inputs.files()) + 1


# --------------------------------------------------------------------------- running the tools


def tool_env():
    env = dict(os.environ)
    env['SCE_PSP2_SDK_DIR'] = str(paths.SDK)
    return env


def run(command, log, name, cwd=None, status=None):
    """Run a tool, its output to a log file, under a step called `name` that shows the log's last
    line (or status(line), as progress.following's); on failure show the log's tail."""
    start = time.time()
    with log.open('w', encoding='utf-8', errors='replace') as f:
        f.write(subprocess.list2cmdline([str(c) for c in command]) + '\n\n')
        f.flush()
        with progress.following(name, log, start=log.stat().st_size, status=status, timed=True):
            result = subprocess.run(
                [str(c) for c in command], cwd=cwd, env=tool_env(), stdout=f, stderr=subprocess.STDOUT, check=False
            )
            if result.returncode:  # inside the step, so it ends as failed rather than with a completion line
                tail = log.read_text(encoding='utf-8', errors='replace').splitlines()[-30:]
                raise RuntimeError(
                    f'{Path(command[0]).name} failed ({result.returncode}), see {log}:\n' + '\n'.join(tail)
                )
    return time.time() - start


def il2cpp_status(generated, cache, since):
    """progress.following's note for IL2CPP, which logs nothing while it converts the assemblies to C++ and
    while psp2snc compiles and psp2ld links: the C++ files written so far, the objects compiled into the cache."""

    def status(line):
        if not line:
            return f'converting to C++: {sum(1 for _ in generated.rglob("*.cpp"))} files'
        if line.startswith(('Building ', 'Output directory:', 'Cache directory:')):
            # libil2cpp/ and globalcache/ hold most of them
            compiled = sum(1 for p in cache.rglob('*.obj') if p.stat().st_mtime >= since)
            return f'psp2snc: {compiled} objects compiled'
        if line.startswith('Total compilation time:'):  # the last line before psp2ld's, about 10 s later
            return 'psp2ld: linking'
        return line

    return status


def digest(*parts):
    h = hashlib.sha256()
    for part in parts:
        h.update(part if isinstance(part, bytes) else str(part).encode())
        h.update(b'\0')
    return h.hexdigest()


def tools_fingerprint():
    """The content of everything besides the project that decides the code module: UnityLinker, il2cpp and the
    libraries il2cpp compiles (libil2cpp, its external libraries), the PS Vita plugin with its platform layer, Boehm
    GC and pthread, the whitelists and native_link.xml the linker reads, MapFileParser, the SDK's compiler and linker
    (host_tools/build/bin), and this file, which holds the linker's and il2cpp's options. Before (Nov 2026) the stamp
    had only UnityLinker's and il2cpp's sizes: another plugin, whitelist, option or SDK reused a module they never
    built. About 100 MB, hashed in about a second."""
    trees = [IL2CPP_BUILD, LIBIL2CPP, IL2CPP_ROOT.parent / 'external', PSP2_IL2CPP, WHITELISTS, PSP2SNC.parent]
    files = [IL2CPP_ROOT, MAP_FILE_PARSER, PLUGIN, PTHREAD_STUB, NATIVE_LINK, PTHREAD, Path(__file__)]
    files += [p for tree in trees if tree.exists() for p in tree.rglob('*') if p.is_file()]
    h = hashlib.sha256()
    for f in sorted(set(files), key=lambda p: str(p).lower()):
        h.update(str(f).encode() + bytes(1))
        h.update(hashlib.sha256(f.read_bytes()).digest() if f.is_file() else b'missing')
    return h.hexdigest()


def canonical(path):
    """The path with its junctions resolved: work/ may be a junction to a main checkout's work/ in a worktree or
    build snapshot. il2cpp's object cache is keyed on the paths it compiles from (the module docstring), so every
    checkout passes the same ones."""
    return Path(os.path.realpath(path))


MAX_PATH = 259  # Windows' limit for il2cpp.exe, a .NET Framework program, whatever the long-path setting


def check_path_lengths(work=BUILD):
    """Stop with what to do when a file il2cpp.exe reads before it compiles (the libil2cpp headers it hashes) or its
    work folder has a path over MAX_PATH characters: il2cpp.exe can't open it and dies with an unhandled
    PathTooLongException (\"il2cpp.exe has stopped working\")."""
    trees = [canonical(p) for p in (LIBIL2CPP, IL2CPP_ROOT.parent / 'external', PSP2_IL2CPP, work)]
    longest = max(
        (p for tree in trees if tree.exists() for p in tree.rglob('*')), key=lambda p: len(str(p)), default=None
    )
    if longest is not None and len(str(longest)) > MAX_PATH:
        raise RuntimeError(
            f"IL2CPP can't open files with a path over {MAX_PATH} characters, and this one has {len(str(longest))}:\n"
            f'  {longest}\nMove the port to a shorter folder, or the shared tools (VITA_PORT_KIT_HOME) if the path is '
            f'under {paths.EDITOR_DATA}.'
        )


MODULE_MIN_SIZE = 4 * 2**20  # real game modules are well over 10 MB
MODULE_SIZE_DRIFT = 0.15  # a module this much bigger or smaller than the last good one is suspect
MODULE_GOOD = 'module-good.json'  # beside stamp.txt: the last module that passed module_problems


def module_problems(path, work=BUILD):
    """What is wrong with a built code module, as a list of reasons (empty: it looks sane). A build that dies mid-write
    (e.g. on power loss) can leave a module of the right size with a zeroed tail: no section headers,
    no imports or exports, no .symtab. The stamp matched, so the next build reused it, and Vita3K crashed at boot
    (missing NIDs, PC 0x0). Checks: a size of at least MODULE_MIN_SIZE and within MODULE_SIZE_DRIFT of the last good
    module's (work/builder/il2cpp/module-good.json), a tail that isn't all zeros, psp2bin's summary with imports and
    exports (and no 'doesn't look like a valid module'), and a non-empty .symtab."""
    path = Path(path)
    if not path.exists():
        return [f'{path} is missing']
    problems = []
    size = path.stat().st_size
    if size < MODULE_MIN_SIZE:
        problems.append(f'{size:,} bytes, under {MODULE_MIN_SIZE:,}')
    good = Path(work) / MODULE_GOOD
    try:
        last = json.loads(good.read_text(encoding='utf-8')).get('size') if good.exists() else None
    except (OSError, ValueError):
        last = None
    if last and abs(size / last - 1) > MODULE_SIZE_DRIFT:
        problems.append(f'{size:,} bytes against {last:,}, the last good one ({size / last - 1:+.1%})')
    with path.open('rb') as f:
        f.seek(max(0, size - 65536))
        if not f.read().strip(b'\0'):
            problems.append('its last 64 KB are all zeros (a write cut short)')
    summary = psp2bin(path, '-ms')
    if "doesn't look like a valid module" in summary:
        problems.append("psp2bin: this file doesn't look like a valid module")
    for what in ('Imports', 'Exports'):
        m = re.search(rf'^{what}:\s+(\d+)', summary, re.MULTILINE)
        if not m or int(m[1]) == 0:
            problems.append(f'psp2bin: no {what.lower()}')
    symtab = re.search(r'^\d+\s+\.symtab\s+\(?(0x[0-9A-F]+)\)?', psp2bin(path, '-dsh'), re.MULTILINE)
    if not symtab or int(symtab[1], 16) == 0:
        problems.append('no .symtab')
    return problems


def record_good_module(path, work=BUILD):
    """Remember a module that passed module_problems (its size), for the next check's size drift."""
    path = Path(path)
    (Path(work) / MODULE_GOOD).write_text(
        json.dumps({'size': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                    'when': time.strftime('%Y-%m-%d %H:%M:%S')}, indent=1), encoding='utf-8')  # fmt: skip


CACHE_POISON = 'L0073: reference to undefined symbol'  # psp2ld: an object the link needs isn't among the objects
QUARANTINE_KEEP = 2  # the newest quarantined caches kept to look at


def cache_poisoned(log):
    """Whether an IL2CPP run failed at the link with undefined symbols, which a stale or mismatched object in the
    shared object cache gives (and an empty cache cures)."""
    text = Path(log).read_text(encoding='utf-8', errors='replace') if Path(log).exists() else ''
    return CACHE_POISON in text


def object_problem(path):
    """Why a cached object isn't a whole ELF32 file (None if it is): a compiler killed mid-write leaves one short."""
    data = Path(path).read_bytes()
    if len(data) < 52 or data[:4] != b'\x7fELF' or data[4] != 1:
        return 'not an ELF32 file'
    fmt = '<' if data[5] == 1 else '>'
    shoff = struct.unpack_from(fmt + 'I', data, 0x20)[0]
    shentsize, shnum = struct.unpack_from(fmt + 'HH', data, 0x2E)
    if shoff + shentsize * shnum > len(data):
        return 'its section table runs past the end'
    for i in range(shnum):
        sh_type = struct.unpack_from(fmt + 'I', data, shoff + i * shentsize + 4)[0]
        offset, size = struct.unpack_from(fmt + 'II', data, shoff + i * shentsize + 16)
        if sh_type != 8 and offset + size > len(data):  # 8: SHT_NOBITS
            return f'section {i} runs past the end'
    return None


def drop_broken_objects(cache):
    """Delete the cache's objects that aren't whole (object_problem), so il2cpp compiles them again. Whole objects
    can still fail to link against one another after cache corruption, so the link check stays."""
    root = Path(cache)
    dropped = []
    for p in root.rglob('*.obj'):
        if p.is_file() and object_problem(p):
            p.unlink(missing_ok=True)
            dropped.append(p.relative_to(root).as_posix())
    return dropped


def quarantine_cache(cache):
    """Move the object cache aside as cache.broken-<time> (the newest QUARANTINE_KEEP kept, older ones deleted)."""
    cache = Path(cache)
    broken = cache.with_name(f'{cache.name}.broken-{time.strftime("%m%d-%H%M%S")}')
    cache.rename(broken)
    old = sorted(cache.parent.glob(f'{cache.name}.broken-*'), key=lambda p: p.stat().st_mtime)
    for p in old[:-QUARANTINE_KEEP]:
        shutil.rmtree(p, ignore_errors=True)
    return broken


def compiler_flags():
    """il2cpp's --compiler-flags: -O3, and the defines of the port's il2cpp_patch hooks."""
    return '-O3' + ''.join(patch.compiler_flags() for patch in hooks.get('il2cpp_patch'))


def build(out=paths.OUT, project=paths.PROJECT, count=None, force=False, work=BUILD, data_files=None, swap=None):
    """Build the code module and copy what the code step writes into `out`. Returns a dict of timings.
    data_files: the number of data files the module's g_PSP2FileCount counts, for a module built before or beside
    the data; by default those in `out` now. swap: gather's."""
    times = {}
    start = time.time()
    work = canonical(work)
    patches = hooks.get('il2cpp_patch')
    # To the stamp: the assemblies gathered and hashed, the XML files and ApplicationInfo written out.
    with progress.step("Reading the code module's inputs"):
        inputs = gather(project, swap)
        if count is None and data_files is not None:
            count = data_files + len(inputs.files()) + 1  # file_count's
        if count is None:
            if not data_file_count(out):
                print('warning: no data files under the output folder yet, so g_PSP2FileCount is too low; '
                      'build the data first or pass --file-count')  # fmt: skip
            count = file_count(out, inputs)
        roots = inputs.roots(work / 'roots.json')
        xmls = {
            'methods.xml': methods_xml(project, inputs),
            'modules.xml': MODULES_XML,
            'types.xml': types_xml(roots),
        }
        appinfo = application_info(project, count)
        times['inputs'] = time.time() - start
        for patch in patches:
            patch.patch()

        files = inputs.files()
        stamp = digest(
            *(f'{n}:{hashlib.sha256(p.read_bytes()).hexdigest()}' for n, p in sorted(files.items())),
            *(xmls[n] for n in sorted(xmls)),
            *(p.read_bytes() for p in project_link_xmls(project)),
            appinfo,
            tools_fingerprint(),
            *(patch.stamp() for patch in patches),
        )
        staging = work / 'StagingArea'
        data, managed, native = staging / 'Data', staging / 'Data' / 'Managed', staging / 'Data' / 'Native'
        generated = staging / 'il2cppOutput'
        module = native / 'Il2CppAssemblies.suprx'
        stamp_file = work / 'stamp.txt'
    fresh = (
        not force
        and stamp_file.exists()
        and stamp_file.read_text() == stamp
        and module.exists()
        and (generated / 'Data' / 'Metadata' / 'global-metadata.dat').exists()
    )
    # the stamp says nothing about the module itself: one cut short by a crash would be reused for good
    if fresh and (problems := module_problems(module, work)):
        print(f'warning: the staged module matches the inputs but is not sane ({"; ".join(problems)}): building again')
        fresh = False
    if fresh:
        progress.cached('UnityLinker, IL2CPP and psp2snc', "the code module's inputs have not changed")
    else:
        check_path_lengths(work)
        stamp_file.unlink(missing_ok=True)
        for d in (data, generated):
            if d.exists():
                shutil.rmtree(d)
        managed.mkdir(parents=True)
        native.mkdir(parents=True)
        for name, src in files.items():
            shutil.copy2(src, managed / name)
        shutil.copy2(NATIVE_LINK, data / 'platform_native_link.xml')
        xml_dir = work / 'xml'
        xml_dir.mkdir(parents=True, exist_ok=True)
        for name, text in xmls.items():
            (xml_dir / name).write_bytes(text.encode('utf-8'))

        times['unitylinker'] = run(
            linker_command(inputs, roots, managed, data, xml_dir), work / 'unitylinker.log', 'UnityLinker'
        )
        # As Unity does: the stripped DLLs replace the originals (the .mdb files stay).
        strip = managed / 'tempStrip'
        for p in managed.glob('*.dll'):
            p.unlink()
        for p in strip.iterdir():
            shutil.copy2(p, managed / p.name)
        shutil.rmtree(strip)

        (work / 'ApplicationInfo.cpp').write_text(appinfo, encoding='utf-8')
        snc = [PSP2SNC, '-DNDEBUG', '-DSN_TARGET_PSP2=1', '-O3', '-Xc-=exceptions', '-Xc-=rtti', '-Xthumb=0']
        snc += ['-Xblxcall=1', '-c', 'ApplicationInfo.cpp', '-o', 'ApplicationInfo.o']
        times['appinfo'] = run(snc, work / 'appinfo.log', 'ApplicationInfo.cpp', cwd=work)

        # psp2snc names file-local symbols by a hash of the source file's path, so objects compiled in
        # another folder do not link with new ones: the object cache starts over when the folder moves.
        # The record is beside the cache, not in it: il2cpp deletes every file of the cache folder its build
        # didn't use (the module docstring), so a record inside would vanish after each build and force an empty cache.
        cache, folder = work / 'cache', work / 'cache-folder.txt'
        if cache.exists() and not (folder.exists() and folder.read_text(encoding='utf-8') == str(work)):
            shutil.rmtree(cache)
        cache.mkdir(parents=True, exist_ok=True)
        (cache / 'folder.txt').unlink(missing_ok=True)  # the old record's place
        folder.write_text(str(work), encoding='utf-8')
        command = il2cpp_command(inputs, roots, managed, module, generated, work / 'ApplicationInfo.o', cache)
        if dropped := drop_broken_objects(cache):
            print(f'warning: {len(dropped)} cached objects were not whole ELF files, deleted: {dropped[:5]}')
        status = il2cpp_status(generated, cache, time.time() - 1)  # less 1 s: file times are coarser
        try:  # cwd: psp2ld writes its stub archive there
            times['il2cpp'] = run(command, work / 'il2cpp.log', 'IL2CPP', cwd=work, status=status)
        except RuntimeError:
            if not cache_poisoned(work / 'il2cpp.log'):
                raise
            # the object cache gave objects that don't link (e.g. L0073 undefined '..._gp_0_0_0_0' symbols):
            # quarantine it and retry once with an empty cache
            broken = quarantine_cache(cache)
            print(
                f'warning: the link found undefined symbols from the object cache; it is now {broken.name}, '
                'and IL2CPP runs once more with an empty cache (every object compiles again)'
            )
            cache.mkdir(parents=True, exist_ok=True)
            if generated.exists():
                shutil.rmtree(generated)
            status = il2cpp_status(generated, cache, time.time() - 1)
            times['il2cpp'] = run(command, work / 'il2cpp.log', 'IL2CPP', cwd=work, status=status)
            times['cache_quarantined'] = broken.name
        if problems := module_problems(module, work):
            raise RuntimeError(f'the new code module {module} is not sane: {"; ".join(problems)}')
        record_good_module(module, work)
        stamp_file.write_text(stamp)

    sources = {
        'Media/Modules/il2CppAssemblies.suprx': module,
        'Media/Modules/pthread.suprx': PTHREAD,
        'Media/Metadata/global-metadata.dat': generated / 'Data' / 'Metadata' / 'global-metadata.dat',
        'Media/SymbolMap': generated / 'Data' / 'SymbolMap',
        'Media/platform_native_link.xml': data / 'platform_native_link.xml',
        'SymbolFiles/il2CppAssemblies.suprx': module,
        'SymbolFiles/pthread.suprx': PTHREAD,
    }
    for p in sorted((generated / 'Data' / 'Resources').glob('*-resources.dat')):
        sources[f'Media/Resources/{p.name}'] = p
    # A class library's resources from an older module (one the code no longer uses) would ship on.
    for p in (out / 'Media' / 'Resources').glob('*-resources.dat'):
        if f'Media/Resources/{p.name}' not in sources:
            p.unlink()
    for rel, src in sources.items():
        dst = out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.unlink(missing_ok=True)  # a new file, not through a hard link into another build (build snapshots)
        shutil.copy2(src, dst)
    times.update(compile_times(work / 'il2cpp.log') if not fresh else {})
    times['total'] = time.time() - start
    times['reused'] = fresh
    times['file_count'] = count
    return times


def compile_times(log):
    """The C++ compile and link seconds il2cpp's log gives (the rest of its time is the conversion to C++)."""
    text = log.read_text(encoding='utf-8', errors='replace') if log.exists() else ''
    found = {}
    for key, what in (('compile', 'compilation'), ('link', 'link')):
        if m := re.search(rf'Total {what} time: (\d+) milliseconds', text):
            found[key] = int(m[1]) / 1000
    return found


def linker_command(inputs, roots, managed, data, xml_dir):
    whitelists = sorted(WHITELISTS.glob('*.xml'), key=ordinal_ignore_case)
    command = [UNITY_LINKER, f'-out={managed / "tempStrip"}', f'-x={WHITELISTS / "Core.xml"}']
    for x in [data / 'platform_native_link.xml', *(xml_dir / n for n in ('methods.xml', 'modules.xml', 'types.xml'))]:
        command += ['-x', x]
    for x in [*whitelists, *project_link_xmls(inputs.project)]:
        command += ['-x', x]
    command += ['-d', managed]
    for a, _ in roots:
        command += ['-a', managed / a.path.name]
    return [*command, '--dotnetruntime=il2cpp', '--dotnetprofile=unityjit', '--use-editor-options']


def il2cpp_command(inputs, roots, managed, module, generated, appinfo_o, cache):
    """il2cpp's arguments as Unity passes them for a release PS Vita build."""
    explicit = [managed / a.path.name for a, _ in roots] + [managed / 'UnityEngine.dll']
    used = {p.name for p in inputs.plugins} | ALWAYS_USED
    for p in sorted(managed.glob('*.dll'), key=ordinal_ignore_case):
        if p.name in used and p not in explicit:
            explicit.append(p)
    return [
        canonical(IL2CPP),  # it finds libil2cpp from its own folder: the same paths from every checkout (canonical)
        '--convert-to-cpp',
        '--dotnetprofile=unityjit',
        '--compile-cpp',
        '--libil2cpp-static',
        '--platform=PSP2',
        '--architecture=ARMv7',
        '--configuration=Release',
        f'--outputpath={module}',
        f'--cachedirectory={cache}',
        f'--compiler-flags={compiler_flags()}',
        f'--linker-flags=--strip-unused-data --strip-duplicates {appinfo_o}',
        f'--plugin={canonical(PLUGIN)}',
        f'--map-file-parser={canonical(MAP_FILE_PARSER)}',
        '--emit-null-checks',
        '--enable-array-bounds-check',
        *(f'--assembly={p}' for p in explicit),
        f'--generatedcppdir={generated}',
    ]


def unity_files():
    """The files of Unity's installation the build reads, to take just those from the installers:
    UnityLinker with its descriptors, il2cpp and MapFileParser, the libil2cpp sources il2cpp compiles (with the
    libraries they include), the PS Vita plugin with its platform layer, Boehm GC and pthread, the
    link.xml whitelists, the managed inputs and Mono's etc folder."""
    inputs = gather()
    il2cpp = IL2CPP_ROOT.parent
    trees = [IL2CPP_BUILD, il2cpp / 'LinkerDescriptors', LIBIL2CPP, il2cpp / 'external', MAP_FILE_PARSER.parent]
    trees += [PSP2_IL2CPP, CLASS_LIBRARIES.parents[2] / 'etc']  # il2cpp copies Mono's etc folder
    files = [IL2CPP_ROOT, PLUGIN, PTHREAD_STUB, NATIVE_LINK, PTHREAD, *WHITELISTS.glob('*.xml')]
    files += [p for p in inputs.files().values() if paths.EDITOR_DATA in p.parents]
    files += [p for tree in trees for p in tree.rglob('*') if p.is_file()]
    return sorted(set(files))


# --------------------------------------------------------------------------- comparison


def psp2bin(path, *options):
    result = subprocess.run(
        [str(PSP2BIN), str(path), *options], capture_output=True, text=True, errors='replace', check=False
    )
    return result.stdout


def module_facts(path):
    sections = []
    for line in psp2bin(path, '-dsh').splitlines():
        m = re.match(r'\d+\s+(\S+)\s+\(?(0x[0-9A-F]+)\)?\s+(\S+)', line)
        if m:
            sections.append((m[1], int(m[2], 16), m[3]))
    summary = psp2bin(path, '-ms').splitlines()
    imports, exports, head = [], [], []
    part = None
    for line in summary:
        if line.startswith('---'):
            part = line.strip('- ')
            continue
        if part == 'Summary' and line.strip() and not line.startswith('Debug Fingerprint'):
            head.append(line.strip())
        elif part == 'Imports' and line.strip() and not line.startswith('Library'):
            lib, kind, _, name = line.split(None, 3)
            imports.append((lib, kind, name))
        elif part and part.startswith('Exports') and line.strip() and not line.startswith('Library'):
            exports.append(line.split()[-1])
    symbols = {}
    for line in psp2bin(path, '-dsy', '-c').splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].startswith('0x') and not parts[3].startswith('.'):
            symbols[parts[3]] = (parts[1], int(parts[2], 16))
    return {'size': path.stat().st_size, 'sections': sections, 'head': head, 'imports': imports,
            'exports': exports, 'symbols': symbols}  # fmt: skip


def compare_bytes(ours, ref):
    a, b = ours.read_bytes(), ref.read_bytes()
    if a == b:
        return 'identical'
    first = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    return f'differs from byte {first} (ours {len(a)}, reference {len(b)})'


def compare(out=paths.OUT, reference=paths.REFERENCE):
    lines = []
    for rel in OUTPUTS:
        if rel.endswith('il2CppAssemblies.suprx'):
            continue
        ours, ref = out / rel, reference / rel
        lines.append(f'{rel}: ' + (compare_bytes(ours, ref) if ours.exists() and ref.exists() else 'missing'))
    rel = 'Media/Modules/il2CppAssemblies.suprx'
    ours, ref = out / rel, reference / rel
    lines.append(f'{rel}: {compare_bytes(ours, ref)}')
    a, b = module_facts(ours), module_facts(ref)
    lines.append(f'  size: ours {a["size"]:,}, reference {b["size"]:,} ({a["size"] / b["size"] - 1:+.2%})')
    names = [s[0] for s in a['sections']], [s[0] for s in b['sections']]
    lines.append(f'  sections: {"same names and order" if names[0] == names[1] else "DIFFERENT names"}')
    for (n, size, _), (_, ref_size, _) in zip(a['sections'], b['sections'], strict=False):
        if size != ref_size and size + ref_size > 0:
            lines.append(f'    {n}: {size:#x} vs {ref_size:#x} ({size / max(ref_size, 1) - 1:+.2%})')
    head = [(x, y) for x, y in zip(a['head'], b['head'], strict=False) if x != y]
    lines.append('  summary: ' + ('same' if not head else '; '.join(f'{x} (reference {y})' for x, y in head)))
    lines.append(f'  imports: {"identical" if a["imports"] == b["imports"] else "DIFFERENT"} ({len(b["imports"])})')
    # Unnamed exports show as their addresses, which move with the link order.
    named = [sorted(n for n in f['exports'] if not n.startswith('<')) for f in (a, b)]
    same = named[0] == named[1] and len(a['exports']) == len(b['exports'])
    lines.append(f'  exports: {"same names" if same else "DIFFERENT"} ({len(b["exports"])})')
    sa, sb = set(a['symbols']), set(b['symbols'])
    common = len(sa & sb)
    lines.append(
        f'  symbol names: ours {len(sa)}, reference {len(sb)}, common {common} ({common / max(len(sb), 1):.2%}), '
        f'only ours {len(sa - sb)}, only reference {len(sb - sa)}'
    )
    app = sorted(n for n in sb if n.startswith('g_PSP2'))
    same = all(a['symbols'].get(n) == b['symbols'][n] for n in app)
    lines.append(f'  application info symbols ({len(app)}): {"same kinds and sizes" if same else "DIFFERENT"}')
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--out', type=Path, default=paths.OUT)
    parser.add_argument(
        '--file-count', type=int, help="g_PSP2FileCount (default: the output's data files + Managed + 1)"
    )
    parser.add_argument('--force', action='store_true', help='rerun the tools even if no input changed')
    parser.add_argument('--compare', action='store_true', help='compare the outputs with a Unity-built player')
    parser.add_argument('--reference', type=Path, default=paths.REFERENCE, help='the player --compare reads')
    parser.add_argument('--list-unity-files', action='store_true', help='print the Unity files the build reads')
    args = parser.parse_args()
    if args.list_unity_files:
        for p in unity_files():
            print(p.relative_to(paths.EDITOR_DATA).as_posix() + ('/' if p.is_dir() else ''))
        return 0
    times = build(args.out, count=args.file_count, force=args.force)
    print(', '.join(f'{k} {v:.1f} s' if isinstance(v, float) else f'{k} {v}' for k, v in times.items()))
    if args.compare:
        print('\n'.join(compare(args.out, args.reference)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
