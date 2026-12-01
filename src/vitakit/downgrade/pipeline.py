"""The downgrade pipeline's engine: the stages that turn a PC Unity game's installed build into a Unity 2018.2 project
and a PS Vita player, without the game's own rules.

A port subclasses Pipeline in its tools/downgrade/pipeline.py, names its parts (compat sources, assembly roots, the
assemblies it stubs) and lists its asset rules (asset_rules), then runs main():

    from vitakit.downgrade.pipeline import Pipeline, Rule

    class ExamplePort(Pipeline):
        compat_parts = ['Compat2018.cs', 'compat/ApiShims.cs', ...]
        roots = ['Assembly-CSharp', 'Assembly-CSharp-firstpass', 'Rewired_Core', '-SonyNP']
        def asset_rules(self):
            return [Rule('shader', lambda c: shader_overlay(c.exported, c.game, c.version)), ...]

    if __name__ == '__main__':
        ExamplePort().main()

Stages, each runnable alone (Pipeline.stages):
  rip      AssetRipper exports the game as a project serialized for the target version (rip_version).
  code     Rewrite the game's assemblies for the target (DowngradeAssemblies.cs, the port's compat library) into
           work/assemblies-<version>[-vita], from the game's Managed folder (managed()); prints what does not resolve.
  link     Run Unity's linker on the rewritten assemblies (after code), as the editor's IL2CPP build would, without
           the editor; then IL2CPP's conversion to C++.
  loadcheck  Load every type of the rewritten assemblies and compile every method on the target's Mono (needs a
           Windows player).
  project  Assemble work/<slug>-<version>[-vita]: the export with the rewritten assemblies, the asset rules (the
           port's asset_rules()) and the build script.
  build    Build the player into builds/<slug>-<version>[-vita]. With [setup] vita = "builder" the PS Vita player is
           built without running Unity (the port's tools/builder); --unity, every Windows player, and a port with
           [setup] vita = "editor" import the project and build it with the Unity editor in batch mode.
  package  PS Vita: turn the build into a VPK, with the LiveArea art (livearea.py).
  quickcode  PS Vita, after a full editor build: rewrite the assemblies and rebuild only the IL2CPP module and
           metadata, replaying the build's linker and IL2CPP steps.

<PREFIX>_* environment variables switch parts of the stages on and off (common.BUILD_SWITCHES). The game installation
is only read. Outputs go to work/, builds/ and artifacts/. docs/downgrade.md has the module map and the extension API.
"""

import argparse
import contextlib
import filecmp
import fnmatch
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from vitakit import assets, common, port, trophies
from vitakit import version as app_versions
from vitakit.common import (
    CECIL,
    CSC,
    build_folder,
    build_incomplete,
    build_switches,
    describe_switches,
    editor_data,
    editor_exe,
    file_hash,
    folder_meta,
    game_data,
    guid_for,
    il2cpp_paths_too_long,
    log,
    meta_of,
    mono_cecil,
    project_folder,
    replace_path,
    rewritten_folder,
    root_too_long,
    stable_meta,
    walk,
)
from vitakit.downgrade import progress, winapi

# ---------------------------------------------------------------- the port's sources and the kit's

# The kit's files (vitakit.assets) the pipeline compiles, rendered with the port's names, are staged in
# work/<KIT_STAGING>/<their path>; the kit's editor scripts go into the project (KIT_EDITOR_SCRIPTS).
KIT_STAGING = 'kit-assets'
# A part named 'kit:<path>' is the kit's file even where the port has one at <path>: the port's is then the remainder
# of a file the kit split, and both are compiled (docs/assets.md).
KIT = 'kit:'


def port_names(p=None):
    """The port's names for the kit's placeholders: port.toml [assets] (vitakit.assets.Names). Its env must be the
    game's env_prefix, which the pipeline's switches and the rewriter's variables use."""
    p = p or port.current()
    try:
        names = assets.Names.of(p)
    except (KeyError, TypeError, ValueError) as error:
        sys.exit(f'{p.root / port.FILE}: {error.args[0] if error.args else error} (docs/assets.md, Placeholders)')
    if names.env != p.game.env_prefix:
        sys.exit(
            f"{p.root / port.FILE}: [assets] env is {names.env} and [game] env_prefix {p.game.env_prefix}: the kit's "
            f'files would read {names.env}_* while the pipeline sets {p.game.env_prefix}_*; set [assets] env = '
            f'"{p.game.env_prefix}"'
        )
    return names


def source(name, names=None):
    """A C# source, patch or script by its path below tools/downgrade (e.g. 'rewriter/Patches.cs'): the port's own copy
    when it has one, else the kit's (vitakit.assets). The kit's text files are rendered with the port's names (names,
    else port_names()) into work/kit-assets; the others (the patches) are the kit's own files. 'kit:<path>': the kit's
    even where the port has the file."""
    kit = name.startswith(KIT)
    relative = name.removeprefix(KIT)
    own = common.HERE / relative
    if not kit and own.exists():
        return own
    try:
        original = assets.path(relative)
    except FileNotFoundError:
        if kit:
            sys.exit(f'{name}: the kit has no {relative} (vitakit.assets.files() lists what it has)')
        return own  # neither has it: the port's path, for the compiler's message
    if original.suffix not in assets.TEXT_SUFFIXES:
        return original
    p = port.current()
    return assets.stage([relative], p.work / KIT_STAGING, names or port_names(p))[0]


def title_id():
    """The PS Vita title ID (port.toml's [vita] title_id, e.g. 'EXMP00001'): the build passes it to
    DowngradeBuild.cs, which sets the content ID with it."""
    p = port.current()
    found = p.section('vita').get('title_id')
    if not found:
        sys.exit(f'{p.root / port.FILE}: no [vita] title_id (the app\'s, as "{p.game.slug.upper()[:4]}00001")')
    return found


# ---------------------------------------------------------------- rip

# Default AssetRipper export settings; a port's rip_settings overrides them.
RIP_SETTINGS = {
    'DefaultVersion': '0.0.0a0',
    'BundledAssetsExportMode': 'DirectExport',
    'ScriptContentLevel': 'Level2',
    'AudioExportFormat': 'Default',
    'ImageExportFormat': 'Png',
    'LightmapTextureExportFormat': 'Yaml',
    # Sprites in their texture's importer settings, as Unity's sprite sheets keep them: a game that loads sheets
    # with Resources.LoadAll<Sprite> and indexes the sprites by position finds nothing when each sprite is an asset
    # file of its own ('Yaml').
    'SpriteExportMode': 'Native',
    'ShaderExportMode': 'Dummy',
    'TextExportMode': 'Parse',
    'ScriptLanguageVersion': 'AutoSafe',
    'ScriptExportMode': 'DllExportWithoutRenaming',
    'PreferOriginalTextureExtension': '',
}
# AssetRipper's server gets STARTUP_POLLS tries, POLL_SECONDS apart, to answer (about a minute);
# loading the game or exporting the project is one request that can take up to REQUEST_SECONDS.
STARTUP_POLLS, POLL_SECONDS = 120, 0.5
REQUEST_SECONDS = 3600
# Its log's line for each asset exported: "ExportProgress : (1810/27794) Exporting 'SneakTalkR'".
EXPORT_COUNT = r'^ExportProgress : \((\d+)/(\d+)\) (?:Exporting )?'


def post(base, path, fields):
    """POST a form to AssetRipper's server and wait for it to finish the request."""
    data = urllib.parse.urlencode(fields).encode()
    request = urllib.request.Request(base + path, data=data, method='POST')
    with urllib.request.urlopen(request, timeout=REQUEST_SECONDS) as response:
        response.read()


# ---------------------------------------------------------------- compiling C#

# Engine assemblies of each target platform. Vita modules can be empty shells (UnityEngine.VideoModule), so the game
# is rewritten against them; types they lack go to the shim like any other missing API.
PLATFORM_ENGINE = {'vita': Path('PlaybackEngines') / 'PSP2Player' / 'Managed'}


class EditorPaths(NamedTuple):
    """The editor's folders that the code stages compile, rewrite and link against."""

    data: Path  # Editor/Data
    bcl: Path  # the unityaot class libraries
    engine: Path  # the editor's UnityEngine and its modules
    target_engine: Path  # the platform player's (PLATFORM_ENGINE), else engine
    gui: Path  # uGUI: the editor's UnityEngine.UI.dll, and the player's in Standalone


def editor_paths(version, platform='windows'):
    data = editor_data(version)
    engine = data / 'Managed' / 'UnityEngine'
    return EditorPaths(
        data,
        data / 'MonoBleedingEdge' / 'lib' / 'mono' / 'unityaot',
        engine,
        data / PLATFORM_ENGINE[platform] if platform in PLATFORM_ENGINE else engine,
        data / 'UnityExtensions' / 'Unity' / 'GUISystem',
    )


def compile_csharp(command: list):
    """Run csc, unless its output is there from the same command line, sources and references (<output>.stamp): a
    compat DLL that changed makes the editor import it, and reload the scripts, at the next build. The output is made
    reproducible (reproducible_assembly)."""
    out = Path(next(str(arg)[len('/out:') :] for arg in command if str(arg).startswith('/out:')))
    digest = hashlib.sha256()
    for arg in map(str, command):
        digest.update(arg.encode() + bytes(1))  # a separator
        path = Path(arg.removeprefix('/r:'))
        if arg.endswith('.cs'):
            digest.update(path.read_bytes())
        elif arg.startswith('/r:') and path.exists():
            digest.update(f'{path.stat().st_size} {path.stat().st_mtime_ns}'.encode())
    stamp = out.with_name(out.name + '.stamp')
    if out.exists() and stamp.exists() and stamp.read_text() == digest.hexdigest():
        return
    stamp.unlink(missing_ok=True)
    common.run(f'Compiling {out.name}', command, f'csc-{out.stem}')
    reproducible_assembly(out)
    stamp.write_text(digest.hexdigest())


PRIVATE_DETAILS = b'<PrivateImplementationDetails>{'


