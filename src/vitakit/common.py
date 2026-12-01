"""Paths, constants and small helpers shared by the downgrade pipeline, its rule modules, setup and the console
tools: the generic part of what each port's tools/downgrade/common.py held.

The names are generic with the signatures port tools expect, so a port's modules import
`from vitakit.common import ...` (or `from vitakit import common`). Game-specific identity (env prefix, executable,
work/build folder names, Steam app ID) comes from the port's port.toml (vitakit.port); downloaded tools live in the
shared home (vitakit.home.HOME), not in <repo>/tools/external.

The names that depend on the port (ROOT, WORK, BUILDS, ARTIFACTS, HERE, DEFAULT_GAME, TARGET, SOURCE_VERSION,
STEAM_GAME, GOG_GAME, STEAM_APP_ID, VITA_HOST, SCAN_CACHE, MAX_ROOT) are read from port.toml when first used, so
importing this module works outside a port (setup's adopt, the tests); `from vitakit.common import WORK` reads it then.
"""

import concurrent.futures
import contextlib
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import NamedTuple

import truststore
from rich.text import Text

from vitakit import home, port
from vitakit.downgrade import progress

# Every download checks TLS with Windows' certificate store, which fetches missing root certificates
# on demand. Python's own copy of the store lacks them on a fresh Windows (archive.org's, for one).
truststore.inject_into_ssl()


def no_crash_dialogs():
    """Turn off Windows' crash dialogs for this process and the tools it starts, which inherit its error mode: a tool
    that crashes then exits, and its error goes to its log and the build's output. Without this, a crash such as
    il2cpp.exe's unhandled PathTooLongException (see MAX_ROOT) shows "has stopped working" and the build waits behind
    the dialog."""
    if sys.platform == 'win32':
        import ctypes

        kernel32 = ctypes.windll.kernel32
        # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX
        kernel32.SetErrorMode(kernel32.GetErrorMode() | 0x0001 | 0x0002)


no_crash_dialogs()


# ---------------------------------------------------------------- the environment