def reproducible_assembly(path: Path):
    """The .NET Framework's csc (C# 5) has no /deterministic: each compile of the same sources writes a new PE time
    stamp, module version ID (MVID) and GUID in the name of its <PrivateImplementationDetails>{...} class. They are
    set here from a hash of the rest of the file, as Roslyn's /deterministic does, so the same sources give the same
    bytes."""
    data = bytearray(path.read_bytes())

    def u16(at):
        return int.from_bytes(data[at : at + 2], 'little')

    def u32(at):
        return int.from_bytes(data[at : at + 4], 'little')

    coff = u32(0x3C) + 4
    optional = coff + 20
    directories = optional + (96 if u16(optional) == 0x10B else 112)
    sections = [optional + u16(coff + 16) + 40 * i for i in range(u16(coff + 2))]

    def offset(rva):
        for s in sections:
            if u32(s + 12) <= rva < u32(s + 12) + max(u32(s + 8), u32(s + 16)):
                return rva - u32(s + 12) + u32(s + 20)
        sys.exit(f'{path}: RVA {rva:#x} is in no section')

    cli = offset(u32(directories + 14 * 8))
    metadata = offset(u32(cli + 8))
    at = metadata + 16 + u32(metadata + 12)  # past the version string: flags, then the stream count
    streams, count = {}, u16(at + 2)
    at += 4
    for _ in range(count):
        start, size = u32(at), u32(at + 4)
        end = data.index(0, at + 8)
        streams[data[at + 8 : end].decode()] = (metadata + start, size)
        at = at + 8 + ((end - at - 8) // 4 + 1) * 4  # the name with its 0, padded to 4 bytes
    mvid = streams['#GUID'][0]  # the module's, the heap's first (the only one csc writes)
    strings_at, strings_size = streams['#Strings']
    details = data.find(PRIVATE_DETAILS, strings_at, strings_at + strings_size)
    details = details + len(PRIVATE_DETAILS) if details >= 0 else None
    data[coff + 4 : coff + 8] = bytes(4)
    data[mvid : mvid + 16] = bytes(16)
    if details:
        data[details : details + 36] = b'0' * 36
    digest = hashlib.sha256(data).digest()
    data[coff + 4 : coff + 8] = (int.from_bytes(digest[16:20], 'little') & 0x7FFFFFFF).to_bytes(4, 'little')
    data[mvid : mvid + 16] = digest[:16]
    if details:
        hexits = digest[16:32].hex().upper()
        name = f'{hexits[:8]}-{hexits[8:12]}-{hexits[12:16]}-{hexits[16:20]}-{hexits[20:32]}'
        data[details : details + 36] = name.encode()
    assert len(data) == path.stat().st_size
    path.write_bytes(data)


# ---------------------------------------------------------------- the code stage's output

# The code stage writes its assemblies into <folder>.partial, puts this stamp there last (every DLL with its size),
# and only then renames the folder into place (so an interrupted code stage never leaves partial DLLs behind).
# Readers check with rewritten_problems.
REWRITE_STAMP = 'rewrite-complete.json'


def rewritten_problems(folder, stamp_required=True, required=()):
    """What is missing from a code stage's folder (empty: whole): its stamp, a DLL the stamp lists or one of another
    size, the required assemblies (a port's stand-ins). stamp_required=False: a folder from before the stamp."""
    folder = Path(folder)
    if not folder.is_dir():
        return [f'{folder} does not exist']
    problems = []
    stamp = folder / REWRITE_STAMP
    record = None
    if stamp.exists():
        try:
            record = json.loads(stamp.read_text(encoding='utf-8'))
        except ValueError:
            problems.append(f'{REWRITE_STAMP} unreadable')
    elif stamp_required:
        problems.append(f'no {REWRITE_STAMP} (a code stage that did not finish, or one from before the stamp)')
    for name, size in ((record or {}).get('files') or {}).items():
        dll = folder / name
        if not dll.exists():
            problems.append(f'{name} missing')
        elif dll.stat().st_size != size:
            problems.append(f'{name} has {dll.stat().st_size} bytes, the stamp {size}')
    problems.extend(f'{n}.dll missing' for n in required if not (folder / f'{n}.dll').exists())
    return problems


# ---------------------------------------------------------------- the project's mirror

PLUGIN_META = """fileFormatVersion: 2
guid: {guid}
PluginImporter:
  serializedVersion: 2
  externalObjects: {{}}
  iconMap: {{}}
  executionOrder: {{}}
  isPreloaded: 0
  isOverridable: 0
  platformData:
  - first:
      Any:
    second:
      enabled: 1
      settings: {{}}
  - first:
      Editor: Editor
    second:
      enabled: 0
      settings:
        DefaultValueInitialized: true
  userData:
  assetBundleName:
  assetBundleVariant:
"""


def refuse_links(path: Path, root: Path | None = None):
    """Stop unless no folder from the workspace root (the port's root) down to path, path included, is a link or
    junction. The mirror writes and deletes under path, so following a junction into an external folder (such as the
    installed game) would delete its files. With [builder] shared_work, a worktree or build snapshot intentionally
    links work/ to the main checkout's, so links below work/ are still refused while work/ itself is allowed. A path
    outside the workspace is checked from its drive's root."""
    p = port.current() if root is None else None
    root = Path(os.path.abspath(p.root if root is None else root))
    path = Path(os.path.abspath(path))
    if p is not None and p.section('builder').get('shared_work'):
        work = Path(os.path.abspath(p.work))
        with contextlib.suppress(ValueError):
            path.relative_to(work)
            root = work
    try:
        parts = path.relative_to(root).parts
        current = root
    except ValueError:
        current = Path(path.anchor)
        parts = path.relative_to(current).parts
    for part in parts:
        current = current / part
        if current.is_symlink() or current.is_junction():
            raise SystemExit(
                f'{current} is a link; writing to {path} would write and delete in its target. Remove the link first.'
            )


def inside(path: Path, folder: Path):
    """Whether path is folder or under it, links followed (resolve)."""
    path, folder = path.resolve(), folder.resolve()
    return path == folder or folder in path.parents


def sync_tree(source: Path, destination: Path, overlay: dict, excluded: set, known: dict | None = None, step=None):
    """Mirror source into destination with generated files from overlay replacing or adding paths, and excluded
    source paths left out. An overlay value is the file's bytes, or a Path to copy it from. Unchanged files keep their
    timestamps so Unity's import cache stays valid between runs. A .meta file the editor generated (for a folder or
    file that has none in the source) stays, so its GUID doesn't change on every run. known: copy_if_changed's
    record, kept by the caller between runs. step: a progress step, the files to go through added to its bar's total,
    advanced per file. Links in the destination are removed, never gone into."""
    refuse_links(destination)
    if inside(destination, source) or inside(source, destination):
        raise SystemExit(f'{destination} and {source} overlap; the mirror would write into its own source.')
    destination.mkdir(parents=True, exist_ok=True)
    present = walk(destination, links=True)  # listed once: one stat per file was most of the time
    for relative in [relative for relative, stat in present.items() if stat == common.LINK]:
        path = destination / relative
        try:
            path.unlink()  # a junction, or a link to a file
        except OSError:
            os.rmdir(path)  # a link to a folder, which rmdir removes without going into it
        del present[relative]
    known = {} if known is None else known
    wanted = set()
    files = walk(source)
    if step:
        step.more(len(files) + len(overlay))
    for relative, stat in files.items():
        if step:
            step.advance()
        if relative in overlay or (excluded and (relative in excluded or any(p in excluded for p in relative.parents))):
            continue
        wanted.add(relative)
        if stat is None:
            if relative not in present:
                (destination / relative).mkdir(parents=True, exist_ok=True)
        elif not unchanged(source / relative, destination / relative, stat, present.get(relative)):
            (destination / relative).parent.mkdir(parents=True, exist_ok=True)
            fresh_copy(source / relative, destination / relative)
    for relative, content in overlay.items():
        if step:
            step.advance()
        if isinstance(content, Path):
            copy_if_changed(content, destination / relative, known, relative.as_posix())
        elif not (present.get(relative) and present[relative][0] == len(content)):
            write(destination / relative, content)  # new, or another size: no need to read it
        else:
            write_if_changed(destination / relative, content)
        wanted.add(relative)
        wanted.update(relative.parents)
    for relative in sorted(present, reverse=True):
        if relative in wanted or (relative.suffix == '.meta' and relative.with_suffix('') in wanted):
            continue
        path = destination / relative
        shutil.rmtree(path) if present[relative] is None else path.unlink()
    for key in [key for key in known if Path(key) not in overlay]:
        del known[key]


def coarse(ns):
    """Whether a modification time is a whole millisecond: a file system that keeps coarse times (FAT's 2 s, exFAT's
    10 ms, some network shares), where two versions of a file written in one tick have one time. On NTFS (100 ns)
    about one file in 10,000 has such a time by chance, so the byte compares this adds cost nothing there."""
    return ns % 10**6 == 0


def same_time(stat, other):
    """Whether two walk() entries are files of one size and modification time, to the nanosecond (copy2 keeps both).
    Comparing by whole seconds alone can miss a same-length edit made within the same second. A coarse time can't tell
    two versions apart: never the same then, and the caller compares the bytes."""
    return other is not None and stat[0] == other[0] and stat[1] == other[1] and not coarse(stat[1])


def unchanged(source: Path, target: Path, stat, other):
    """Whether target, of walk() entry other, already has source's content: the same size and time, or the same size
    and second and the same bytes (a file system that keeps coarser times than the source's)."""
    if same_time(stat, other):
        return True
    if other is None or stat[0] != other[0] or stat[1] // 10**9 != other[1] // 10**9:
        return False
    return filecmp.cmp(source, target, shallow=False)


def copy_if_changed(source: Path, target: Path, known: dict | None = None, key: str = ''):
    """Copy source to target unless target has its size and modification time (as sync_tree mirrors), or the same
    bytes (known[key] then remembers the pair, so the next run doesn't compare them again)."""
    known = {} if known is None else known
    stat = source.stat()
    stat = (stat.st_size, stat.st_mtime_ns)
    other = target.stat() if target.exists() else None
    other = (other.st_size, other.st_mtime_ns) if other else None
    if same_time(stat, other):
        known.pop(key, None)
        return
    if other is not None and other[0] == stat[0]:
        pair = [*stat, other[1]]
        if known.get(key) == pair and not coarse(stat[1]):
            return
        if filecmp.cmp(source, target, shallow=False):
            known[key] = pair
            return
    target.parent.mkdir(parents=True, exist_ok=True)
    fresh_copy(source, target)


def fresh_copy(source: Path, target: Path):
    """shutil.copy2 into a new file: an existing target is removed first, so a copy never writes through a hard link
    into another tree (e.g. hard-linked build snapshots)."""
    with contextlib.suppress(FileNotFoundError):
        target.unlink()
    shutil.copy2(source, target)


def write(path: Path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        path.unlink()  # a new file, not through a hard link
    path.write_bytes(content)


def write_if_changed(path: Path, content: bytes):
    if path.exists() and path.read_bytes() == content:
        return
    write(path, content)


def write_record(path: Path, data):
    """A JSON record of the mirror's own, written whole (a temporary file renamed over it), never through a link."""
    path.parent.mkdir(parents=True, exist_ok=True)
    refuse_links(path)
    temporary = path.with_name(path.name + '.part')
    temporary.unlink(missing_ok=True)  # a link left there is removed, not written through
    temporary.write_text(json.dumps(data, sort_keys=True), encoding='utf-8')
    replace_path(temporary, path)


# The pipeline's editor scripts (unity/*.cs: the build entry point) in the project: the port's in EDITOR_SCRIPTS, the
# kit's in KIT_EDITOR_SCRIPTS (the remainders of the kit's partial classes have the kit's file names).
EDITOR_SCRIPTS = Path('Assets') / 'Editor' / 'Downgrade'
KIT_EDITOR_SCRIPTS = EDITOR_SCRIPTS / 'Kit'


def editor_has_open(project: Path):
    """Whether a Unity editor has the project open: it holds Temp/UnityLockfile open, or runs with the project's path
    (an editor left by a killed pipeline)."""
    lockfile = project / 'Temp' / 'UnityLockfile'
    if lockfile.exists():
        try:
            with lockfile.open('a'):
                pass
        except PermissionError:
            return True
    editors = winapi.command_lines('Unity.exe')
    opened = (re.search(r'-projectPath\s+("[^"]+"|\S+)', line, re.IGNORECASE) for line in editors)
    return any(Path(found[1].strip('"')).resolve() == project.resolve() for found in opened if found)


# ---------------------------------------------------------------- inputs the build and quickcode compare

LAYOUT = 'serialized-layout.txt'
NON_CODE_INPUTS = 'non-code-inputs.json'
SWITCH = 'switch '  # a switch's key in the input records


def changed_inputs(before: dict, now: dict):
    """The inputs that differ, a switch with its two values."""
    return sorted(
        f'{name}={before.get(name)}->{now.get(name)}' if name.startswith(SWITCH) else name
        for name in before.keys() | now.keys()
        if before.get(name) != now.get(name)
    )


def switch_record(platform, stages=('code', 'project', 'build', 'player')):
    """{'switch <name>': value} of the build switches (common.BUILD_SWITCHES) for the input records: those that shape
    what the stages write."""
    return {SWITCH + name: value for name, value in build_switches(platform, stages).items()}


# A link XML's argument, quoted (a path with a space: a Windows account named "John Smith") or not.
LINKER_XML = re.compile(r'-x\s+(?:"([^"]+\.tmp)"|([^"\s]+\.tmp))')


def linker_xmls(arguments: str):
    """The paths of the link XMLs in UnityLinker's argument string."""
    return [quoted or bare for quoted, bare in LINKER_XML.findall(arguments)]


def logged_arguments(log_text: str, tool: str):
    """The argument string of the editor log's last 'Invoking <tool> with arguments:' line."""
    found = re.findall(rf'^Invoking {tool} with arguments: (.*)$', log_text, re.MULTILINE)
    if not found:
        sys.exit(f'The PS Vita build log has no {tool} command line; build once with pipeline.py build')
    return found[-1]


def copy_whole(files: dict):
    """Copy each source into <target>.part, all of them first, then rename the parts over their targets one right
    after the other (replace_path, which retries): a new module with the old metadata crashes at launch, so a quickcode
    stopped mid-copy leaves the build's files whole and as a set, and says so if a rename still fails."""
    parts = {target: target.with_name(target.name + '.part') for target in files}
    renamed = []
    try:
        for target, source_path in files.items():
            shutil.copy2(source_path, parts[target])
        for target, part in parts.items():
            replace_path(part, target)
            renamed.append(target)
    except BaseException:
        for part in parts.values():
            part.unlink(missing_ok=True)
        if renamed:
            log(
                f'ERROR: only {", ".join(t.name for t in renamed)} of {len(parts)} files updated: the build has '
                'new and old code mixed, which crashes at launch; run quickcode again before vita.py sync'
            )
        raise


def reproducible_player_data(data: Path, unity_orders='stop'):
    """What the editor writes differently into globalgamemanagers on every build of the same project, set in place
    (four objects, each the same size before and after), so two builds of one tree give the same bytes there:
    - RuntimeInitializeOnLoadManager: the [RuntimeInitializeOnLoadMethod] methods, which the player runs in the order
      listed. The editor lists them in another order on every build. Sorted here by assembly, namespace, class and
      method name: the compat library's run first, each load type in a fixed order. Unity's own classes among them
      (UnityEngine.UI, the Input System: m_*UnityMethodExecutionOrders) index the same lists in an order of their own;
      unity_orders says what then: 'stop' (sort them too, by hand) or 'keep' (leave the manager as the editor wrote
      it).
    - MonoManager's list of the player's scripts (m_Scripts) and ResourceManager's list of the Resources assets'
      dependencies (m_DependentAssets), each in another order on some builds: sorted by object.
    - BuildSettings' buildGUID (Application.buildGUID), new on every build: set from a hash of the player's scenes and
      assets (level*, sharedassets*, resources.assets and this file without it).
    data: the player's data folder (the PS Vita's Media, a Windows player's <name>_Data)."""
    import UnityPy

    path = data / 'globalgamemanagers'
    content = bytearray(path.read_bytes())
    env = UnityPy.load(bytes(content))
    objects = {o.type.name: o for o in env.objects}

    written = {}  # each object's bytes as last written

    def patch(obj, tree):
        start = obj.byte_start
        old = written.setdefault(obj.path_id, obj.get_raw_data())
        if content[start : start + len(old)] != old:
            sys.exit(f'{path}: {obj.type.name} is not where UnityPy reads it')
        new = obj.save_typetree(tree)
        if len(new) != len(old):
            sys.exit(f'{path}: {obj.type.name} would change size ({len(old)} -> {len(new)} bytes)')
        content[start : start + len(new)] = new
        written[obj.path_id] = new

    manager = objects['RuntimeInitializeOnLoadManager']
    tree = manager.read_typetree()
    assemblies, namespaces = tree['m_AssemblyNames'], tree['m_NamespaceNames']
    classes, methods = tree['m_ClassInfos'], tree['m_ClassMethodInfos']
    unity_classes = tree['m_BeforeUnityMethodExecutionOrders'] or tree['m_AfterUnityMethodExecutionOrders']
    if unity_classes and unity_orders != 'keep':
        sys.exit(f'{path}: Unity classes among the RuntimeInitializeOnLoadMethods; sort them too')
    if unity_classes:
        log(f'{path}: Unity classes among the RuntimeInitializeOnLoadMethods; their order is left as written')
    else:
        sorted_methods = sort_startup_methods(path, tree, assemblies, namespaces, classes, methods)
        patch(manager, tree)

    mono = objects['MonoManager']
    tree = mono.read_typetree()
    tree['m_Scripts'] = sorted(tree['m_Scripts'], key=lambda s: (s['m_FileID'], s['m_PathID']))
    patch(mono, tree)

    resources = objects['ResourceManager']
    tree = resources.read_typetree()
    tree['m_DependentAssets'] = sorted(
        tree['m_DependentAssets'], key=lambda d: (d['m_Object']['m_FileID'], d['m_Object']['m_PathID'])
    )
    patch(resources, tree)

    settings = objects['BuildSettings']
    tree = settings.read_typetree()
    tree['buildGUID'] = dict.fromkeys(tree['buildGUID'], 0)
    patch(settings, tree)
    digest = hashlib.sha256(content)
    for file in sorted(data.iterdir()):
        if file.is_file() and file.name.startswith(('level', 'sharedassets', 'resources.assets')):
            digest.update(file.name.encode() + bytes(1) + file_hash(file).encode())
    words = digest.digest()[:16]
    tree['buildGUID'] = {
        key: int.from_bytes(words[4 * i : 4 * i + 4], 'little') for i, key in enumerate(tree['buildGUID'])
    }
    patch(settings, tree)
    path.unlink()  # a new file, not through a hard link into another build
    path.write_bytes(content)
    startup = 'left as written' if unity_classes else f'sorted ({len(sorted_methods)})'
    log(f'{path}: RuntimeInitializeOnLoadMethods {startup}, build GUID {words.hex()}')


def sort_startup_methods(path, tree, assemblies, namespaces, classes, methods):
    """RuntimeInitializeOnLoadManager's tree with its classes sorted by assembly, namespace and name, and each class's
    methods by name (reproducible_player_data); returns the methods in their new order."""

    def class_key(c):
        return assemblies[c['m_AssemblyNameIndex']], namespaces[c['m_NamespaceIndex']], c['m_ClassName']

    before = {id(methods[i]) for i in tree['m_BeforeMethodExecutionOrders']}
    after = {id(methods[i]) for i in tree['m_AfterMethodExecutionOrders']}
    new_assemblies, new_namespaces = sorted(assemblies), sorted(namespaces)
    new_classes, new_methods, was = [], [], []
    # Each class's methods follow one another (its m_MethodIndex and m_NumOfMethods): laid out again class by
    # class, and run in that order within each load type.
    for index, c in enumerate(sorted(classes, key=class_key)):
        first = c['m_MethodIndex']
        own = sorted(methods[first : first + c['m_NumOfMethods']], key=lambda m: m['m_MethodName'])
        new_classes.append(
            {
                **c,
                'm_AssemblyNameIndex': new_assemblies.index(assemblies[c['m_AssemblyNameIndex']]),
                'm_NamespaceIndex': new_namespaces.index(namespaces[c['m_NamespaceIndex']]),
                'm_MethodIndex': len(new_methods),
            }
        )
        new_methods += [{**m, 'm_ClassIndex': index} for m in own]
        was += [id(m) for m in own]
    if sorted(was) != sorted(map(id, methods)):
        sys.exit(f'{path}: RuntimeInitializeOnLoadManager lists methods outside their classes; sort it by hand')
    tree.update(
        m_AssemblyNames=new_assemblies,
        m_NamespaceNames=new_namespaces,
        m_ClassInfos=new_classes,
        m_ClassMethodInfos=new_methods,
        m_BeforeMethodExecutionOrders=[i for i, m in enumerate(was) if m in before],
        m_AfterMethodExecutionOrders=[i for i, m in enumerate(was) if m in after],
    )
    return new_methods


# Build log lines worth a look; the summary prints each distinct one with its count, the first SUMMARY_LINES of them,
# cut at SUMMARY_WIDTH characters.
LOG_KEYS = re.compile(
    r'DOWNGRADE_BUILD|error CS\d+|Exception|Build Finished|Aborting batchmode|'
    r'Compilation failed|Unable to parse|could not be loaded|is missing'
)
SUMMARY_LINES, SUMMARY_WIDTH = 80, 300


def summarize_log(log_path: Path, keys=LOG_KEYS):
    if not log_path.exists():
        return
    counts = Counter()
    for line in log_path.read_text(encoding='utf-8', errors='replace').splitlines():
        if keys.search(line):
            counts[line.strip()[:SUMMARY_WIDTH]] += 1
    for line, count in list(counts.items())[:SUMMARY_LINES]:
        log(f'{count:5} x {line}')
    if len(counts) > SUMMARY_LINES:
        log(f'... and {len(counts) - SUMMARY_LINES} more distinct lines; see {log_path}')


def log_build_steps(log_path: Path):
    """The build report's steps (DowngradeBuild's DOWNGRADE_STEP lines) under Build player, and how long the scenes
    took together."""
    text = log_path.read_text(encoding='utf-8', errors='replace')
    steps = re.findall(r'^DOWNGRADE_STEP ([\d.]+) (\d+) (.*)$', text, re.MULTILINE)
    if not steps:
        return
    top = [f'{name.strip()} {float(seconds):.0f}s' for seconds, depth, name in steps if depth == '1']
    scenes = [float(seconds) for seconds, _, name in steps if name.startswith('Building scene ')]
    log('Build steps: ' + ', '.join(top) + (f'; {len(scenes)} scenes {sum(scenes):.0f}s' if scenes else ''))


# ---------------------------------------------------------------- package

# The USSE memory of GXM's shader patcher, which holds every patched vertex and fragment program. Unity 2018.2.19f1's
# PS Vita player allocates a fixed 512 KB at start from g_ShaderPatcherCombinedUsseSize (an initialized global of its
# data segment; no setting or boot.config key reads it), and frees a shader's patched programs only when the shader
# is unloaded; when the 512 KB are used up GfxDeviceGXM::CreateFragmentProgram draws with a pointer it never set,
# crashing the render thread in sceGxmSetFragmentProgram after long play sessions. The player is a plain
# fself (no segment digests), so the global's initial value is patched in eboot.bin.
VITA_PATCHER_USSE_OFFSET = 0x15D9164  # g_ShaderPatcherCombinedUsseSize in PSP2Player_Il2cpp.self, 2018.2.19f1
VITA_PATCHER_USSE_UNITY = 0x80000  # its value, and that of g_ShaderPatcherBufferSize just before it
VITA_PATCHER_USSE_BYTES = 0x100000


def patcher_usse(player: bytearray):
    """Sets the shader patcher's USSE memory in the player (eboot.bin) to VITA_PATCHER_USSE_BYTES."""
    at = VITA_PATCHER_USSE_OFFSET

    def word(offset):
        return int.from_bytes(player[offset : offset + 4], 'little')

    if word(at - 4) != VITA_PATCHER_USSE_UNITY or word(at) not in (VITA_PATCHER_USSE_UNITY, VITA_PATCHER_USSE_BYTES):
        sys.exit(
            f"The player has {word(at - 4):#x} {word(at):#x} where 2018.2.19f1 keeps the shader patcher's "
            f'buffer and USSE sizes ({at - 4:#x}): another player; find g_ShaderPatcherCombinedUsseSize again'
        )
    player[at : at + 4] = VITA_PATCHER_USSE_BYTES.to_bytes(4, 'little')


# LiveArea images from livearea.py, in place of Unity's placeholders.
VITA_ARTWORK = {
    'sce_sys/icon0.png': 'icon0.png',
    'sce_sys/pic0.png': 'pic0.png',
    'sce_sys/livearea/contents/bg0.png': 'bg0.png',
    'sce_sys/livearea/contents/default_gate.png': 'gate.png',
}
PACKAGE_CHUNK = 1 << 22
VPK_DATE = (2024, 1, 1, 0, 0, 0)  # every file's date in the VPK
# What vita_app_files leaves out of the app: host-only files and port-added metadata files; a port can extend it.
PACKAGE_SKIP = {'SymbolFiles', 'configuration.psp2path'}


def require_complete(build: Path):
    marker = build_incomplete(build)
    if marker.exists():
        sys.exit(
            f'{build} is incomplete: {marker.read_text(encoding="utf-8").strip()} and did not finish, so its data and '
            'code module may not match. Build it again (pipeline.py build), or delete '
            f'{marker.name} if you know better.'
        )


def patches_usse():
    """Whether the player's eboot.bin gets the larger shader patcher USSE memory (patcher_usse): port.toml's
    [downgrade] patcher_usse, default true; false keeps eboot.bin's default 512 KB."""
    return port.current().section('downgrade').get('patcher_usse', True)


def vita_app_files(build: Path):
    """Files of the installed app for a PS Vita build, as (path in the app, local path or bytes): the player becomes
    eboot.bin with the trial flag cleared (and the shader patcher's USSE memory raised, patches_usse), the LiveArea art
    replaces Unity's placeholders, host-only files are left out (PACKAGE_SKIP), and so
    are the .part files of a quickcode killed while it copied (copy_whole)."""
    from vitakit.downgrade import livearea

    selfs = list(build.glob('*.self'))
    if len(selfs) != 1:
        sys.exit(f'expected one .self in {build}, found {[p.name for p in selfs]}')
    player = bytearray(selfs[0].read_bytes())
    player[0x80] = 0  # trial flag, as the community PSVita Unity Utilities do
    marker = player.find(b'trial.png')
    if marker >= 0:
        player[marker] = 0  # no trial watermark
    if patches_usse():
        patcher_usse(player)
    yield 'eboot.bin', bytes(player)
    with progress.step('Making the LiveArea art'):  # the store images, fetched once, and the PNGs
        art = livearea.generate()
    for path in sorted(build.rglob('*')):
        relative = path.relative_to(build)
        if path.is_dir() or relative.parts[0] in PACKAGE_SKIP or path.suffix in ('.self', '.bat', '.part'):
            continue
        name = relative.as_posix()
        yield name, art / VITA_ARTWORK[name] if name in VITA_ARTWORK else path


def package_vita(build: Path) -> Path:
    """Turn a PS Vita build into an installable VPK, written beside the last VPK and renamed over it when whole, so an
    interrupted packaging leaves the previous VPK intact."""
    import zipfile

    if not any(build.glob('*.self')):
        sys.exit(f'No PS Vita build in {build}; build it first: pipeline.py build --platform vita')
    if not (build / 'Media' / 'Modules' / 'il2CppAssemblies.suprx').exists():
        sys.exit(f'{build} has no code module (Media/Modules/il2CppAssemblies.suprx): its build stopped before IL2CPP')
    require_complete(build)
    vpk = build.with_name(build.name + '.vpk')  # with_suffix would cut the version at its dots
    files = list(vita_app_files(build))
    total = sum(len(item) if isinstance(item, bytes) else item.stat().st_size for _, item in files)
    part = vpk.with_name(vpk.name + '.part')
    with (
        zipfile.ZipFile(part, 'w', zipfile.ZIP_DEFLATED) as archive,
        progress.step('Packaging the VPK', total=total, eta=True, count='MB', timed=True) as step,
    ):
        for name, item in files:
            step.note(name)
            # The same headers for every file, whatever the time of the build or the files' dates and attributes:
            # two packagings of one build give the same VPK.
            info = zipfile.ZipInfo(name, date_time=VPK_DATE)
            info.compress_type = archive.compression
            info.external_attr = 0o100644 << 16
            if isinstance(item, bytes):
                archive.writestr(info, item)
                step.advance(len(item))
                continue
            with item.open('rb') as src, archive.open(info, 'w') as dest:
                while chunk := src.read(PACKAGE_CHUNK):
                    dest.write(chunk)
                    step.advance(len(chunk))
    replace_path(part, vpk)
    log(f'Packaged {vpk} ({vpk.stat().st_size / 2**20:.0f} MB)')
    return vpk


def writes_vita_build(stage, platform):
    """Whether the stage writes builds/<slug>-<version>-vita (or its VPK), which vita.py's sync, install and seed read
    under vita-build as readers: a PS Vita build, package and quickcode (both PS Vita only)."""
    return stage in ('package', 'quickcode') or (stage == 'build' and platform == 'vita')


# ---------------------------------------------------------------- the asset rules


@dataclass
class RuleContext:
    """What an asset rule gets: the export, the game, the target, and the overlay and exclusions of the rules before
    it (a rule reads the files the rules before it changed)."""

    exported: Path
    game: Path
    version: str
    platform: str
    assemblies: list
    overlay: dict = field(default_factory=dict)
    excluded: set = field(default_factory=set)


@dataclass
class Rule:
    """An asset rule: name (shown on the step's line), function(ctx) returning an overlay ({project path: bytes or a
    Path to copy}), a set of exported paths to leave out, or (overlay, set); platforms: where it runs (None: all)."""

    name: str
    function: Callable
    platforms: tuple | None = None

    def applies(self, platform):
        return self.platforms is None or platform in self.platforms


def link_xml_rule(link_xml):
    """The Rule that writes Assets/link.xml from the port's link_xml(assemblies, platform), with a stable .meta."""

    def rule(c):
        return {
            Path('Assets') / 'link.xml': link_xml(c.assemblies, c.platform).encode(),
            Path('Assets') / 'link.xml.meta': stable_meta('asset', 'link.xml', 'TextScriptImporter').encode(),
        }

    return Rule('link xml', rule)


# ---------------------------------------------------------------- the engine


class Pipeline:
    """The stages, with each part a port can name or replace as an attribute or a method; docs/downgrade.md lists
    every attribute and hook."""

    # The compat library (the port's <Name>Compat.dll) and the rewriter, by their paths below tools/downgrade, in
    # compile order. The port's copy is used when it has one, else the kit's rendered (source()); 'kit:<path>' is the
    # kit's beside the port's remainder at <path>.
    compat_parts: list = ['Compat2018.cs']  # noqa: RUF012 - a port replaces the list, never changes it
    compat_modules: list = []  # noqa: RUF012 - UnityEngine modules the compat library references
    compat_bcl = ('mscorlib.dll', 'System.dll', 'System.Core.dll')  # add e.g. System.Xml.dll when needed
    rewriter_parts: list = [  # noqa: RUF012
        'DowngradeAssemblies.cs',
        'rewriter/Redirect.cs',
        'rewriter/Runtime.cs',
        'rewriter/Patches.cs',
        'rewriter/Stack.cs',
    ]
    # The kit's VITAKIT_<FEATURE> switches (docs/assets.md), each passed with /define: to its compile unit.
    compat_defines: tuple = ()
    rewriter_defines: tuple = ()
    # The kit's editor scripts (vitakit.assets.UNITY) the project gets in Assets/Editor/Downgrade/Kit, beside the port's
    # unity/*.cs in Assets/Editor/Downgrade. None: those the port has no unity/ file of the same name for (the port's
    # copy wins); a port whose unity/ files are remainders of the kit's lists the kit's ([]: none).
    kit_editor_scripts: list | None = None
    # Folders whose every .cs file must be in a list (check_parts): {folder: attribute}.
    part_folders = {'compat': 'compat_parts', 'rewriter': 'rewriter_parts'}  # noqa: RUF012
    # The roots: the game's code and the plugins its assets reference ('-Name': one the rewriter leaves out).
    roots: list = ['Assembly-CSharp', 'Assembly-CSharp-firstpass']  # noqa: RUF012
    # Roots some releases of the game lack (e.g. a GOG build without Steamworks.NET), and the stubs made from
    # them: {stubbed name: root} (e.g. {'Recovered.Firstpass': 'Assembly-CSharp-firstpass'}).
    optional_roots: set = set()  # noqa: RUF012
    optional_stubs: dict = {}  # noqa: RUF012
    # Managed wrappers of native libraries a platform lacks, by the rewritten file's name: their methods become
    # no-ops. A list per platform, or {name: [types]} to stub only specific types.
    stubbed_on: dict = {}  # noqa: RUF012
    # Assemblies whose native calls are stubbed (StubAssembly --native-only), with optional redirects.
    native_stubbed_on: dict = {}  # noqa: RUF012
    native_redirects: dict = {}  # noqa: RUF012
    # Native libraries a platform lacks: every other rewritten assembly's P/Invokes into them throw
    # DllNotFoundException, as on a desktop player without them (StubAssembly --libraries):
    # {platform: [library, ...]}.
    stubbed_libraries: dict = {}  # noqa: RUF012
    # The renamed game assemblies keep their originals' .meta: {rewritten name: original name}.
    assembly_names: dict = {}  # noqa: RUF012
    # Extra assemblies the code stage must leave (e.g. compiled stand-ins), checked with the stamp.
    required_outputs: tuple = ()
    rip_settings: dict = RIP_SETTINGS
    # Which version AssetRipper serializes the export for: 'target' (2018.2) or 'source' (the game's own, for older
    # Unity releases whose exports the 2018.2 editor upgrades directly).
    rip_version = 'target'
    # The PS Vita native plugins the player loads from Media/Plugins: {native/<name>/build.py: [files it makes]}: the
    # port's own native/<name>/build.py, else for 'clock' the kit's, built from native_clock_sources (e.g.
    # ('clock.c',) for clocks alone); an empty list means the kit's files, <Prefix>Clock.suprx and its bootstrap.
    native_plugins_built: dict = {}  # noqa: RUF012
    native_clock_sources = ('clock.c', 'threads.c')
    # What quickcode compares with the last full build: the rule sources and the build script, below tools/downgrade.
    project_sources = ('*_rules.py', 'common.py', 'patches/*')
    build_sources = ('unity/*.cs',)
    log_keys = LOG_KEYS
    # Error lines of the build report that only happen in the editor, not counted. When non-empty, a build whose
    # report counts errors but lists none of them passes.
    editor_only_errors: list = []  # noqa: RUF012
    # reproducible_player_data's unity_orders, for Unity's own classes among the startup methods: 'stop', or 'keep'
    # their order as the editor wrote it.
    unity_startup_orders = 'stop'
    stages = ['rip', 'code', 'link', 'loadcheck', 'project', 'build', 'package', 'quickcode']  # noqa: RUF012
    # Take the build lock for a stage run outside lock.py run; False: warn only.
    take_lock = True

    # ------------------------------------------------------------ identity

    @property
    def port(self):
        return port.current()

    @property
    def work(self):
        return self.port.work

    @property
    def artifacts(self):
        return self.port.artifacts / 'downgrade'

    @property
    def here(self):
        return self.port.tools / 'downgrade'

    def setting(self, key, default=None):
        """A key of port.toml's [downgrade] table."""
        return self.port.section('downgrade').get(key, default)

    @property
    def names(self):
        """The port's names for the kit's files (port_names: port.toml [assets])."""
        return port_names(self.port)

    @property
    def compat_name(self):
        """The compat library's name: [downgrade] compat_name, else <prefix>Compat ([assets] prefix: the namespace the
        kit's compat files are rendered with), else <Slug>Compat."""
        if prefix := self.port.section('assets').get('prefix'):
            return self.setting('compat_name', f'{prefix}Compat')
        return self.setting('compat_name', f'{self.port.game.slug.capitalize()}Compat')

    @property
    def compat_define(self):
        """The define for compat code that differs on the PS Vita's player: <PREFIX>_VITA."""
        return self.port.env_name('VITA')

    @property
    def scenes_option(self):
        """The editor script's option naming a test build's scenes (unity/DowngradeBuild.cs's -kitScenes): [downgrade]
        scenes_option, else -<flag>Scenes ([assets] flag, else its prefix in lower case, else [game] slug)."""
        return self.setting('scenes_option', f'-{self.port.flag}Scenes')

    @property
    def rip_stamp_name(self):
        return f'{self.port.game.slug}-rip.txt'

    @property
    def sync_record(self):
        return f'.{self.port.game.slug}-sync.json'  # in the project's folder, outside Assets: the editor ignores it

    @property
    def project_inputs_name(self):
        return f'.{self.port.game.slug}-inputs.json'

    @property
    def code_stage(self):
        """What a PS Vita editor build leaves for quickcode (DowngradeBuild.SaveCodeStage)."""
        return self.work / 'vita-code-stage'

    def windows_data(self, version):
        """The Windows player's <exe>_Data folder (common.player_exe)."""
        exe = Path(common.player_exe())
        return build_folder('windows', version=version) / f'{exe.stem}_Data'

    # ------------------------------------------------------------ hooks a port overrides

    def managed(self, game: Path) -> Path:
        """The folder of the game's assemblies the code stage rewrites (override for pre-processed or IL2CPP-recovered
        assemblies)."""
        return game_data(game) / 'Managed'

    def check_game(self, game: Path):
        """Stop when game isn't a build the pipeline reads (main's check before any stage)."""
        if not (self.managed(game) / 'Assembly-CSharp.dll').exists():
            sys.exit(f'{game} is not a Mono build of {self.port.game.name} (no Managed/Assembly-CSharp.dll).')

    def rip_input(self, game: Path) -> Path:
        """The folder AssetRipper loads (override when preparing a filtered input tree)."""
        return game

    def compat_extra_sources(self, version) -> list:
        """Generated C# sources compiled into the compat library after compat_parts."""
        del version
        return []

    def rewriter_env(self, version, platform) -> dict:
        """Environment variables the rewriter reads besides the code switches."""
        del platform
        return {self.port.env_name('API_VERSION'): version}

    def after_rewrite(self, out: Path, version, platform, code):
        """Run after the rewriter and the stubs, before the stamp (e.g. XML serializers, trimming, stand-in DLLs)."""

    def asset_rules(self) -> list:
        """The port's asset rules (Rule), in order."""
        return []

    def after_build(self, output: Path, platform):
        """Run after an editor build's checks (e.g. post-build file copies or assembly patches)."""

    def before_il2cpp(self, managed: Path):
        """Run in quickcode on the stripped assemblies before IL2CPP converts them."""

    def assetripper(self) -> Path:
        """The AssetRipper executable rip() and rip_stamp() use ([paths] assetripper in port.toml, else the shared
        home's)."""
        return common.assetripper()

    def build_editor_free(self, version, out=None):
        """The PS Vita player without the editor: the port's tools/builder/make.py when it has one (its own builder,
        or the shim over vitakit.builder.make that registers nothing else), else vitakit.builder.make."""
        own = self.port.tools / 'builder'
        if (own / 'make.py').exists():
            sys.path.insert(0, str(own))
            import make
        else:
            from vitakit.builder import make

        make.make(out or build_folder('vita', version=version))

    # ------------------------------------------------------------ rip

    def rip_target(self, version):
        return self.port.game.source_unity if self.rip_version == 'source' else version

    def rip_stamp(self, game: Path, version: str):
        """What an export depends on: the game's data files (names, sizes, dates), AssetRipper's executable and the
        export settings."""
        exe = self.assetripper()
        files = sorted(p for p in game_data(game).rglob('*') if p.is_file())
        lines = [f'{p.relative_to(game).as_posix()} {p.stat().st_size} {p.stat().st_mtime_ns}' for p in files]
        lines.append(f'{exe.name} {exe.stat().st_size} {exe.stat().st_mtime_ns}' if exe.exists() else 'no AssetRipper')
        lines.append(repr(sorted({**self.rip_settings, 'TargetVersion': self.rip_target(version)}.items())))
        return hashlib.sha256('\n'.join(lines).encode()).hexdigest()

    def rip_is_current(self, game: Path, out: Path, version: str):
        stamp = out / self.rip_stamp_name
        return stamp.exists() and stamp.read_text(encoding='utf-8').strip() == self.rip_stamp(game, version)

    def rip(self, game: Path, out: Path, version: str):
        exe = self.assetripper()
        target = self.rip_target(version)
        stamp = self.rip_stamp(game, version)
        loaded = self.rip_input(game)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port_number = s.getsockname()[1]
        base = f'http://127.0.0.1:{port_number}'
        artifacts = self.artifacts
        artifacts.mkdir(parents=True, exist_ok=True)
        with open(artifacts / 'assetripper.log', 'w', encoding='utf-8') as log_file:
            server = subprocess.Popen(
                [
                    str(exe),
                    '--headless',
                    '--port',
                    str(port_number),
                    '--log-path',
                    str(artifacts / 'assetripper-file.log'),
                ],
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            try:
                with progress.step('AssetRipper: starting'):
                    for _ in range(STARTUP_POLLS):
                        try:
                            urllib.request.urlopen(base + '/', timeout=2)
                            break
                        except OSError:
                            time.sleep(POLL_SECONDS)
                    else:
                        raise RuntimeError('AssetRipper did not start')
                post(base, '/Settings/Update', {**self.rip_settings, 'TargetVersion': target})
                settings = urllib.request.urlopen(base + '/Settings/Edit').read().decode()
                if f'name="TargetVersion" value="{target}"' not in settings:
                    raise RuntimeError('AssetRipper rejected the target version setting')
                if out.exists():
                    with progress.step('Removing the last export'):
                        shutil.rmtree(out)
                log(f'Loading {loaded}')
                with progress.following('AssetRipper: loading', artifacts / 'assetripper.log'):
                    post(base, '/LoadFolder', {'path': str(loaded)})
                log(f'Exporting to {out}')
                with progress.following(
                    'AssetRipper: exporting', artifacts / 'assetripper.log', pattern=EXPORT_COUNT, timed=True
                ):
                    post(base, '/Export/UnityProject', {'path': str(out)})
                project_version = out / 'ExportedProject' / 'ProjectSettings' / 'ProjectVersion.txt'
                if not project_version.exists():
                    raise RuntimeError(f'AssetRipper export produced no project; see {artifacts / "assetripper.log"}')
                log('Exported project: ' + project_version.read_text().strip())
                (out / self.rip_stamp_name).write_text(stamp + '\n', encoding='utf-8')
            finally:
                server.kill()

    # ------------------------------------------------------------ code

    def engine_library(self, version, out: Path, sources, modules=(), defines=()):
        """Compile a C# 5 library from source files against the editor's unityaot class libraries (compat_bcl),
        UnityEngine's core module and the given UnityEngine modules (e.g. 'AudioModule')."""
        self.check_parts()
        paths = editor_paths(version)
        bcl, engine = paths.bcl, paths.engine
        compile_csharp(
            [
                CSC,
                '/nologo',
                '/noconfig',
                '/target:library',
                '/nostdlib+',
                '/unsafe',
                *(f'/define:{name}' for name in defines),
                *(f'/r:{bcl / name}' for name in self.compat_bcl),
                *(f'/r:{engine / f"UnityEngine.{name}.dll"}' for name in ('CoreModule', *modules)),
                # uGUI, and the UnityEngine facade it references, for the UI members the compat library provides.
                f'/r:{engine / "UnityEngine.dll"}',
                f'/r:{paths.gui / "UnityEngine.UI.dll"}',
                f'/out:{out}',
                *sources,
            ]
        )

    def check_parts(self):
        """Stops if a part in the port's compat/ or rewriter/ is missing from its list: the compile would leave it
        out without a word."""
        unlisted = sorted(
            f'{folder}/{path.name}'
            for folder, attribute in self.part_folders.items()
            for path in (self.here / folder).glob('*.cs')
            if f'{folder}/{path.name}' not in getattr(self, attribute)
        )
        if unlisted:
            sys.exit(f'sources missing from {", ".join(self.part_folders.values())}: {", ".join(unlisted)}')

    def compat_path(self, platform):
        """The compat library, compiled per platform."""
        return self.work / 'bin' / platform / f'{self.compat_name}.dll'

    def check_compat_name(self, sources):
        """Stop when the kit's compat files go into a library named other than their namespace (<prefix>Compat): the
        rewriter's references to it would not resolve."""
        staging = self.work / KIT_STAGING
        if any(staging in Path(s).parents for s in sources) and self.names.compat != self.compat_name:
            sys.exit(
                f"The compat library is {self.compat_name} ([downgrade] compat_name) but the kit's compat files are "
                f'rendered as {self.names.compat} ([assets] prefix): make them agree'
            )

    def compile_tools(self, version, platform):
        bin_dir = self.work / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        cecil = bin_dir / CECIL.name  # beside the tools, which load it at run time
        if not cecil.exists() or cecil.read_bytes() != mono_cecil().read_bytes():
            shutil.copy2(mono_cecil(), cecil)
        compat = self.compat_path(platform)
        compat.parent.mkdir(parents=True, exist_ok=True)
        sources = [*(source(name) for name in self.compat_parts), *self.compat_extra_sources(version)]
        self.check_compat_name(sources)
        defines = [*self.compat_defines, *([self.compat_define] if platform == 'vita' else [])]
        self.engine_library(version, compat, sources, self.compat_modules, defines)
        rewriter = bin_dir / 'DowngradeAssemblies.exe'
        compile_csharp(
            [
                CSC,
                '/nologo',
                *(f'/define:{name}' for name in self.rewriter_defines),
                f'/r:{cecil}',
                f'/out:{rewriter}',
                *map(source, self.rewriter_parts),
            ]
        )
        for tool in ('StubAssembly', 'SerializedLayout'):
            compile_csharp([CSC, '/nologo', f'/r:{cecil}', f'/out:{bin_dir / f"{tool}.exe"}', source(f'{tool}.cs')])
        paths = editor_paths(version, platform)
        return compat, rewriter, [paths.bcl, paths.target_engine, paths.gui]

    def rewrite_assemblies(self, plugins: Path, out: Path, version: str, platform: str, roots=None):
        """Rewrite the roots in plugins, and what they reference there, into out: into <out>.partial, stamped and
        renamed into place once whole. Returns the rewriter's exit code: 0, or 3 with UNRESOLVED references, 4 with
        rules that matched nothing."""
        roots = self.roots if roots is None else roots
        compat, rewriter, references = self.compile_tools(version, platform)
        final, out = out, out.with_name(out.name + '.partial')
        if out.exists():
            shutil.rmtree(out)
        log_path = self.artifacts / f'rewrite-{version}-{platform}.log'
        self.artifacts.mkdir(parents=True, exist_ok=True)
        roots = [r for r in roots if r not in self.optional_roots or (plugins / f'{r}.dll').exists()]
        command = [rewriter, plugins, out, compat, ','.join(roots), *references]
        switches = build_switches(platform, ('code',))
        log('Code switches: ' + describe_switches(switches))
        env = {**os.environ, **switches, **self.rewriter_env(version, platform)}
        code = progress.run("Rewriting the game's assemblies", command, log_path, env=env, check=False, timed=True)
        output = log_path.read_text(encoding='utf-8', errors='replace')
        stubs = self.work / 'bin' / 'StubAssembly.exe'
        stubbed_on = self.stubbed_on.get(platform, {})
        if not isinstance(stubbed_on, dict):
            stubbed_on = dict.fromkeys(stubbed_on, ())
        for name, types in stubbed_on.items():
            target = out / f'{name}.dll'
            # A stub of an optional root that a particular store release lacks isn't missing.
            optional = name in self.optional_stubs and self.optional_stubs[name] not in roots
            if not target.exists() and not code and not optional:
                sys.exit(f'No {target.name} to stub among the rewritten assemblies (stubbed_on)')
            if target.exists():
                stubbed = target.with_name(target.stem + '.stub.dll')
                common.run(f'Stubbing {target.stem}', [stubs, target, stubbed, *types])
                stubbed.replace(target)
        native_stubbed = self.native_stubbed_on.get(platform, [])
        for name in native_stubbed:
            target = out / f'{name}.dll'
            if target.exists():
                stubbed = target.with_name(target.stem + '.stub.dll')
                redirect = ['--redirect', compat, self.native_redirects[name]] if name in self.native_redirects else []
                common.run(f'Stubbing {target.stem} native calls', [stubs, target, stubbed, '--native-only', *redirect])
                stubbed.replace(target)
        if libraries := self.stubbed_libraries.get(platform):
            for target in sorted(out.glob('*.dll')):
                if target.stem in stubbed_on or target.stem in native_stubbed:
                    continue
                stubbed = target.with_name(target.stem + '.stub.dll')
                common.run(
                    f'Stubbing {target.stem} calls into {", ".join(libraries)}',
                    [stubs, target, stubbed, '--libraries', ','.join(libraries)],
                )
                stubbed.replace(target)
        self.after_rewrite(out, version, platform, code)
        problems = [line for line in output.splitlines() if line.startswith(('UNRESOLVED', 'NO MATCH', 'MISSING'))]
        if code and not problems:
            sys.exit(f'The rewriter failed (exit code {code}); see {log_path}')
        files = {p.name: p.stat().st_size for p in sorted(out.glob('*.dll'))}
        (out / REWRITE_STAMP).write_text(
            json.dumps({'files': files, 'rewriter_exit': code, 'when': time.strftime('%Y-%m-%d %H:%M:%S')}, indent=1),
            encoding='utf-8',
        )
        if missing := rewritten_problems(out, required=self.required_outputs):
            sys.exit(f"The code stage's output is not whole: {'; '.join(missing)}")
        if final.exists():
            shutil.rmtree(final)
        out.rename(final)
        log(f'Rewrote {len(files)} assemblies; {len(problems)} problems (log: {log_path})')
        return code

    def require_rewritten(self, folder, what, stamp_required=True):
        """Stop with what to do when the code stage's folder isn't whole (rewritten_problems)."""
        if problems := rewritten_problems(folder, stamp_required, self.required_outputs):
            sys.exit(
                f'{what}: {folder} is not a whole code stage output: {"; ".join(problems[:8])}. Run the code stage '
                'again: uv run tools/downgrade/pipeline.py code'
            )

    # ------------------------------------------------------------ link, loadcheck

    # IL2CPP's null and array bounds checks, which the PS Vita module leaves out; the build sets the same
    # (unity/DowngradeBuild.cs, SetAdditionalIl2CppArgs): keep the two in step.
    il2cpp_checks = ('--emit-null-checks', '--enable-array-bounds-check')

    def check_paths(self, version, platform='vita'):
        """Stop before IL2CPP runs when it couldn't open a file: the repository's folder too deep (common.max_root),
        or one of Unity's IL2CPP files over the path limit (common.il2cpp_paths_too_long). Otherwise IL2CPP fails
        after minutes, or (without no_crash_dialogs) waits behind a dialog."""
        target = 'vita' if platform == 'vita' else 'il2cpp'
        if problem := root_too_long([target]) or il2cpp_paths_too_long(version, vita=platform == 'vita'):
            sys.exit(problem)

    def link_xml(self, assemblies, platform):
        """The text of Assets/link.xml for these assemblies (the port's asset_rules.link_xml): what UnityLinker keeps.
        link_check uses it, and link_xml_rule(self.link_xml) puts it in the project."""
        del assemblies, platform
        sys.exit(f"{type(self).__name__} has no link_xml: set it to the port's asset_rules.link_xml")

    def link_check(self, version: str, platform: str):
        """Run Unity's linker (UnityLinker, as the editor's IL2CPP build does) on the rewritten assemblies with the
        target's engine and class libraries, outside the editor: it stops at the first type, member or attribute that
        doesn't resolve, which the editor reports only after building every scene. Returns the linker's exit code;
        its output goes to artifacts/downgrade/link-<platform>.log."""
        self.check_paths(version, platform)
        paths = editor_paths(version, platform)
        linker = paths.data / 'il2cpp' / 'build' / 'UnityLinker.exe'
        rewritten = rewritten_folder(version, platform)
        self.require_rewritten(rewritten, 'link', stamp_required=False)
        staging = self.work / f'link-{platform}'
        if staging.exists():
            shutil.rmtree(staging)
        managed = staging / 'Managed'
        managed.mkdir(parents=True)
        bcl = paths.bcl
        for dll in [*paths.target_engine.glob('*.dll'), *bcl.glob('*.dll'), *(bcl / 'Facades').glob('*.dll')]:
            shutil.copy2(dll, managed / dll.name)
        # The player's uGUI; the editor's references UnityEditor.
        shutil.copy2(paths.gui / 'Standalone' / 'UnityEngine.UI.dll', managed)
        roots = [*rewritten.glob('*.dll'), self.compat_path(platform)]
        for dll in roots:
            shutil.copy2(dll, managed / dll.name)
        link = staging / 'link.xml'
        link.write_text(self.link_xml(roots, platform), encoding='utf-8')
        whitelists = paths.data / 'PlaybackEngines' / 'PSP2Player' / 'Whitelists' if platform == 'vita' else None
        command = [
            linker,
            f'-out={staging / "out"}',
            *(['-x', whitelists / 'Core.xml'] if whitelists else []),
            '-x',
            link,
            '-d',
            managed,
            *[arg for dll in ['UnityEngine.UI.dll', *(r.name for r in roots)] for arg in ('-a', managed / dll)],
            '--dotnetruntime=il2cpp',
            '--dotnetprofile=unityaot',
        ]
        log_path = self.artifacts / f'link-{platform}.log'
        code = progress.run('UnityLinker', command, log_path, check=False)
        lines = [line for line in log_path.read_text(encoding='utf-8', errors='replace').splitlines()[2:] if line]
        log(f'UnityLinker exited {code}' + (': ' + ' | '.join(lines[:3]) if code else ''))
        if code or platform != 'vita':
            return code
        # IL2CPP's conversion to C++ of every method the linker kept (the editor's arguments without the C++
        # compile): its code generator rejects some IL that loads and links (EmptyPointerConstrainedCalls).
        il2cpp = linker.parent / 'il2cpp.exe'
        stripped = staging / 'out'
        converted = sorted(stripped.glob('*.dll'))
        # The class libraries the linker kept whole aren't in its output; IL2CPP resolves them beside it.
        for dll in managed.glob('*.dll'):
            if not (stripped / dll.name).exists():
                shutil.copy2(dll, stripped / dll.name)
        command = [
            il2cpp,
            '--convert-to-cpp',
            '--dotnetprofile=unityjit',
            '--platform=PSP2',
            '--architecture=ARMv7',
            '--configuration=Release',
            f'--plugin={paths.data / "PlaybackEngines" / "PSP2Player" / "Tools" / "PSP2Il2CppPlugin.dll"}',
            *self.il2cpp_checks,
            *(f'--assembly={dll}' for dll in converted),
            f'--generatedcppdir={staging / "cpp"}',
        ]
        il2cpp_log = self.artifacts / f'il2cpp-{platform}.log'
        code = progress.run('IL2CPP: converting to C++', command, il2cpp_log, check=False)
        errors = [
            line for line in il2cpp_log.read_text(encoding='utf-8', errors='replace').splitlines() if 'error' in line
        ]
        log(f'IL2CPP conversion exited {code}' + (': ' + ' | '.join(errors[:3]) if code else ''))
        return code

    def load_check(self, version: str):
        """Load every type of the game's rewritten assemblies and compile every method on the target's Mono
        (LoadCheck.cs), in a copy of the Windows player's Managed folder with the assemblies from the last code
        stage. Needs a Windows player (pipeline.py build). Returns the number of failures."""
        player = self.windows_data(version) / 'Managed'
        if not player.exists():
            sys.exit(
                f'No Windows player in {player.parent.parent}: build one first (pipeline.py build --platform windows)'
            )
        staging = self.work / 'loadcheck'
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(player, staging)
        rewritten = [*rewritten_folder(version, 'windows').glob('*.dll'), self.compat_path('windows')]
        for dll in rewritten:
            shutil.copy2(dll, staging / dll.name)
        tool = self.work / 'bin' / 'LoadCheck.exe'
        tool.parent.mkdir(parents=True, exist_ok=True)
        compile_csharp([CSC, '/nologo', f'/out:{tool}', source('LoadCheck.cs')])
        exe = shutil.copy2(tool, staging / tool.name)
        mono = editor_data(version) / 'MonoBleedingEdge' / 'bin' / 'mono.exe'
        env = {**os.environ, 'MONO_PATH': str(staging), 'MONO_LOG_LEVEL': 'debug', 'MONO_LOG_MASK': 'type'}
        log_path = self.artifacts / 'loadcheck.log'
        command = [mono, exe, staging, *(d.name for d in rewritten)]
        code = progress.run('Loading every type on Mono', command, log_path, env=env, check=False)
        output = log_path.read_text(encoding='utf-8', errors='replace')
        reasons = sorted(
            {
                line
                for line in output.splitlines()
                if line.startswith('Mono: no implementation')
                or ('failed' in line.lower() and 'methods failed' not in line)
            }
        )
        failed = 0
        for line in output.splitlines():
            match = re.search(r'(\d+) methods failed', line)
            if match:
                failed += int(match[1])
                log(line)
        for line in reasons[:20]:
            log('  ' + line)
        if code:
            log(f'LoadCheck exited {code}; see {log_path}')
            failed += 1
        return failed

    # ------------------------------------------------------------ project

    def assembly_overlay(self, exported: Path, game: Path, version: str, platform: str):
        """The rewritten game assemblies and the plugins they use, with the compat library, in Assets/Plugins.
        Returns (overlay, the exported plugin files they replace, the assemblies). The rewriter reads the game's own
        assemblies (managed()), not AssetRipper's exported copies, which differ; the export gives only the .meta
        files, whose GUIDs the assets reference."""
        plugins = exported / 'Assets' / 'Plugins'
        relative = Path('Assets') / 'Plugins'
        excluded, original_meta = set(), {}
        for dll in plugins.glob('*.dll'):
            meta = meta_of(dll)
            if meta.exists():
                original_meta[dll.stem] = meta.read_bytes()
            excluded.update({relative / dll.name, relative / meta.name})
        rewritten = rewritten_folder(version, platform)
        if self.rewrite_assemblies(self.managed(game), rewritten, version, platform):
            sys.exit(f'The game assemblies do not resolve against {version}; see the rewriter log in {self.artifacts}')
        compat = self.compat_path(platform)
        overlay = {}
        for dll in [*rewritten.glob('*.dll'), compat]:
            if dll == compat:
                meta = PLUGIN_META.format(guid=self.compat_guid).encode()
            else:
                original = self.assembly_names.get(dll.stem, dll.stem)
                meta = (
                    original_meta.get(original)
                    or PLUGIN_META.format(guid=hashlib.md5(dll.stem.encode()).hexdigest()).encode()
                )
            overlay[relative / dll.name] = dll.read_bytes()
            overlay[meta_of(relative / dll.name)] = meta
        log('Plugins: ' + ', '.join(sorted(p.name for p in overlay if p.suffix == '.dll')))
        return overlay, excluded, [*rewritten.glob('*.dll'), compat]

    @property
    def compat_guid(self):
        """The compat library's .meta GUID, which the assets that reference its scripts use: [downgrade] compat_guid,
        else guid_for('plugin', compat_name) as the ports' asset_rules.COMPAT_GUID made it."""
        return self.setting('compat_guid') or guid_for('plugin', self.compat_name)

    def asset_overlay(self, exported: Path, game: Path, version: str, platform: str, assemblies: list):
        """The port's rules (asset_rules()) for the exported assets and settings, in order: a rule reads the files the
        rules before it changed. Returns (overlay, exported paths left out)."""
        context = RuleContext(exported, game, version, platform, assemblies)
        rules = [rule for rule in self.asset_rules() if rule.applies(platform)]
        with progress.step('Asset rules', total=len(rules), timed=True) as step:
            for rule in rules:
                step.note(rule.name)  # the rule running, on the step's line: some take minutes on a first build
                result = rule.function(context)
                if isinstance(result, tuple):
                    overlay, excluded = result
                elif isinstance(result, set | frozenset):
                    overlay, excluded = {}, result
                else:
                    overlay, excluded = result or {}, set()
                for path in excluded:
                    context.overlay.pop(path, None)
                context.overlay.update(overlay)
                context.excluded.update(excluded)
                step.advance()
        return context.overlay, context.excluded

    def kit_editor_parts(self):
        """The kit's editor scripts the project gets (kit_editor_scripts), by their paths below the kit's assets."""
        if self.kit_editor_scripts is not None:
            return list(self.kit_editor_scripts)
        own = {path.name for path in (self.here / 'unity').glob('*.cs')}
        return [relative for relative in assets.UNITY if Path(relative).name not in own]

    def editor_scripts(self):
        """The pipeline's editor scripts with fixed GUIDs, so reruns don't reimport them: the port's unity/*.cs in
        Assets/Editor/Downgrade (GUIDs from their names, as before), the kit's (kit_editor_parts) rendered with the
        port's names in Assets/Editor/Downgrade/Kit (GUIDs from kit/<name>). When neither is present (e.g. a
        builder-only port with kit_editor_scripts = []), returns nothing, not even the folder's .meta."""
        own = sorted((self.here / 'unity').glob('*.cs'))
        kit = self.kit_editor_parts()
        if not own and not kit:
            return {}
        overlay = folder_meta(EDITOR_SCRIPTS)
        for path in own:
            overlay[EDITOR_SCRIPTS / path.name] = path.read_bytes()
            overlay[meta_of(EDITOR_SCRIPTS / path.name)] = stable_meta('script', path.name, 'MonoImporter').encode()
        if kit:
            names = self.names
            overlay.update(folder_meta(KIT_EDITOR_SCRIPTS))
            for relative in kit:
                name = Path(relative).name
                overlay[KIT_EDITOR_SCRIPTS / name] = assets.rendered(relative, names)
                meta = stable_meta('script', f'kit/{name}', 'MonoImporter')
                overlay[meta_of(KIT_EDITOR_SCRIPTS / name)] = meta.encode()
        return overlay

    def assemble(self, rip_dir: Path, project: Path, version: str, game: Path, platform: str):
        exported = rip_dir / 'ExportedProject'
        if not exported.exists():
            sys.exit(f'No export in {rip_dir}: run pipeline.py rip first')
        inputs = self.project_inputs(platform)  # as this run reads them
        log('Project switches: ' + describe_switches(build_switches(platform, ('project',))))
        (project / self.project_inputs_name).unlink(missing_ok=True)
        plugins, plugin_files, assemblies = self.assembly_overlay(exported, game, version, platform)
        asset_files, excluded = self.asset_overlay(exported, game, version, platform, assemblies)
        overlay = {**plugins, **asset_files, **self.editor_scripts()}
        excluded |= plugin_files
        log(f'Synchronizing {project}')
        # copy_if_changed's record of copied files whose project copy has the same bytes but its own time.
        record = project / self.sync_record
        refuse_links(record)
        try:
            known = json.loads(record.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            known = {}
        with progress.step(f'Synchronizing {project.name}', timed=True) as step:
            for part in ('Assets', 'ProjectSettings', 'Packages'):
                step.note(part)
                sync_tree(
                    exported / part,
                    project / part,
                    {k.relative_to(part): v for k, v in overlay.items() if k.parts[0] == part},
                    {k.relative_to(part) for k in excluded if k.parts[0] == part},
                    known.setdefault(part, {}),
                    step,
                )
        write_record(record, known)
        (project / self.project_inputs_name).write_text(json.dumps(inputs, indent=1), encoding='utf-8')

    # ------------------------------------------------------------ inputs

    def non_code_inputs(self, patterns=None):
        """{file: SHA-256} of the sources that shape the project's assets and the build script: the port's below
        tools/downgrade, and the kit's it uses as 'kit:<path>' (kit_inputs) where the patterns match their paths."""
        patterns = (*self.project_sources, *self.build_sources) if patterns is None else patterns
        files = sorted({path for pattern in patterns for path in self.here.glob(pattern) if path.is_file()})
        inputs = {path.relative_to(self.here).as_posix(): file_hash(path) for path in files}
        for relative, data in self.kit_inputs().items():
            if any(fnmatch.fnmatch(relative, pattern) for pattern in patterns):
                inputs[KIT + relative] = hashlib.sha256(data).hexdigest()
        return inputs

    def kit_inputs(self):
        """{path: bytes} of the kit's files that shape the project and the build script: the decompiler's patches the
        port applies, and the editor scripts as rendered for it."""
        from vitakit.downgrade.rules import shaders

        files = {
            f'patches/{path.name}': path.read_bytes() for path in shaders.patch_files() if assets.ROOT in path.parents
        }
        kit = self.kit_editor_parts()
        if kit:
            names = self.names
            files.update({relative: assets.rendered(relative, names) for relative in kit})
        return files

    def project_inputs(self, platform):
        """What a project is assembled from besides the code and the export: the rule sources, and the code and
        project switches."""
        return {**self.non_code_inputs(self.project_sources), **switch_record(platform, ('code', 'project'))}

    def build_inputs(self, project: Path, platform: str):
        """The non-code inputs of this build: the project's record of its rule sources and switches, and the build
        script's now. Warns when they changed since project ran: the build has the project as it was."""
        try:
            inputs = json.loads((project / self.project_inputs_name).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            log(
                f'WARNING: {project} has no {self.project_inputs_name} (project did not finish); '
                "taking today's inputs for the project's"
            )
            inputs = self.project_inputs(platform)
        if changed := changed_inputs(inputs, self.project_inputs(platform)):
            log(
                f'WARNING: {", ".join(changed)} changed since pipeline.py project assembled {project.name}; this '
                'build has the project as it was: run project and build for the change'
            )
        return {**inputs, **self.non_code_inputs(self.build_sources)}

    def serialized_layout(self, dlls: list, version: str):
        """SerializedLayout.cs's lines for these assemblies: the types and fields the player's data is serialized
        with, and the [RuntimeInitializeOnLoadMethod] methods the build lists."""
        paths = editor_paths(version, 'vita')
        folders = [paths.bcl, paths.target_engine, paths.gui]
        bin_dir = self.work / 'bin'
        tool = bin_dir / 'SerializedLayout.exe'
        compile_csharp([CSC, '/nologo', f'/r:{bin_dir / CECIL.name}', f'/out:{tool}', source('SerializedLayout.cs')])
        out = bin_dir / 'serialized-layout.txt'
        common.run("Reading the assemblies' serialized layout", [tool, out, ';'.join(map(str, folders)), *dlls])
        return out.read_text(encoding='utf-8').splitlines()

    # ------------------------------------------------------------ build

    def build(
        self,
        project: Path,
        version: str,
        output: Path,
        platform: str,
        backend: str = 'mono',
        development: bool = False,
        scenes: list | None = None,
    ):
        """Import the project and build its player with the Unity editor in batch mode (unity/DowngradeBuild.cs).
        scenes: names of the build settings' scenes to build, for a test build in its own folder that leaves the full
        build's log and code stage alone; None for all."""
        artifacts = self.artifacts
        artifacts.mkdir(parents=True, exist_ok=True)
        unity = editor_exe(version)
        if not unity.exists():
            sys.exit(f'No Unity {version} editor at {unity}')
        if platform == 'vita' or backend == 'il2cpp':
            self.check_paths(version, platform)
        app = ['-vitaAppVersion', self.app_version()] if platform == 'vita' else []
        trophy_args = []
        if platform == 'vita' and trophies.configured(self.port):
            trophy_set, trp_path, _ = trophies.build_port(self.port)
            trophy_args = ['-vitaNpCommId', trophy_set.np_comm_id, '-vitaTrophyPack', str(trp_path)]
        if editor_has_open(project):
            sys.exit(f'A Unity editor has {project} open; close it first')
        # A Temp folder left by an editor that crashed or by quickcode: the build script's watcher would take its
        # staged assemblies for this build's (a leftover tempStrip ends its watch at once).
        shutil.rmtree(project / 'Temp', ignore_errors=True)
        self.warn_stale_plugins(project, version, platform)
        inputs = self.build_inputs(project, platform)
        # Every build switch goes to the editor with its value (unity/BuildUtil.cs: Switch); unset ones not at all.
        switches = build_switches(platform, ('build',))
        log('Build switches: ' + describe_switches(switches))
        env = {name: value for name, value in os.environ.items() if name not in switches}
        env.update((name, value) for name, value in switches.items() if value)
        variant = ('-il2cpp' if platform == 'windows' and backend == 'il2cpp' else '') + ('-scenes' if scenes else '')
        log_path = artifacts / f'build-{version}-{platform}{variant}.log'
        # The build entry point must match this script even if only the build stage reruns. Only the scripts: the
        # editor rewrites .meta files it imports, and a rewritten one would import again.
        for relative, content in self.editor_scripts().items():
            if relative.suffix == '.cs':
                write_if_changed(project / relative, content)
        target = 'PSP2' if platform == 'vita' else 'Win64'
        started = time.time()
        log_path.unlink(missing_ok=True)  # the step would show the last build's last line
        output.parent.mkdir(parents=True, exist_ok=True)  # the build script writes <output>.messages.txt beside it
        player_name = 'PS Vita' if platform == 'vita' else 'Windows'
        with progress.following(f'Unity: building the {player_name} player', log_path, timed=True):
            result = subprocess.run(
                [
                    str(unity),
                    '-batchmode',
                    '-nographics',
                    '-projectPath',
                    str(project),
                    '-executeMethod',
                    'DowngradeBuild.Build',
                    '-buildOutput',
                    str(output),
                    '-scriptingBackend',
                    'il2cpp' if platform == 'vita' else backend,
                    '-buildTarget',
                    target,
                    *(['-developmentBuild'] if development else []),
                    *(['-codeStage', str(self.code_stage)] if platform == 'vita' and not scenes else []),
                    *(['-vitaTitleId', title_id()] if platform == 'vita' else []),
                    *app,
                    *trophy_args,
                    *([self.scenes_option, ';'.join(scenes)] if scenes else []),
                    '-logFile',
                    str(log_path),
                ],
                env=env,
                check=False,
            )
        log(f'Unity exited {result.returncode} after {time.time() - started:.0f}s; log {log_path}')
        summarize_log(log_path, self.log_keys)
        log_build_steps(log_path)
        if result.returncode != 0:
            sys.exit(result.returncode)
        self.check_build_output(output, platform, started, log_path)
        with progress.step('Making the player data reproducible'):
            data = output / 'Media' if platform == 'vita' else output.parent / f'{output.stem}_Data'
            reproducible_player_data(data, self.unity_startup_orders)
        # What quickcode checks against, written right after the checks: a build that fails later (a native plugin,
        # Ctrl+C) still leaves it with the code stage the editor saved.
        if platform == 'vita' and not scenes:
            with progress.step('Saving the code stage for quickcode'):
                self.save_code_stage(project, version, log_path, {**inputs, **switch_record(platform)})
        self.after_build(output, platform)
        if platform == 'vita':
            self.native_plugins(output)
            trophies.install(output, self.port)
            self.boot_config(output)
        if scenes:
            folder = output if platform == 'vita' else output.parent
            folder.with_name(folder.name + '.txt').write_text('\n'.join(scenes) + '\n', encoding='utf-8')
            log(f'TEST BUILD of the first scene and {", ".join(scenes)} in {folder}')

    def app_version(self):
        """The PS Vita app version (param.sfo's APP_VER) the editor build sets, as the builder does: port.toml's
        [builder] app_version, else the port's latest release tag (vitakit.version); logged as App version X (tag Y)."""
        try:
            found = app_versions.of_port(self.port)
        except ValueError as error:
            sys.exit(str(error))
        log(str(found))
        return found.version

    def check_build_output(self, output: Path, platform: str, started: float, log_path: Path):
        """Stop when a build the editor reported as a success is not one: Unity can report success after a failed
        IL2CPP step (a failed link leaves the previous build's game module), with errors in its report. A good build
        has no error, but those editor_only_errors match."""
        player = next(output.glob('*.self'), None) if platform == 'vita' else (output if output.exists() else None)
        if player is None:
            sys.exit(f'Unity reported success but wrote no player at {output}')
        written = (
            output / 'Media' / 'globalgamemanagers'
            if platform == 'vita'
            else output.parent / f'{output.stem}_Data' / 'globalgamemanagers'
        )
        if not written.exists() or written.stat().st_mtime < started:
            sys.exit(f'Unity reported success but did not write {written}')
        log_text = log_path.read_text(encoding='utf-8', errors='replace')
        if 'BuilderFailedException' in log_text:
            sys.exit(f'Unity reported success but IL2CPP failed; see {log_path}')
        summary = re.findall(r'^DOWNGRADE_BUILD \w+ errors=(\d+)', log_text, re.MULTILINE)
        if not summary:
            sys.exit(f'The editor log has no DOWNGRADE_BUILD summary; see {log_path}')
        errors = int(summary[-1])
        if not errors:
            return
        # The build report's errors, which DowngradeBuild writes beside the player.
        messages = output.with_name(output.name + '.messages.txt')
        reported = messages.read_text(encoding='utf-8', errors='replace').splitlines() if messages.exists() else []
        failed = [line[:SUMMARY_WIDTH] for line in reported if line.startswith(('Error\t', 'Exception\t'))]
        noise = [line for line in failed if any(re.search(p, line) for p in self.editor_only_errors)]
        failed = [line for line in failed if line not in noise]
        if noise:
            log(f'{len(noise)} of the errors only happen in the editor (editor_only_errors); not counted')
        if not failed and self.editor_only_errors:
            return
        for line in failed[:20]:
            log(f'  {line}')
        sys.exit(
            f'The build reports {errors} errors, and {len(failed)} lines above say what failed ({log_path}, '
            f'{output.name}.messages.txt beside the player); a good build has none'
        )

    def save_code_stage(self, project: Path, version: str, log_path: Path, inputs: dict):
        """Complete the code stage the editor saved (DowngradeBuild.SaveCodeStage) with what quickcode needs and
        checks against: the link XMLs, the serialized layout, and the non-code inputs and switches."""
        self.keep_linker_inputs(log_path)
        plugins = sorted((project / 'Assets' / 'Plugins').glob('*.dll'))
        stage = self.code_stage
        (stage / LAYOUT).write_text('\n'.join(self.serialized_layout(plugins, version)) + '\n', encoding='utf-8')
        (stage / NON_CODE_INPUTS).write_text(json.dumps(inputs, indent=1), encoding='utf-8')

    def keep_linker_inputs(self, log_path: Path):
        """Copy the link XMLs the editor generated for UnityLinker (in the system's temp folder, which gets cleaned)
        into the code stage."""
        arguments = logged_arguments(log_path.read_text(encoding='utf-8', errors='replace'), 'UnityLinker')
        folder = self.code_stage / 'linker-xml'
        folder.mkdir(parents=True, exist_ok=True)
        for path in linker_xmls(arguments):
            shutil.copy2(path, folder / Path(path).name)

    def warn_stale_plugins(self, project: Path, version: str, platform: str):
        """Warn when the code stage (or quickcode) rewrote the assemblies after the project stage put them in the
        project: the build would use the project's."""
        rewritten = rewritten_folder(version, platform)
        plugins = project / 'Assets' / 'Plugins'
        differ = [
            dll.name
            for dll in [*rewritten.glob('*.dll'), self.compat_path(platform)]
            if dll.exists() and (plugins / dll.name).exists() and not filecmp.cmp(dll, plugins / dll.name, False)
        ]
        if differ:
            log(
                f'WARNING: {", ".join(differ)} in {plugins} differ from the last code stage (work/); '
                "this build uses the project's: run pipeline.py project first for the new code"
            )

    def native_plugins(self, output: Path):
        """The PS Vita native plugins (native_plugins_built, plus the kit's trophy plugin when port.toml defines
        [trophies]), built into work/native/<name> by the port's native/<name>/build.py, or the kit's clock/trophy
        build scripts (vitakit.assets native/<name>/build.py, with the port's names from port.toml), and copied into
        Media/Plugins after the editor's (or quickcode's) work, so quickcode can add or update them too."""
        plugins = dict(self.native_plugins_built)
        if trophies.configured(self.port) and 'trophy' not in plugins:
            plugins['trophy'] = []
        if not plugins:
            return
        folder = output / 'Media' / 'Plugins'
        folder.mkdir(parents=True, exist_ok=True)
        copied = []
        for name, files in plugins.items():
            own = self.here / 'native' / name / 'build.py'
            built = self.work / 'native' / name
            log_path = self.artifacts / 'tools' / f'native-{name}.log'
            if own.exists() or name not in ('clock', 'trophy'):
                progress.run(f'Native plugin {name}', [sys.executable, own], log_path)
            elif name == 'clock':
                clock = assets.module('native/clock/build.py')
                files = files or clock.outputs(self.names)
                command = [sys.executable, clock.__file__, '--out', built, '--sources', *self.native_clock_sources]
                env = {**os.environ, 'VITAKIT_PORT_ROOT': str(self.port.root)}  # its names: the port's port.toml
                progress.run(f'Native plugin {name}', command, log_path, env=env)
            else:
                trophy = assets.module('native/trophy/build.py')
                files = files or trophy.outputs(self.names)
                command = [sys.executable, trophy.__file__, '--out', built]
                env = {**os.environ, 'VITAKIT_PORT_ROOT': str(self.port.root)}
                progress.run(f'Native plugin {name}', command, log_path, env=env)
            for file in files:
                fresh_copy(built / file, folder / file)
                copied.append(file)
        log(f'Native plugins in {folder}: {", ".join(copied)}')

    def boot_config(self, output: Path):
        """The PS Vita player's graphics jobs: the 2018.2 editor has no setting for them on the PS Vita, but its
        player reads gfx-enable-gfx-jobs from Media/boot.config at start and then records the camera's draws in
        Unity's job workers beside its render thread.
        <PREFIX>_GFX_JOBS=on (the default) writes gfx-enable-gfx-jobs=1; off writes it out."""
        path = output / 'Media' / 'boot.config'
        if not path.exists():
            sys.exit(f'No {path}: the PS Vita build is incomplete, and its graphics jobs would be off')
        lines = path.read_text(encoding='utf-8').splitlines()
        lines = [line for line in lines if not line.startswith('gfx-enable-gfx-jobs=')]
        jobs = build_switches('vita', ('player',))[common.gfx_jobs_switch()] == 'on'
        if jobs:
            lines.insert(0, 'gfx-enable-gfx-jobs=1')
        write(path, ('\n'.join(lines) + '\n').encode('utf-8'))
        log(f'Graphics jobs {"on" if jobs else "off"} in {path}')

    # ------------------------------------------------------------ quickcode

    def quickcode_output(self, version):
        """The editor's PS Vita build quickcode updates: builds/<slug>-<version>-vita-unity beside a builder build,
        builds/<slug>-<version>-vita for a port that builds with the editor only."""
        return build_folder('vita', version=version, unity=common.vita_build_mode() == 'builder')

    def quickcode_check(self, dlls: list, version: str, force: bool):
        """Stop (unless force) when the new assemblies serialize differently from the last full build's or list other
        startup methods, which only a full build bakes into the player's data; warn when the asset rules or build
        script changed since that build, which quickcode doesn't apply."""
        stage = self.code_stage
        if not (stage / LAYOUT).exists():
            message = (
                f'The last full PS Vita build saved no {LAYOUT} in {stage}: it failed or was stopped, so '
                "quickcode can't check the serialized types against it. Run pipeline.py build --platform vita"
            )
            if not force:
                sys.exit(message + ', or quickcode --force to go on unchecked.')
            log('WARNING (--force): ' + message)
        else:
            before = (stage / LAYOUT).read_text(encoding='utf-8').splitlines()
            now = self.serialized_layout(dlls, version)
            removed, added = sorted(set(before) - set(now)), sorted(set(now) - set(before))
            if removed or added:
                for line in [*(f'  - {line}' for line in removed), *(f'  + {line}' for line in added)][:30]:
                    log(line)
                message = (
                    f'The serialized types or startup methods changed since the last full build ({len(removed)} '
                    f'lines gone, {len(added)} new; all: diff {stage / LAYOUT} '
                    f"{self.work / 'bin' / 'serialized-layout.txt'}). The build's scenes and assets were written "
                    'with the old ones: run project and build'
                )
                if not force:
                    sys.exit(message + ', or quickcode --force to try anyway.')
                log('WARNING (--force): ' + message)
        if (stage / NON_CODE_INPUTS).exists():
            before = json.loads((stage / NON_CODE_INPUTS).read_text(encoding='utf-8'))
            # quickcode applies the code and player switches itself.
            applied = {SWITCH + name for name in build_switches('vita', ('code', 'player'))}
            before = {name: value for name, value in before.items() if name not in applied}
            now = {**self.non_code_inputs(), **switch_record('vita', ('project', 'build'))}
            if changed := changed_inputs(before, now):
                log(
                    f'WARNING: {", ".join(changed)} changed since the last full build; quickcode updates only the '
                    'code, so those changes need project and build'
                    + ('' if before.keys() >= now.keys() else ' (an input it did not record counts as changed)')
                )

    def quick_code(self, version: str, game: Path, force: bool = False):
        """Rebuild the PS Vita player's code without the editor: rewrite the assemblies, then replay the last build's
        UnityLinker and IL2CPP command lines from its log, on its saved inputs with the new assemblies, and put the
        IL2CPP module and metadata into the build. For code changes only (quickcode_check). Then: vita.py sync."""
        self.check_paths(version)
        project = project_folder(version, 'vita')
        output = self.quickcode_output(version)
        log_path = self.artifacts / f'build-{version}-vita.log'
        stage = self.code_stage
        if not stage.exists() or not log_path.exists() or not (output / 'Media').exists():
            sys.exit('No saved PS Vita build to update: run pipeline.py build --platform vita once')
        if editor_has_open(project):
            sys.exit(f'A Unity editor has {project} open; close it first')
        if not any((stage / 'StagingArea' / 'Data' / 'Managed').glob('*.dll')):
            sys.exit(f'The last build saved no staged assemblies in {stage}; run pipeline.py build --platform vita')
        log_text = log_path.read_text(encoding='utf-8', errors='replace')
        linker_arguments = logged_arguments(log_text, 'UnityLinker')
        il2cpp_arguments = logged_arguments(log_text, 'il2cpp')
        rewritten = rewritten_folder(version, 'vita')
        log('Player switches: ' + describe_switches(build_switches('vita', ('player',))))
        if self.rewrite_assemblies(self.managed(game), rewritten, version, 'vita'):
            sys.exit(f'The game assemblies do not resolve against {version}; see the rewriter log in {self.artifacts}')
        self.quickcode_check([*rewritten.glob('*.dll'), self.compat_path('vita')], version, force)
        # The build's Temp folder as the editor had it, with the new assemblies. It goes again at the end, however
        # quickcode ends: the editor's next build must not find its files.
        temp = project / 'Temp'
        if temp.exists():
            shutil.rmtree(temp)
        try:
            self.replay_code_steps(project, temp, output, rewritten, version, linker_arguments, il2cpp_arguments)
        finally:
            shutil.rmtree(temp, ignore_errors=True)

    def replay_code_steps(self, project, temp, output, rewritten, version, linker_arguments, il2cpp_arguments):
        stage, artifacts = self.code_stage, self.artifacts
        with progress.step("Restoring the last build's staging area"):
            shutil.copytree(stage, temp, ignore=shutil.ignore_patterns('linker-xml', LAYOUT, NON_CODE_INPUTS))
        managed = temp / 'StagingArea' / 'Data' / 'Managed'
        for dll in [*rewritten.glob('*.dll'), self.compat_path('vita')]:
            if not (managed / dll.name).exists():
                sys.exit(f"{dll.name} is not among the last build's assemblies; this change needs a full build")
            shutil.copy2(dll, managed / dll.name)
        for path in linker_xmls(linker_arguments):
            if not Path(path).exists():
                shutil.copy2(stage / 'linker-xml' / Path(path).name, path)
        tools = editor_data(version) / 'il2cpp' / 'build'
        started = time.time()
        with progress.step('UnityLinker'):
            result = subprocess.run(
                f'"{tools / "UnityLinker.exe"}" {linker_arguments}',
                cwd=project,
                capture_output=True,
                text=True,
                check=False,
            )
        (artifacts / 'quickcode-linker.log').write_text(result.stdout + result.stderr, encoding='utf-8')
        if result.returncode:
            sys.exit(f'UnityLinker failed ({result.returncode}); see {artifacts / "quickcode-linker.log"}')
        # The editor then replaces the staged assemblies with the stripped ones, which IL2CPP reads. An assembly the
        # linker left out goes, as in the editor, and from IL2CPP's list: IL2CPP would convert the unstripped copy,
        # whose references to stripped code it can't resolve.
        stripped = managed / 'tempStrip'
        kept = {dll.name for dll in stripped.glob('*.dll')}
        for dll in managed.glob('*.dll'):
            if dll.name not in kept:
                dll.unlink()
        for dll in stripped.glob('*.dll'):
            shutil.copy2(dll, managed / dll.name)
        shutil.rmtree(stripped)
        il2cpp_arguments = re.sub(
            r' ?--assembly="([^"]+)"', lambda m: m[0] if Path(m[1]).name in kept else '', il2cpp_arguments
        )
        self.before_il2cpp(managed)
        # The editor runs IL2CPP in the output's folder: its linker flags name ..\..\..\ApplicationInfo.o (in Temp).
        native = temp / 'StagingArea' / 'Data' / 'Native'
        native.mkdir(parents=True, exist_ok=True)
        il2cpp_log = artifacts / 'quickcode-il2cpp.log'
        with (
            il2cpp_log.open('w', encoding='utf-8', errors='replace') as out,
            progress.following('IL2CPP: C++ and the module', il2cpp_log, timed=True),
        ):
            code = subprocess.run(
                f'"{tools / "il2cpp.exe"}" {il2cpp_arguments}',
                cwd=native,
                stdout=out,
                stderr=subprocess.STDOUT,
                check=False,
            ).returncode
        if code:
            sys.exit(f'IL2CPP failed ({code}); see {il2cpp_log}')
        module = temp / 'StagingArea' / 'Data' / 'Native' / 'Il2CppAssemblies.suprx'
        metadata = next((temp / 'StagingArea').rglob('global-metadata.dat'), None)
        if not module.exists() or metadata is None:
            sys.exit(f'IL2CPP wrote no module or metadata under {temp / "StagingArea"}')
        copy_whole(
            {
                output / 'Media' / 'Modules' / 'il2CppAssemblies.suprx': module,
                output / 'Media' / 'Metadata' / 'global-metadata.dat': metadata,
                output / 'SymbolFiles' / 'il2CppAssemblies.suprx': module,
            }
        )
        self.native_plugins(output)
        trophies.install(output, self.port)
        self.boot_config(output)
        log(f'Updated the code of {output} in {time.time() - started:.0f}s; vita.py sync uploads it')

    # ------------------------------------------------------------ locks and the command line

    @contextlib.contextmanager
    def stage_lock(self, stage=None, platform='vita', wait=0.0):
        """Every stage writes in work/, builds/ or artifacts/, which other jobs share: one pipeline at a time. Under
        lock.py run (<PREFIX>_LOCKS) or a lock.py take that <PREFIX>_HOLDER names, the caller's lock is used (a stage
        that writes the PS Vita build needs vita-build); otherwise, with take_lock, the stage takes the lock itself for
        its whole run, or stops when another job holds it. take_lock False warns instead of stopping."""
        from vitakit.downgrade import lock

        needed = 'vita-build' if platform == 'vita' or writes_vita_build(stage, platform) else 'pc-build'
        command = f'uv run -m vitakit.downgrade.lock run {needed} "<you>: <purpose>" --wait 1800 -- '
        command += 'uv run tools/downgrade/pipeline.py ...'
        here = {name for name in lock.BUILD_LOCKS if lock.ours(name)}
        if here:
            if writes_vita_build(stage, platform) and 'vita-build' not in here:
                sys.exit(f'{stage} writes the PS Vita build: run it under vita-build: {command}')
            yield
            return
        held = [
            name
            for name in lock.BUILD_LOCKS
            if lock.holder_of(name) and not lock.stale(name) and (name == needed or lock.building(name))
        ]
        if not self.take_lock:
            holders = ', '.join(f'{name} ({lock.holder_of(name)})' for name in held)
            if any(lock.process_of(name) for name in held):
                sys.exit(f'Held by another run: {holders}. Wait for it: {command}')
            if held:
                log(f'WARNING: {holders} held; unless that is this job, run: {command}')
            else:
                log('Note: not run under lock.py run, so another job could start a pipeline at the same time')
            yield
            return
        holder = f'pipeline.py {os.getpid()}: {stage}'
        lock.join_job_ending_with_this_process()
        if lock.take(needed, holder, wait, process=True) != 0:
            sys.exit(
                f'Held by another job (above). Wait for it with: {command}; a lock you took yourself with lock.py '
                f'take: set {lock.variable("HOLDER")} to its holder'
            )
        names = (lock.variable('LOCK'), lock.variable('LOCKS'))
        saved = {name: os.environ.get(name) for name in names}
        os.environ[names[0]] = needed  # this process's checks (lock.held_here) and its children see it held
        os.environ[names[1]] = ','.join(dict.fromkeys([*lock.held_here(), needed]))
        try:
            yield
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            lock.release(needed, holder)

    def parser(self):
        parser = argparse.ArgumentParser(
            description=type(self).__doc__ or __doc__, formatter_class=argparse.RawDescriptionHelpFormatter
        )
        parser.add_argument('stage', choices=self.stages)
        parser.add_argument('--platform', choices=['windows', 'vita'], default='vita')
        parser.add_argument(
            '--backend',
            choices=['mono', 'il2cpp'],
            default='mono',
            help='Windows players: il2cpp runs the code as the Vita does',
        )
        parser.add_argument('--game', type=Path, default=None)
        parser.add_argument('--version', default=self.port.target_unity, help='Unity 2018.2 patch release to target')
        parser.add_argument(
            '--scenes',
            help='build: a TEST build of only these scenes of the build settings, by name, comma-separated, into '
            'builds/<slug>-<version>[-vita]-scenes; the first scene is always in',
        )
        parser.add_argument('--development', action='store_true', help="build: Unity's development player")
        parser.add_argument(
            '--out',
            type=Path,
            help="build, package: the builder's PS Vita build folder (not --unity), instead of "
            'builds/<slug>-<version>-vita; the VPK goes beside it',
        )
        parser.add_argument('--force', action='store_true', help='quickcode: go on when the serialized types changed')
        parser.add_argument(
            '--unity',
            action='store_true',
            help='build, package: the PS Vita player built by the Unity editor, into '
            'builds/<slug>-<version>-vita-unity (a port with [setup] vita = "builder")',
        )
        return parser

    def main(self, argv=None):
        parser = self.parser()
        args = parser.parse_args(argv)
        args.game = args.game or common.default_game()
        ignored = [
            option
            for option, given, stages in (
                ('--scenes', args.scenes, ('build',)),
                ('--development', args.development, ('build',)),
                ('--out', args.out, ('build', 'package')),
                ('--force', args.force, ('quickcode',)),
                ('--unity', args.unity, ('build', 'package')),
                ('--backend il2cpp', args.backend == 'il2cpp', ('build',)),
            )
            if given and args.stage not in stages
        ]
        editor_build = args.stage == 'build' and (
            args.unity
            or common.vita_build_mode() != 'builder'
            or args.platform != 'vita'
            or args.version != self.port.target_unity
        )
        if args.out and (args.unity or args.platform != 'vita' or editor_build):
            ignored.append("--out (the builder's PS Vita build only)")
        if args.backend == 'il2cpp' and args.platform == 'vita':
            ignored.append('--backend il2cpp (the PS Vita build is IL2CPP only)')
        if args.platform == 'windows' and args.stage in ('package', 'quickcode'):
            ignored.append(f'--platform windows ({args.stage} is PS Vita only)')
        if ignored:
            parser.error(f'{args.stage} does not take {", ".join(ignored)}')
        build_switches(args.platform)  # stops on a value a switch doesn't take, before any stage starts
        if not args.version.startswith('2018.2.'):
            parser.error('the compatibility rules are written for Unity 2018.2')
        with self.stage_lock(args.stage, args.platform):
            self.check_game(args.game)
            self.run_stage(args)

    def run_stage(self, args):
        """One stage of the command line; a port adds any custom stages here."""
        rip_dir = self.work / f'rip-{args.version}'
        if args.stage == 'rip':
            self.rip(args.game, rip_dir, args.version)
        if args.stage == 'code':
            out = rewritten_folder(args.version, args.platform)
            sys.exit(self.rewrite_assemblies(self.managed(args.game), out, args.version, args.platform))
        if args.stage == 'loadcheck':
            sys.exit(1 if self.load_check(args.version) else 0)
        if args.stage == 'link':
            sys.exit(self.link_check(args.version, args.platform))
        project = project_folder(args.version, args.platform)
        if args.stage == 'project':
            self.assemble(rip_dir, project, args.version, args.game, args.platform)
        builder = common.vita_build_mode() == 'builder'
        # The builder makes the PS Vita player of the target version; anything else needs the editor.
        unity = args.unity or not builder or args.platform != 'vita' or args.version != self.port.target_unity
        if args.stage == 'build' and not unity and (args.scenes or args.development):
            sys.exit('--scenes and --development are for the editor build: add --unity')
        if args.stage == 'build' and not unity:
            self.build_editor_free(args.version, out=args.out)
        elif args.stage == 'build':
            editor_build = builder and args.unity
            output = build_folder(args.platform, args.backend, bool(args.scenes), args.version, unity=editor_build)
            player = output if args.platform == 'vita' else output / common.player_exe()
            scenes = [name.strip() for name in args.scenes.split(',') if name.strip()] if args.scenes else None
            self.build(project, args.version, player, args.platform, args.backend, args.development, scenes)
            if args.platform == 'windows':
                # The Steam wrapper is stubbed (stubbed_on), so nothing starts steam_api; an appid file left by an
                # older build would let it sign in to Steam if the real wrapper came back.
                (output / 'steam_appid.txt').unlink(missing_ok=True)
        if args.stage == 'package':
            package_vita(args.out or build_folder('vita', version=args.version, unity=builder and args.unity))
        if args.stage == 'quickcode':
            self.quick_code(args.version, args.game, args.force)