def registry_env(name, scope):
    """A variable as stored for the user ('user') or the machine ('machine'), or None."""
    if sys.platform != 'win32':
        return None
    import winreg

    key, path = (
        (winreg.HKEY_CURRENT_USER, 'Environment')
        if scope == 'user'
        else (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment')
    )
    try:
        with winreg.OpenKey(key, path) as handle:
            value, kind = winreg.QueryValueEx(handle, name)
    except OSError:
        return None
    return os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value


def effective_env(process, user, machine):
    """The value a variable has for the tools, and whether a new shell is needed to see it: (value, stale)."""
    if process:
        return process, False
    value = user or machine
    return value, bool(value)


def env(name):
    """(value, stale) of a variable: from this process, else as set for new shells (stale), since a shell
    opened before setup set it does not have it yet."""
    return effective_env(os.environ.get(name), registry_env(name, 'user'), registry_env(name, 'machine'))


def setting(name):
    """A variable's value for the tools (env), or ''."""
    return env(name)[0] or ''


def vita_sdk():
    """The PS Vita SDK's folder (its host_tools and target): SCE_PSP2_SDK_DIR, from this process, else as set for the
    user or the machine; else <HOME>/psp2-sdk/sdk, where setup puts the SDK it downloads. Never a drive's root: the
    builder, the native plugin's build and the console tools all take it from here."""
    return Path(setting('SCE_PSP2_SDK_DIR') or home.HOME / 'psp2-sdk' / 'sdk')


def powershell_env(**extra):
    """The environment for Windows PowerShell (powershell.exe), with no PSModulePath. Started from PowerShell 7
    (pwsh), this process inherits pwsh's PSModulePath, which lists PowerShell 7's modules first; Windows
    PowerShell then fails to load its own Microsoft.PowerShell.Security and Management modules, so
    Get-AuthenticodeSignature and Start-Process are missing. Without the variable it builds its
    default module path."""
    environment = {key: value for key, value in os.environ.items() if key.upper() != 'PSMODULEPATH'}
    return {**environment, **extra}


# ---------------------------------------------------------------- the port and its folders

KIT = Path(__file__).resolve().parent  # src/vitakit
EDITORS = home.EDITORS
# Steam's default install folder; a game's folder is <STEAM>/steamapps/common/<port.toml's steam_folder>.
STEAM = Path(r'C:\Program Files (x86)\Steam')
# The folder GOG installs games in by default; a game's is <GOG_GAMES>/<port.toml's gog_folder>.
GOG_GAMES = Path(r'C:\GOG Games')
# The newest 2018.2 release whose PS Vita build module is known to exist; port.toml's [target] unity overrides it.
DEFAULT_TARGET = '2018.2.19f1'


def current_port():
    """The port this process runs for (vitakit.port.current())."""
    return port.current()


def _port_value(name):
    """The value of one of the port-dependent module names (see the module's docstring)."""
    p = current_port()
    values = {
        'ROOT': lambda: p.root,
        'TOOLS': lambda: p.tools,
        'HERE': lambda: p.tools / 'downgrade',
        'WORK': lambda: p.work,
        'BUILDS': lambda: p.builds,
        'ARTIFACTS': lambda: p.artifacts / 'downgrade',
        'SCAN_CACHE': lambda: p.work / 'scan-cache',
        'STEAM_GAME': lambda: STEAM / 'steamapps' / 'common' / p.game.steam_folder,
        'GOG_GAME': lambda: GOG_GAMES / p.game.gog_folder if p.game.gog_folder else None,
        'DEFAULT_GAME': default_game,
        'TARGET': lambda: p.target_unity,
        'SOURCE_VERSION': lambda: p.game.source_unity,
        'STEAM_APP_ID': lambda: p.game.steam_app_id,
        'VITA_HOST': lambda: vita_host_setting()[1] or '',
        'MAX_ROOT': max_root,
        'SLUG': lambda: p.game.slug,
    }
    return values[name]()


_PORT_NAMES = {
    'ROOT',
    'TOOLS',
    'HERE',
    'WORK',
    'BUILDS',
    'ARTIFACTS',
    'SCAN_CACHE',
    'STEAM_GAME',
    'GOG_GAME',
    'DEFAULT_GAME',
    'TARGET',
    'SOURCE_VERSION',
    'STEAM_APP_ID',
    'VITA_HOST',
    'MAX_ROOT',
    'SLUG',
}


def __getattr__(name):
    if name in _PORT_NAMES:
        return _port_value(name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def player_exe():
    """The Windows player's executable the pipeline builds: [downgrade] player_exe, else the game's executable."""
    p = current_port()
    return p.section('downgrade').get('player_exe', p.game.exe)


def default_game():
    """The game installation the pipeline reads (--game overrides it): <PREFIX>_GAME for another install folder,
    else Steam's default folder, else GOG's when only that one has the game (port.toml's gog_folder)."""
    p = current_port()
    if game := setting(p.env_name('GAME')):
        return Path(game)
    steam = _port_value('STEAM_GAME')
    gog = _port_value('GOG_GAME')
    return next((g for g in (steam, gog) if g is not None and (g / p.game.exe).exists()), steam)


# ---------------------------------------------------------------- where the stages put their output


def vita_suffix(platform):
    return '-vita' if platform == 'vita' else ''


def rewritten_folder(version, platform):
    """work/assemblies-<version>[-vita]: the code stage's rewritten assemblies. Set [downgrade]
    assemblies_suffix = false to omit the -vita suffix."""
    suffix = vita_suffix(platform) if current_port().section('downgrade').get('assemblies_suffix', True) else ''
    return current_port().work / f'assemblies-{version}{suffix}'


def project_folder(version, platform):
    """work/<slug>-<version>[-vita]: the project stage's Unity project."""
    return current_port().work / f'{current_port().game.slug}-{version}{vita_suffix(platform)}'


def build_folder(platform, backend='mono', scenes=False, version=None, unity=False):
    """builds/<slug>-<version>[-vita[-unity]][-il2cpp][-scenes]: a player built by the pipeline's build (a Windows
    player is the game's exe in it); scenes: a test build of some scenes (build --scenes); unity: a PS Vita player
    the editor built (build --unity), kept apart from the one the builder makes."""
    version = version or current_port().target_unity
    il2cpp = '-il2cpp' if platform == 'windows' and backend == 'il2cpp' else ''
    editor = '-unity' if platform == 'vita' and unity else ''
    slug = current_port().game.slug
    variant = f'{vita_suffix(platform)}{editor}{il2cpp}{"-scenes" if scenes else ""}'
    return current_port().builds / f'{slug}-{version}{variant}'


def build_incomplete(build: Path) -> Path:
    """<build>.incomplete, beside a PS Vita build folder: the builder writes it before its first write into the folder
    and removes it when the build is whole. While it is there, package and vita.py's install,
    sync and seed refuse the folder. A builder that writes none leaves every build complete."""
    return build.with_name(build.name + '.incomplete')


# ---------------------------------------------------------------- shared tools (vitakit.home.HOME)

# Where each port kept its downloaded tools before the kit; ports still read EXTERNAL / '<tool>' in places that
# have not moved to the named constants below. It is the shared home now.
EXTERNAL = home.HOME
USCSANDBOX_COMMIT = '563391b849116de5d470420cc0e3f1bc6a4b6157'
USCSANDBOX_SHA256 = '05459f727bd591cd588b1b4d3baa8d8c0b0b8bf4ad3990e7f1f1a187594f9c82'  # its GitHub zip
# Mono.Cecil, which the assembly rewriter, StubAssembly and the probe's injector are built with: the NuGet
# release of the version Unity 2020.3's Unity.Cecil.dll forks (0.10.0-beta6). The rewritten assemblies
# are byte-identical to those made with Unity.Cecil; later releases write them differently.
CECIL_VERSION = '0.10.0-beta6'
CECIL_SHA256 = 'fcfeb1c90073641fc56c21409af5d6499d28be691bf19c87bb9b90afe6d015cb'  # the .nupkg
CECIL = home.tool(f'mono.cecil-{CECIL_VERSION}') / 'Mono.Cecil.dll'
CECIL_URL = f'https://api.nuget.org/v3-flatcontainer/mono.cecil/{CECIL_VERSION}/mono.cecil.{CECIL_VERSION}.nupkg'
ASSETRIPPER_VERSION = '2.0.0'
ASSETRIPPER = home.tool(f'assetripper-{ASSETRIPPER_VERSION}') / 'AssetRipper.GUI.Free.exe'


def custom_assetripper():
    """The port's own AssetRipper executable ([paths] assetripper in port.toml, relative to the port root unless
    absolute), or None when the port uses the kit's stock ASSETRIPPER."""
    try:
        p = current_port()
    except port.PortNotFound:
        return None
    configured = p.section('paths').get('assetripper')
    if not configured:
        return None
    target = Path(configured)
    return target if target.is_absolute() else p.root / target


def assetripper():
    """The AssetRipper executable for this port: [paths] assetripper when set, else the kit's stock ASSETRIPPER."""
    return custom_assetripper() or ASSETRIPPER


# The .NET 8 SDK USCSandbox and the builder's type model generator run on, from Microsoft's zip.
DOTNET_VERSION = '8.0.425'
DOTNET = home.tool(f'dotnet-{DOTNET_VERSION}')
CSC = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Microsoft.NET' / 'Framework64' / 'v4.0.30319' / 'csc.exe'
# vita-parse-core, which vita.py's crashes --pull reads core dumps with, at a pinned commit.
PARSE_CORE_COMMIT = '644b5f081c5f3c9b205180793ab8f4209dfd9d97'
PARSE_CORE_SHA256 = '5b81bf0d6e05df282e1189b7c0e7bc9ffd3005655b2d2d1d6787747ac66bc96a'  # its GitHub zip
PARSE_CORE = home.tool(f'vita-parse-core-{PARSE_CORE_COMMIT[:12]}')
# unigate removes the license checks of 2017.x to 2018.2.x editors (https://github.com/xob0t/unigate).
UNIGATE_COMMIT = 'e16b3b08915d33efbe946033765cd62b37b8c660'
UNIGATE = (
    f'https://raw.githubusercontent.com/xob0t/unigate/{UNIGATE_COMMIT}/unigate.py',
    '38beb74c472fb47a28e471790f306151e6031c6a59db4fb9477a0b51c6f81c2e',
)
UNIGATE_SCRIPT = home.tool(f'unigate-{UNIGATE_COMMIT[:12]}') / 'unigate.py'
SEVEN_ZIP_VERSION = '26.04'
SEVEN_ZIP = home.tool(f'7-zip-{SEVEN_ZIP_VERSION}') / '7z.exe'
# vgmstream (command-line audio decoder, for ports that decode FMOD/custom audio banks).
VGMSTREAM_VERSION = 'r2117'
VGMSTREAM_URL = f'https://github.com/vgmstream/vgmstream/releases/download/{VGMSTREAM_VERSION}/vgmstream-win64.zip'
VGMSTREAM_SHA256 = '6c4a8a3813864fefed081bbd337dbc0ad93bf88e0b92f5db98d7ab258b22dc6c'
VGMSTREAM_CLI_SHA256 = '29df08c557ada8269c92a6abfe3886ad2f65849b0b26ba78a0819b363bbc5b85'
VGMSTREAM = home.tool(f'vgmstream-{VGMSTREAM_VERSION}') / 'vgmstream-cli.exe'
# Where setup keeps the installers it downloads while it runs (--keep-downloads keeps them after).
DOWNLOADS = home.tool('downloads')


def uscsandbox_folder(patch_digest=''):
    """<HOME>/uscsandbox-<commit>[-<patches>]: USCSandbox's source at the pinned commit, built with a set of patches
    (shader_rules.uscsandbox), one folder per set so ports with different patches don't rebuild each other's."""
    return home.tool(f'uscsandbox-{USCSANDBOX_COMMIT[:12]}' + (f'-{patch_digest[:12]}' if patch_digest else ''))


def vita_host_setting():
    """(variable, value) of the PS Vita's address on the network (VitaShell's FTP server, vitacompanion's command
    server): <PREFIX>_VITA_HOST, then VITA_HOST (shared across ports), then any optional [vita] host_fallbacks
    environment variables in port.toml; (None, None) without any."""
    p = current_port()
    fallbacks = p.section('vita').get('host_fallbacks', ())
    for name in (p.env_name('VITA_HOST'), 'VITA_HOST', *fallbacks):
        if value := setting(name):
            return name, value
    return None, None


def vita_host():
    """The console's address; stops with what to set without one. Only the console tools need it."""
    _, value = vita_host_setting()
    if not value:
        sys.exit(f"Set {current_port().env_name('VITA_HOST')} to the PS Vita's address on the network.")
    return value


def log(message):
    progress.console.print(Text.assemble((time.strftime('[%H:%M:%S]'), 'dim'), ' ', str(message)))


def run(name, command=None, log_name=None, env=None):
    """Run a tool under a progress step called name, its output in artifacts/downgrade/tools/<log_name>.log
    (default: the tool's own name); stops with the log's end if it fails.

    run(command) and run(command, env): the plain form that logs the command line and streams the tool's output to the
    terminal; stops (CalledProcessError) if it fails."""
    if not isinstance(name, str):  # run(command[, env])
        command, env = name, command if isinstance(command, dict) else env
        log(' '.join(str(c) for c in command))
        subprocess.run([str(c) for c in command], check=True, env=env)
        return
    log_path = _port_value('ARTIFACTS') / 'tools' / f'{log_name or Path(str(command[0])).stem}.log'
    progress.run(name, command, log_path, env=env)


# ---------------------------------------------------------------- Unity


def editor_folder(version):
    """The installed editor's Editor folder (setup installs it there)."""
    return EDITORS / version / 'Editor'


def unity_files(version):
    """Where setup extracts, without installing anything, the parts of Unity's editor and PS Vita module installers
    the pipeline and the editor-free build read (laid out as the editor's folder): <HOME>/unity-<version>."""
    return home.tool(f'unity-{version}')


def editor_data(version):
    """Unity's Editor/Data folder: the files setup extracted from Unity's installers, or else an installed editor's
    (the same files). A port that builds its PS Vita player with the editor ([setup] vita = "editor") reads the
    installed editor's first, as it did."""
    extracted = unity_files(version) / 'Editor' / 'Data'
    installed = editor_folder(version) / 'Data'
    if vita_build_mode() == 'editor' and installed.exists():
        return installed
    return extracted if extracted.exists() else installed


def editor_exe(version):
    return editor_folder(version) / 'Unity.exe'


def vita_build_mode():
    """How the port builds its PS Vita player: 'builder' (tools/builder, from Unity's extracted files; the editor for
    build --unity) or 'editor' (always the editor with its PS Vita module), from port.toml's [setup] vita."""
    try:
        return current_port().section('setup').get('vita', 'builder')
    except port.PortNotFound:
        return 'builder'


# Windows' path limit: 260 characters with the terminating NUL, which Unity 2018.2's il2cpp.exe and UnityLinker.exe
# (.NET Framework programs) are held to whatever Windows' LongPathsEnabled says. Past it they throw
# PathTooLongException ("The specified output path is too long to write generated files").
MAX_PATH = 259
# The deepest file a build writes below the repository's folder, per target, in UTF-16 units (default 137 for a
# PS Vita project; IL2CPP's object cache is under 120, the builder's generated C++ under 100). Unity's own files live
# in the shared home and are checked by il2cpp_paths_too_long. port.toml's [paths] longest overrides this per target.
LONGEST_BUILD_PATH = {'vita': 137}


def path_length(path):
    """A path's length as Windows counts it: UTF-16 code units (a character outside the BMP is two)."""
    return len(str(path).encode('utf-16-le', errors='surrogatepass')) // 2


def long_paths_enabled():
    """Whether Windows' LongPathsEnabled is on (Python and .NET 8 programs then open longer paths)."""
    if sys.platform != 'win32':
        return True
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\FileSystem') as handle:
            return winreg.QueryValueEx(handle, 'LongPathsEnabled')[0] == 1
    except OSError:
        return False


def max_root(targets=None):
    """The longest the repository's folder may be to build the targets ('vita', 'windows', 'il2cpp'; None: every
    target port.toml lists), or None when nothing limits it. [paths] long_paths_off adds the game's deepest export
    file while Windows' long paths are off."""
    paths = current_port().section('paths')
    longest = {**LONGEST_BUILD_PATH, **paths.get('longest', {})}
    deepest = [depth for target, depth in longest.items() if targets is None or target in targets]
    if paths.get('long_paths_off') and not long_paths_enabled():
        deepest.append(paths['long_paths_off'])
    return MAX_PATH - 1 - max(deepest) if deepest else None


def root_too_long(targets=None, extracting=False, root=None):
    """What to tell the user when the repository's folder is too deep to build the targets, or ''. targets: as
    max_root; root: another folder than the port's (e.g. a worktree or a test). Unity's files are in the shared home,
    not the repository, so extracting no longer matters: il2cpp_paths_too_long checks them."""
    del extracting
    root = Path(root) if root else _port_value('ROOT')
    limit = max_root(targets)
    length = path_length(root)
    if limit is None or length <= limit:
        return ''
    return (
        f"This folder's path is {length} characters long:\n  {root}\n"
        f"The build needs {limit} or fewer: Unity 2018.2 and its IL2CPP can't open files with a longer path. "
        rf'Move the whole folder to a shorter one, such as %USERPROFILE%\{current_port().game.slug}, and run '
        'uv run build.py there.'
    )


def il2cpp_paths_too_long(version, vita=True):
    """What to tell the user when a file IL2CPP reads from Unity's files (its own tree and the PS Vita plugin's
    libil2cpp, which it hashes before it compiles) has a path over MAX_PATH characters, or ''. Unity's files are under
    the user's profile (the shared home, or an installed editor), so a very long user name could do it."""
    data = editor_data(version)
    trees = [data / 'il2cpp', *([data / 'PlaybackEngines' / 'PSP2Player' / 'Tools' / 'il2cpp'] if vita else [])]
    files = (p for tree in trees if tree.exists() for p in tree.rglob('*') if p.is_file())
    longest = max(files, key=path_length, default=None)
    if longest is None or path_length(longest) <= MAX_PATH:
        return ''
    return (
        f"IL2CPP can't open files with a path over {MAX_PATH} characters, and this one has {path_length(longest)}:\n"
        f'  {longest}\nSet VITA_PORT_KIT_HOME to a shorter folder and run setup again (Unity files go there), or '
        f'install the editor to a shorter folder than {EDITORS}.'
    )


def memory_gb():
    """(total, available) physical memory in GB."""
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [
            ('dwLength', ctypes.c_ulong),
            ('dwMemoryLoad', ctypes.c_ulong),
            ('ullTotalPhys', ctypes.c_ulonglong),
            ('ullAvailPhys', ctypes.c_ulonglong),
            ('ullTotalPageFile', ctypes.c_ulonglong),
            ('ullAvailPageFile', ctypes.c_ulonglong),
            ('ullTotalVirtual', ctypes.c_ulonglong),
            ('ullAvailVirtual', ctypes.c_ulonglong),
            ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
        ]

    status = Status()
    status.dwLength = ctypes.sizeof(Status)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    return status.ullTotalPhys / 2**30, status.ullAvailPhys / 2**30


# ---------------------------------------------------------------- downloads


def download(url, destination: Path, digest: str | None):
    """Download url to destination and check its hash: SHA-256, SHA-1 for a 40-digit pin (archive.org
    lists only SHA-1 and MD5 for an item's files) or SHA-512 for a 128-digit one (Microsoft lists only
    SHA-512 for .NET's files). A file already there with that hash is kept.
    Timeouts, dropped connections and server errors are retried a few times. Stops on a mismatch
    and leaves nothing behind. digest None: a file its publisher updates in place, which the caller
    checks another way (its signature)."""
    algorithm = hash_algorithm(digest)
    if digest and destination.exists() and file_hash(destination, algorithm) == digest:
        return destination
    import http.client
    import urllib.error

    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + '.part')
    log(f'Downloading {url}')
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            fetch(url, part)
            break
        except (OSError, http.client.HTTPException) as error:
            permanent = isinstance(error, urllib.error.HTTPError) and error.code < 500 and error.code != 429
            if permanent or attempt == DOWNLOAD_ATTEMPTS:
                part.unlink(missing_ok=True)
                sys.exit(f'{url}: {error}' + ('' if permanent else '. Check the connection and run it again.'))
            wait = 5 * 2 ** (attempt - 1)
            log(f'  {error}; trying again in {wait} s ({attempt} of {DOWNLOAD_ATTEMPTS} attempts failed)')
            time.sleep(wait)
    actual = file_hash(part, algorithm)
    if digest and actual != digest:
        part.unlink()
        sys.exit(
            f'{url}: {algorithm.upper()} {actual}, expected {digest}. The download is corrupt or not the pinned file.'
        )
    part.replace(destination)
    return destination


DOWNLOAD_ATTEMPTS = 5
USER_AGENT = 'vita-port-kit'


def hash_algorithm(digest):
    """The hash a pin is in, by its length: SHA-1 (40 digits), SHA-512 (128), else SHA-256."""
    return {40: 'sha1', 128: 'sha512'}.get(len(digest or ''), 'sha256')


def fetch(url, part: Path):
    """One download attempt: url into part, from the start."""
    import urllib.request

    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response, part.open('wb') as out:
        total = int(response.headers.get('Content-Length') or 0) or None
        with progress.step(f'Downloading {url.rsplit("/", 1)[-1]}', total=total, eta=True, count='MB') as step:
            while chunk := response.read(1 << 20):
                out.write(chunk)
                step.advance(len(chunk))


def split_at_dashes(argv):
    """(the words before '--', the words after it): a tool's own options, and those it passes on."""
    if '--' not in argv:
        return list(argv), []
    split = argv.index('--')
    return argv[:split], argv[split + 1 :]


def number(text: str):
    """A number as the probe logs it, with a decimal point or (in some locales) a comma."""
    return float(text.replace(',', '.'))


def file_hash(path: Path, algorithm='sha256'):
    digest = hashlib.new(algorithm)
    with path.open('rb') as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def mono_cecil():
    """Mono.Cecil.dll at CECIL_VERSION, fetched from NuGet on first use."""
    if not CECIL.exists():
        import tempfile
        import zipfile

        with tempfile.TemporaryDirectory() as temp:
            package = download(CECIL_URL, Path(temp) / 'mono.cecil.nupkg', CECIL_SHA256)
            with zipfile.ZipFile(package) as archive:
                data = archive.read('lib/net40/Mono.Cecil.dll')
        CECIL.parent.mkdir(parents=True, exist_ok=True)
        part = CECIL.with_name(CECIL.name + '.part')
        part.write_bytes(data)
        replace_path(part, CECIL)
    return CECIL


def vgmstream():
    """vgmstream-cli.exe at VGMSTREAM_VERSION in the shared home, downloaded and extracted on first use."""
    if not VGMSTREAM.exists():
        import shutil
        import tempfile
        import zipfile

        target = VGMSTREAM.parent
        with tempfile.TemporaryDirectory() as temp:
            archive = download(VGMSTREAM_URL, Path(temp) / 'vgmstream-win64.zip', VGMSTREAM_SHA256)
            partial = target.with_name(target.name + '.part')
            if partial.exists():
                shutil.rmtree(partial)
            partial.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive) as handle:
                handle.extractall(partial)
            if not (partial / VGMSTREAM.name).exists():
                shutil.rmtree(partial, ignore_errors=True)
                sys.exit(f'vgmstream: the archive has no {VGMSTREAM.name}')
            if target.exists():
                shutil.rmtree(target)
            replace_path(partial, target, attempts=20)
    return VGMSTREAM


# ---------------------------------------------------------------- files


def remove_tree(folder: Path):
    """Delete a folder or a file, read-only files included (Git's object files, for one). A link (a
    symbolic link or a junction) is removed, never what it points to. A file another program holds (an
    antivirus scan, a process still exiting) is tried again for a few seconds, then left. Returns
    (bytes deleted, files left)."""
    if is_link(folder):
        return (0, []) if remove_path(folder, os.rmdir if folder.is_dir() else os.remove) else (0, [folder])
    if not folder.is_dir():
        size = folder.lstat().st_size
        return (size, []) if remove_path(folder, os.remove) else (0, [folder])
    deleted, left, folders = 0, [], []
    for top, names, files in os.walk(folder):
        root = Path(top)
        folders.append(root)
        for name in [n for n in names if is_link(root / n)]:
            names.remove(name)  # not into it
            if not remove_path(root / name, os.rmdir):
                left.append(root / name)
        for name in files:
            path = root / name
            size = path.lstat().st_size
            if remove_path(path, os.remove):
                deleted += size
            else:
                left.append(path)
    for path in reversed(folders):
        remove_path(path, os.rmdir)  # stays when a file in it does
    return deleted, left


def is_link(path: Path):
    return path.is_symlink() or path.is_junction()


DELETING = '.deleting'


def delete(path: Path):
    """Delete a folder or a file whole, or leave it whole: it is first renamed to <name>.deleting, which
    Windows refuses while a program has a file in it open, so a tool is never left half there for the
    next run to trust. finish_deleting clears what an interrupted run left. Returns (bytes deleted,
    paths left)."""
    if is_link(path) or not path.exists():
        return remove_tree(path) if is_link(path) else (0, [])
    renamed = path.with_name(path.name + DELETING)
    if renamed.exists() or is_link(renamed):
        remove_tree(renamed)
    if not remove_path(path, lambda p: os.rename(p, renamed)):
        return 0, [path]
    return remove_tree(renamed)


def finish_deleting(*folders: Path):
    """Delete the <name>.deleting an interrupted delete left in these folders."""
    for folder in folders:
        if folder.is_dir():
            for path in folder.glob('*' + DELETING):
                remove_tree(path)


REMOVE_ATTEMPTS = 6  # half a second apart


def remove_path(path: Path, function):
    import stat

    for attempt in range(REMOVE_ATTEMPTS):
        try:
            function(path)
        except FileNotFoundError:
            return True
        except PermissionError:
            with contextlib.suppress(OSError):
                os.chmod(path, stat.S_IWRITE)
            if attempt:
                time.sleep(0.5)
        except OSError:  # a folder that still has files
            return False
        else:
            return True
    return False


def replace_path(source: Path, target: Path, attempts=REMOVE_ATTEMPTS):
    """os.replace, tried again on PermissionError as remove_path does: on Windows a file or folder just
    written (Defender or the indexer reading it) or a target open elsewhere without delete sharing refuses
    the rename for a moment. Raises the last error when it never goes through."""
    for attempt in range(attempts):
        try:
            os.replace(source, target)
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.5)
        else:
            return


def github_source(repository, commit, digest, folder: Path):
    """A GitHub repository's files at a pinned commit, from its zip archive, into folder (replaced)."""
    import tempfile
    import zipfile

    with tempfile.TemporaryDirectory() as temp:
        archive = download(f'https://github.com/{repository}/archive/{commit}.zip', Path(temp) / 'source.zip', digest)
        if folder.exists() and remove_tree(folder)[1]:  # a Git clone, from earlier versions of the tools
            sys.exit(f'Could not delete {folder}: a program has files in it open. Close it and run this again.')
        with zipfile.ZipFile(archive) as handle:
            for member in handle.infolist():
                name = member.filename.split('/', 1)[1]  # below the archive's top folder
                if name and not member.is_dir():
                    target = folder / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(handle.read(member))
    return folder


def apply_patch(patch: Path, folder: Path):
    """Apply a unified diff (git diff's output; the lines before its first file are a comment) to the
    files in folder. Each hunk must match at the line its header names. Lines are compared without
    their line ending, and each file keeps its own."""
    lines = patch.read_text(encoding='utf-8').splitlines()
    i = 0
    while i < len(lines):
        if not lines[i].startswith('--- '):
            i += 1
            continue
        path = folder / lines[i + 1].removeprefix('+++ b/')
        i += 2
        text = path.read_bytes().decode('utf-8')
        newline = '\r\n' if '\r\n' in text else '\n'
        source = re.split(r'\r?\n', text)
        patched, done = [], 0  # done: the source lines already copied or replaced
        while i < len(lines) and lines[i].startswith('@@'):
            header = re.match(r'@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@', lines[i])
            start, old_count, new_count = int(header[1]), int(header[2] or 1), int(header[3] or 1)
            i += 1
            old, new = [], []
            while len(old) < old_count or len(new) < new_count:
                kind, body = lines[i][:1] or ' ', lines[i][1:]
                i += 1
                if kind != '+':
                    old.append(body)
                if kind != '-':
                    new.append(body)
            first = start - 1 if old_count else start
            if source[first : first + len(old)] != old:
                sys.exit(f'{patch.name}: a hunk does not match {path} at line {start}.')
            patched += source[done:first] + new
            done = first + len(old)
        path.write_bytes(newline.join(patched + source[done:]).encode('utf-8'))


# ---------------------------------------------------------------- Unity's YAML and .meta files

# A .shader file's name line, after any leading // comments.
SHADER_NAME = re.compile(r'(?:\s*//[^\n]*\n)*\s*Shader\s+"([^"]+)"')

# Serialized YAML assets with one main object, which Unity names after the file (m_Name) ...
NATIVE_ASSETS = {
    '.asset',
    '.anim',
    '.mat',
    '.prefab',
    '.controller',
    '.overrideController',
    '.mixer',
    '.playable',
    '.physicsMaterial2D',
    '.fontsettings',
    '.guiskin',
    '.renderTexture',
}
# ... and with scenes, every serialized YAML file of a project: what can reference other files by GUID.
YAML_FILES = NATIVE_ASSETS | {'.unity'}


def require(match, path, what):
    """match, or stop with the file's name when a rule's pattern found nothing in it."""
    if match is None:
        sys.exit(f'{path}: no {what}; the export changed, or the rule reads this file wrong')
    return match


def game_data(game: Path) -> Path:
    """The game's <name>_Data folder."""
    data = next(game.glob('*_Data'), None)
    if data is None:
        variable = current_port().env_name('GAME')
        sys.exit(f'No <name>_Data folder in {game}: is that the game folder? (--game, {variable})')
    return data


def meta_guid(meta: Path):
    """The GUID a .meta file gives its asset, or None."""
    match = re.search(r'^guid: ([0-9a-f]{32})', meta.read_text(encoding='utf-8'), re.MULTILINE)
    return match.group(1) if match else None


def meta_of(path: Path) -> Path:
    """The .meta file of an asset or folder (with_suffix would cut a name with dots)."""
    return path.with_name(path.name + '.meta')


def guid_for(kind, name):
    """A GUID that is the same on every run, for a generated asset of a kind and name."""
    return hashlib.md5(f'{kind}:{name}'.encode()).hexdigest()


def stable_meta(kind, name, importer):
    folder = 'folderAsset: yes\n' if kind == 'folder' else ''
    return f'fileFormatVersion: 2\nguid: {guid_for(kind, name)}\n{folder}{importer}:\n  userData:\n'


def folder_meta(folder: Path):
    """{.meta path: content} of a generated folder."""
    return {meta_of(folder): stable_meta('folder', folder, 'DefaultImporter').encode()}


# ---------------------------------------------------------------- scanning the export

LINK = 'link'  # walk(links=True)'s entry for a symbolic link or junction


def walk(folder: Path, links=False):
    """{path relative to folder: (size, modification time in ns) of a file, or None for a folder} of
    everything under folder. One directory listing per folder: on Windows a listing has every file's
    size and time, so no file is opened or stat'ed (a second for the export's 185,000 paths, where
    rglob with a stat of each took 13). links: a symbolic link or junction is one entry, LINK, and
    walk doesn't go into it (for a folder that will be deleted from: is_dir(follow_symlinks=False)
    is true for a junction, and deleting what is under one deletes its target's files)."""
    found, folders = {}, [Path()]
    while folders:
        relative = folders.pop()
        with os.scandir(folder / relative) as entries:
            for entry in entries:
                path = relative / entry.name
                if links and (entry.is_symlink() or entry.is_junction()):
                    found[path] = LINK
                elif entry.is_dir(follow_symlinks=False):
                    found[path] = None
                    folders.append(path)
                else:
                    stat = entry.stat(follow_symlinks=False)
                    found[path] = (stat.st_size, stat.st_mtime_ns)
    return found


@functools.cache
def listing(folder: Path):
    """walk(folder), once per run: for folders that don't change while the tools run (the export)."""
    return walk(folder)


SCAN_THREADS = 16
# Processes for a scan whose function is CPU work rather than reading (scan's processes=True): Python's threads run
# one at a time. A core is left for the rest of the PC.
SCAN_PROCESSES = max(1, min(8, (os.cpu_count() or 2) - 1))
# A scan with at least this many files to read shows a bar.
SCAN_BAR = 500


def tools_code(path):
    """Whether a function's source file is the tools' own: the kit's, or one in the port's tools/downgrade (as
    before, its own folder only)."""
    path = Path(path).resolve()
    if path.parent == KIT or KIT in path.parents:
        return True
    with contextlib.suppress(port.PortNotFound):
        return path.parent == current_port().tools / 'downgrade'
    return False


def code_fingerprint(function, seen=None):
    """What a function computes, as text that is the same on every run: its bytecode and that of the
    code it defines (lambdas, comprehensions), the names and constants they use, the values of plain
    types (numbers, strings, patterns, collections of them) it reads from its module or its closure,
    and the same of the tools' own functions it calls (tools_code). Not what it reaches through other objects."""
    seen = set() if seen is None else seen
    if id(function) in seen:
        return ''
    seen.add(id(function))
    parts, names = [], set()

    def code(c):
        parts.append(c.co_code.hex() + repr(c.co_names))
        names.update(c.co_names)
        for const in c.co_consts:
            if isinstance(const, types.CodeType):
                code(const)
            else:
                parts.append(plain(const) or type(const).__name__)

    code(function.__code__)
    values = []
    for name, cell in zip(function.__code__.co_freevars, function.__closure__ or (), strict=True):
        with contextlib.suppress(ValueError):  # a variable of the enclosing function not set yet
            values.append((name, cell.cell_contents))
    values += [(name, function.__globals__[name]) for name in sorted(names) if name in function.__globals__]
    for name, value in values:
        if isinstance(value, types.FunctionType) and tools_code(value.__code__.co_filename):
            parts.append(f'{name}=({code_fingerprint(value, seen)})')
        elif (text := plain(value)) is not None:
            parts.append(f'{name}={text}')
    return ' '.join(parts)


@functools.cache
def code_digest(function):
    """A short hash of code_fingerprint(function), once per run, to keep beside what the function made."""
    return hashlib.sha256(code_fingerprint(function).encode()).hexdigest()[:16]


def plain(value):
    """A value of a plain type as text that is the same on every run (sets sorted), or None."""
    if value is None or isinstance(value, str | bytes | int | float | Path):
        return repr(value)
    if isinstance(value, re.Pattern):
        return f're({value.pattern!r}, {value.flags})'
    if isinstance(value, dict):
        items = [(plain(key), plain(item)) for key, item in value.items()]
        if any(key is None or item is None for key, item in items):
            return None
        return 'dict[' + ', '.join(sorted(f'{key}: {item}' for key, item in items)) + ']'
    if isinstance(value, tuple | list | set | frozenset):
        items = [plain(item) for item in value]
        if None in items:
            return None
        return f'{type(value).__name__}[{", ".join(sorted(items) if isinstance(value, set | frozenset) else items)}]'
    return None


def scan(name: str, folder: Path, select, function, version='', processes=False):
    """{relative path: function(path)} for the files under folder whose relative path select() accepts.
    The results are kept in work/scan-cache/<name>.json under each file's size and modification time,
    so a rerun reads only the files that changed. function's result must be JSON; version names what
    else it depends on (a change discards the cache). So does a change to function itself or to what
    code_fingerprint sees of it (a constant it reads, such as asset_rules.NAME_SEARCH_BYTES).
    processes: function is CPU work (a module-level function), run in SCAN_PROCESSES processes, not threads.
    A scan with SCAN_BAR files or more to read shows a bar."""
    version = f'{version} code {code_digest(function)}'
    scan_cache = _port_value('SCAN_CACHE')
    cache_path = scan_cache / f'{name}.json'
    try:
        cache = json.loads(cache_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        cache = {}
    entries = cache.get('files', {}) if cache.get('version') == version else {}
    results, fresh, missing = {}, {}, []
    for relative, stat in listing(folder).items():
        if stat is None or not select(relative):
            continue
        key = relative.as_posix()
        entry = entries.get(key)
        if entry is None or entry[:2] != list(stat):
            missing.append((relative, stat))
            continue
        fresh[key] = entry
        results[relative] = entry[2]
    # Reading many files is mostly waiting (on the disk, on the virus scanner opening each one), so
    # SCAN_THREADS read at once.
    if processes and len(missing) > 1:
        pool = concurrent.futures.ProcessPoolExecutor(min(SCAN_PROCESSES, len(missing)))
        paths = [folder / relative for relative, _ in missing]
        values = pool.map(function, paths, chunksize=max(1, min(64, len(paths) // (8 * SCAN_PROCESSES))))
    else:
        pool = concurrent.futures.ThreadPoolExecutor(SCAN_THREADS)
        values = pool.map(lambda item: function(folder / item[0]), missing)
    with pool, contextlib.ExitStack() as bar:
        step = (
            bar.enter_context(progress.step(f'Scanning ({name})', total=len(missing), eta=True))
            if len(missing) >= SCAN_BAR
            else None
        )
        for (relative, stat), value in zip(missing, values, strict=True):
            fresh[relative.as_posix()] = [*stat, value]
            results[relative] = value
            if step:
                step.advance()
    if fresh != entries:
        scan_cache.mkdir(parents=True, exist_ok=True)
        part = cache_path.with_name(f'{cache_path.name}.{os.getpid()}.part')
        part.write_text(json.dumps({'version': version, 'files': fresh}), encoding='utf-8')
        part.replace(cache_path)  # whole, also with another run writing it at the same time
    return results


def expect(count: int, minimum: int, what: str):
    """Stop when a rule that must apply matched fewer than minimum (its count on the export it was
    written for): a game update or another AssetRipper can turn it into a no-op that only logs 0, and
    the console then shows the result (L and R doing nothing, a VideoPlayer hole that crashes the
    player)."""
    if count < minimum:
        sys.exit(
            f'{what}: {count}, expected at least {minimum}. The export changed or the rule no longer matches '
            'it; fix the rule, or lower its minimum where fewer is right.'
        )


# ---------------------------------------------------------------- build switches


class Switch(NamedTuple):
    """A <PREFIX>_* environment variable that changes what a stage writes.
    stage: 'code' (the rewriter: code, project, quickcode), 'project' (the asset rules), 'build' (the editor
    scripts in unity/, as the build writes the scenes), 'player' (written into the PS Vita build by build and
    quickcode), 'check' (the build's checks; writes nothing).
    values: the allowed values, space-separated, or '' for a whole number.
    vita, other: the default with the PS Vita's data (the PS Vita, or [downgrade] vita_data_switch set to 1) and
    without; the name of another switch takes its value; '' leaves it unset (the code's own default).
    platforms: where it applies."""

    stage: str
    values: str
    vita: str
    other: str
    platforms: tuple = ('vita', 'windows')


# Every build switch, checked and resolved here (build_switches), logged by the stages and recorded with
# the project (the pipeline's project inputs) and the PS Vita build's code stage, so that build and quickcode
# warn when one differs from what the project or the build had. The editor gets each build switch's value
# explicitly (unity/BuildUtil.cs: Switch). The kit's own is <PREFIX>_GFX_JOBS (the pipeline's boot_config); a port
# adds its own with add_switches, in the order its docs/build.md lists them.
BUILD_SWITCHES = {}


def gfx_jobs_switch():
    """<PREFIX>_GFX_JOBS: the PS Vita player's graphics jobs, in Media/boot.config (the pipeline's boot_config)."""
    return current_port().env_name('GFX_JOBS')


def switches():
    """BUILD_SWITCHES with the kit's own first (once the port is known)."""
    with contextlib.suppress(port.PortNotFound):
        name = gfx_jobs_switch()
        if name not in BUILD_SWITCHES:
            BUILD_SWITCHES[name] = Switch('player', 'on off', 'on', 'on', ('vita',))
    return BUILD_SWITCHES


def add_switches(new: dict, before=None):
    """Add a port's switches ({name: Switch}); before: the name of a switch to put them ahead of (the order the
    stages log them in)."""
    current = switches()
    if before is None or before not in current:
        current.update(new)
        return
    items = list(current.items())
    at = next(i for i, (name, _) in enumerate(items) if name == before)
    current.clear()
    current.update(dict(items[:at]) | new | dict(items[at:]))


def build_switches(platform, stages=None):
    """{name: value} of the build switches that apply on platform (and to stages, all if None): the
    environment's value, else the default. Stops on a value the switch doesn't take."""
    every = switches()
    given = {}
    for name, switch in every.items():
        value = os.environ.get(name, '').strip()
        if value and not (value in switch.values.split() if switch.values else value.isdigit()):
            allowed = ', '.join(switch.values.split()) if switch.values else 'a whole number'
            sys.exit(f'{name}={value}: {name} takes {allowed} (BUILD_SWITCHES, docs/build.md)')
        given[name] = value
    vita_data = platform == 'vita'
    with contextlib.suppress(port.PortNotFound):
        data_switch = current_port().section('downgrade').get('vita_data_switch')
        vita_data = vita_data or bool(data_switch and given.get(data_switch) == '1')

    def resolved(name):
        switch = every[name]
        default = switch.vita if vita_data else switch.other
        return given[name] or (resolved(default) if default in every else default)

    return {
        name: resolved(name)
        for name, switch in every.items()
        if platform in switch.platforms and (stages is None or switch.stage in stages)
    }


def describe_switches(values: dict):
    """The switches as name=value, those set in the environment marked with *."""
    return ' '.join(
        f'{name}={value or "(unset)"}{"*" if os.environ.get(name) else ""}' for name, value in values.items()
    )
