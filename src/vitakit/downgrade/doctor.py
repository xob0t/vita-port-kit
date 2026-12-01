"""Check what the pipeline needs for a target and print a checklist with the command that fixes each gap.

    uv run tools/setup.py doctor [--target all|vita|windows|il2cpp] [--unity] [--license]
    uv run -m vitakit.setup doctor ...

Exits 1 if something required is missing. Changes nothing, except that --license starts the editor once in batch mode
with an empty project in a temporary folder (about a minute) to see that it runs, and remembers a pass in the shared
home (<HOME>/license-check.ok: the editor is every port's).

vitakit.setup installs what these checks look for; the paths, versions and download pins are here. Game-specific
values come from port.toml's [game] and [doctor] tables (docs/downgrade.md):

    [doctor]
    gog_id = "2094700167"                                # goggame-<id>.info, GOG's registry key
    game_code_file = "Managed/Assembly-CSharp.dll"       # below <exe>_Data, or the game's folder for "GameAssembly.dll"
    first_build_gb = { windows = 13, il2cpp = 14, vita = 13 }
    rebuild_gb = { windows = 4, il2cpp = 5, vita = 4 }
    rip_gb = 3
    python_modules = { numpy = "numpy", PIL = "Pillow" }  # module = package
    module = "doctor_checks"   # the port's tools/downgrade/doctor_checks.py: checks(targets, game) -> [Check]
    [doctor.game_code]                                   # SHA-256 of game_code_file = the release it is
    "7b7ac536..." = "Steam build 20193748"
"""

import argparse
import contextlib
import importlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from vitakit import home, port
from vitakit.common import (
    ASSETRIPPER,
    ASSETRIPPER_VERSION,
    CECIL,
    CSC,
    DOTNET,
    DOTNET_VERSION,
    EDITORS,
    SEVEN_ZIP_VERSION,
    STEAM,
    USCSANDBOX_COMMIT,
    VGMSTREAM,
    VGMSTREAM_VERSION,
    custom_assetripper,
    default_game,
    editor_data,
    env,
    file_hash,
    il2cpp_paths_too_long,
    max_root,
    path_length,
    root_too_long,
    unity_files,
    vita_build_mode,
    vita_host_setting,
)
from vitakit.downgrade import progress


def setup_command():
    """How the user runs setup ([setup] command; the ports keep tools/setup.py, which calls vitakit.setup)."""
    try:
        return port.current().section('setup').get('command', 'uv run tools/setup.py')
    except port.PortNotFound:
        return 'uv run -m vitakit.setup'


# Unity 2018.2.19f1's installers: Unity's CDN, except the PS Vita module, which Unity no longer serves (the
# archive.org copy is Unity's own signed installer; setup checks the hash and the signature).
UNITY_CDN = 'https://download.unity3d.com/download_unity/06990f28ba00'
INSTALLERS = {
    'editor': (
        f'{UNITY_CDN}/Windows64EditorInstaller/UnitySetup64-2018.2.19f1.exe',
        '4a2e95a7bd7b04cc95d3ce110e17775ba5d810b59c2c925ad6e34da4147d3f5e',
    ),
    'il2cpp': (
        f'{UNITY_CDN}/TargetSupportInstaller/UnitySetup-Windows-IL2CPP-Support-for-Editor-2018.2.19f1.exe',
        '56d829305af445d0d91a1b52790fe8a59e02020c73771c5162fee94c351c9d24',
    ),
    'vita': (
        (
            'https://archive.org/download/unitypsvitasupport/'
            'UnitySetup-Playstation-Vita-Support-for-Editor-2018.2.19f1.exe'
        ),
        'e68ad5a92622c34abb0c535a6de166531a1e8a192944fd1a50fe8297f7427901',
    ),
}
UNITY_VERSION = '2018.2.19f1'  # the version INSTALLERS are of
# What each installer leaves in the editor folder, and what it is called.
EDITOR_FILES = {
    'editor': 'Editor/Unity.exe',
    'il2cpp': 'Editor/Data/PlaybackEngines/windowsstandalonesupport/Variations/win64_nondevelopment_il2cpp',
    'vita': 'Editor/Data/PlaybackEngines/PSP2Player/PSP2Player_Il2cpp.self',
}
MODULE_NAMES = {'il2cpp': 'Windows IL2CPP module', 'vita': 'PS Vita module'}
# What setup --vita extracts from the editor's and the PS Vita module's installers (with 7-Zip, installing nothing)
# into <HOME>/unity-<version>: what the pipeline and the editor-free build (tools/builder) read.
UNITY_FILES = {
    'editor': [
        r'Editor\Data\CGIncludes',
        r'Editor\Data\Managed',
        r'Editor\Data\MonoBleedingEdge\lib\mono\unityaot',
        r'Editor\Data\MonoBleedingEdge\lib\mono\unityjit',
        r'Editor\Data\MonoBleedingEdge\etc',
        r'Editor\Data\il2cpp',
        r'Editor\Data\Tools\MapFileParser',
        r'Editor\Data\Resources\unity_builtin_extra',
        r'Editor\Data\UnityExtensions\Unity',
    ],
    'vita': ['$INSTDIR$_59_'],
}
UNITY_FILES_VITA_FOLDER = '$INSTDIR$_59_'  # the PS Vita module's PlaybackEngines/PSP2Player in its installer
UNITY_FILES_GB = 3  # free space the extraction needs, the installers included
# 7-Zip reads NSIS installers; where none is installed, setup unpacks its package with 7zr.
SEVEN_ZIP = {
    '7zr': (
        f'https://github.com/ip7z/7zip/releases/download/{SEVEN_ZIP_VERSION}/7zr.exe',
        '256feca8e274e5da655e2a284fabafd9f554365eb164862089dacd4e8276d282',
    ),
    'package': (
        f'https://github.com/ip7z/7zip/releases/download/{SEVEN_ZIP_VERSION}/7z2604-x64.exe',
        'd54bf805f9f3704d1e8db2fa3498ae7ef2df0312b40b558e7c71c734430a665d',
    ),
}
# The builder's native packages (quicktex's encoders) are built with Visual Studio 2022 17.10 or later and crash in an
# older msvcp140.dll, such as the 2015 runtime (14.0.23026) the Unity 2018 installer brings.
VC_RUNTIME_MIN = (14, 40)
VC_REDIST_URL = 'https://aka.ms/vs/17/release/vc_redist.x64.exe'
# What the pipeline reads from the editor's Data folder (common.editor_data), under Editor/Data. The PS Vita
# module's player and engine assemblies, and what the builder reads, only for the vita target.
EDITOR_DATA_CHECKED = [
    'CGIncludes/UnityCG.cginc',
    'Managed/UnityEngine/UnityEngine.CoreModule.dll',
    'MonoBleedingEdge/lib/mono/unityaot/mscorlib.dll',
    'il2cpp/build/UnityLinker.exe',
    'UnityExtensions/Unity/GUISystem/UnityEngine.UI.dll',
]
EDITOR_DATA_CHECKED_VITA = [
    'MonoBleedingEdge/lib/mono/unityjit/mscorlib.dll',
    'il2cpp/build/il2cpp.exe',
    'Tools/MapFileParser/MapFileParser.exe',
    'Resources/unity_builtin_extra',
    'PlaybackEngines/PSP2Player/Managed',
    'PlaybackEngines/PSP2Player/PSP2Player_Il2cpp.self',
]


def module_name(module, version=UNITY_VERSION):
    return f'Unity {version} editor' if module == 'editor' else MODULE_NAMES[module]


ASSETRIPPER_ZIP = (
    f'https://github.com/AssetRipper/AssetRipper/releases/download/{ASSETRIPPER_VERSION}/AssetRipper_win_x64.zip',
    '9a7ef0e7c5c3ea5b90b4e6d855e2d98d5f7ec8c3f9e26fccbc194c6a7b01baf7',
)
# The .NET 8 SDK USCSandbox and the builder's type model generator run on, in <HOME>/dotnet-<version>: Microsoft's
# zip of the release, pinned to the SHA-512 in Microsoft's release metadata
# (builds.dotnet.microsoft.com/dotnet/release-metadata/8.0/releases.json).
DOTNET_ZIP = (
    f'https://builds.dotnet.microsoft.com/dotnet/Sdk/{DOTNET_VERSION}/dotnet-sdk-{DOTNET_VERSION}-win-x64.zip',
    'f0b6f15bf6f1a0507205c0cb102ab99e1dee875c4682c8ed94665be1d580186a06b21455e83b3a01a0ff7f4cd887b67420f2e2fe09ed985534a4cea488ae1af9',
)

# Where setup extracts an SDK archive when the machine has none (SCE_PSP2_SDK_DIR unset, no SDK found): in the shared
# home, never a drive's root. The SDK is its sdk folder.
VITA_SDK_FOLDER = home.tool('psp2-sdk')
# The SDK setup downloads or extracts there: common.vita_sdk()'s default, the builder's and the native plugin's too.
VITA_SDK = VITA_SDK_FOLDER / 'sdk'
# Where the ports extracted it before the kit (C:\vitasdk): looked for, never written.
LEGACY_SDK_FOLDERS = (Path(r'C:\vitasdk'),)
# The PS Vita SDK files Unity's PS Vita module checks before a build: under SCE_PSP2_SDK_DIR ...
SDK_TOOLS = (
    'host_tools/build/bin/psp2snc.exe',
    'host_tools/build/bin/psp2ld.exe',
    'host_tools/build/bin/arm-eabi-as.exe',
    'host_tools/build/bin/psp2snarl.exe',
    'host_tools/build/bin/psp2bin.exe',
    'host_tools/bin/psp2psarc.exe',
)
SDK_VERSION_FILE = 'target/include/sdk_version.h'
MIN_SDK = (3, 570)
# ... and under SCE_ROOT_DIR, from the SDK's Target Manager Server and Publishing Tools installers. The editor's PS
# Vita build looks for all three and runs psp2pubcmd (param.sfo) and psp2ctrl.
SCE_TOOLS = (
    'PSP2/Tools/Target Manager Server/bin/psp2ctrl.exe',
    'PSP2/Tools/Target Manager Server/bin/psp2run.exe',
    'PSP2/Tools/Publishing Tools/bin/psp2pubcmd.exe',
)
# The SDK's installers of those tools, and what each installs.
SCE_INSTALLERS = {'TMServer*.msi': SCE_TOOLS[:2], 'PublishingTools*.msi': SCE_TOOLS[2:]}
# What setup downloads when the machine has no SDK: SDK 3.570 and the two installers from archive.org's copy of the
# DevNet release, pinned to the SHA-1 in the item's metadata (archive.org lists no SHA-256).
VITA_SDK_ITEM = 'https://archive.org/download/psvita-sdk-3.570-devnet-full/SDK%20Software'
VITA_SDK_ZIP = (f'{VITA_SDK_ITEM}/PSVITA.zip', 'fbb3a9dfa24bc886eff02805e3005abdec755cb8')
# Where VITA_SDK_ZIP's SDK lands as the archive has it (PSVITA/sdk); setup moves PSVITA's folders up to VITA_SDK_FOLDER,
# so the SDK is VITA_SDK. An SDK extracted before that is still found here.
VITA_SDK_DOWNLOADED = VITA_SDK_FOLDER / 'PSVITA' / 'sdk'
# That SDK is 3.570.011. Sony's patches bring it to 3.570.071, applied over it in this
# order: the shader compiler psp2cgc (3.570.021), then libc (3.570.071).
VITA_SDK_PATCHED = (3, 570, 71)
_PATCHES = f'{VITA_SDK_ITEM}/Tools/Plugins%20-%20Addons/SDK%20Patches/%5BSDK%5D%20SDK%203.570%20Patch%20-%20'
VITA_SDK_PATCHES = (
    (f'{_PATCHES}psp2cgc-3.570.021/SDK-3_570_021-patch.zip', '5ecc5d6cefbeaa527a139a331d65d048d2238185'),
    (f'{_PATCHES}libc-3.570.071/SDK-3_570_071-P03460462-patch.zip', 'bd76d99979ba2d4881b533ca20c48a12edc01a2d'),
)
SCE_INSTALLER_DOWNLOADS = {
    'TMServer*.msi': (
        f'{VITA_SDK_ITEM}/Tools/Installers/Target%20Manager%20Server/TMServer-3_60_0_2.msi',
        '0ad5c3dd4efaeb9efc43675a3f94fc93e192abc6',
    ),
    'PublishingTools*.msi': (
        f'{VITA_SDK_ITEM}/Tools/Installers/Publishing%20Tools/PublishingTools-2_31_0_1669.msi',
        'ba551ea6ef78e8635e0f7b03b8b383e93b2157fd',
    ),
}

# Free space a build needs on the repository's drive, in GB ([doctor] overrides them): the
# AssetRipper export, the assembled project with Unity's Library, the player and Unity's temporary files.
FIRST_BUILD_GB = {'windows': 13, 'il2cpp': 14, 'vita': 13}
REBUILD_GB = {'windows': 4, 'il2cpp': 5, 'vita': 4}
RIP_GB = 3  # the export, counted once when several targets are built
# The editor and its modules (3.9 GB with both, installers included while they run).
EDITOR_GB = 5
LICENSE_CHECK = 'Unity license (batch mode)'
LICENSE_CHECK_SECONDS = 900  # how long the editor gets to start and quit in the license check
# Passed license checks, one line per editor build and target, so setup doesn't start the editor every run: the
# editor is every port's, so the record is the shared home's.
LICENSE_STAMP = home.tool('license-check.ok')
PYTHON_MODULES = {
    'dnfile': 'dnfile',
    'lz4': 'lz4',
    'numpy': 'numpy',
    'PIL': 'Pillow',
    'Crypto': 'pycryptodome',
    'elftools': 'pyelftools',
    'yaml': 'PyYAML',
    'quicktex': 'quicktex',
    'rich': 'rich',
    'soundfile': 'soundfile',
    'truststore': 'truststore',
    'UnityPy': 'UnityPy',
}


def doctor_table():
    try:
        return port.current().section('doctor')
    except port.PortNotFound:
        return {}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ''
    fix: str = ''
    required: bool = True


# ---------------------------------------------------------------- pure helpers


def parse_sdk_version(text):
    """(3, 570, 71) from sdk_version.h's '#define SCE_PSP2_SDK_VERSION 0x03570071', or None."""
    match = re.search(r'#define\s+SCE_PSP2_SDK_VERSION\s+0x([0-9A-Fa-f]{8})\b', text)
    if not match:
        return None
    digits = match.group(1)
    return int(digits[0:2]), int(digits[2:5]), int(digits[5:8])


def format_sdk_version(version):
    return f'{version[0]}.{version[1]:03d}.{version[2]:03d}'


def parse_library_folders(text):
    """The library paths in Steam's steamapps/libraryfolders.vdf (both the old and the new format)."""
    paths = [m.group(1) for m in re.finditer(r'"path"\s+"((?:[^"\\]|\\.)*)"', text)]
    if not paths:  # before 2021: "1" "D:\\SteamLibrary"
        paths = [m.group(1) for m in re.finditer(r'^\s*"\d+"\s+"((?:[^"\\]|\\.)*)"\s*$', text, re.MULTILINE)]
    return [p.replace('\\\\', '\\') for p in paths]


def game_candidates(steam_roots, read_text, steam_folder=None):
    """Where the game can be: every Steam library of every Steam install, in order, without repeats. read_text(path)
    returns a file's text or None. steam_folder: the game's folder under steamapps/common (port.toml's)."""
    steam_folder = steam_folder or port.current().game.steam_folder
    found = []
    for root in steam_roots:
        libraries = [root]
        text = read_text(Path(root) / 'steamapps' / 'libraryfolders.vdf')
        if text:
            libraries += parse_library_folders(text)
        for library in libraries:
            candidate = Path(library) / 'steamapps' / 'common' / steam_folder
            if all(os.path.normcase(str(candidate)) != os.path.normcase(str(f)) for f in found):
                found.append(candidate)
    return found


def unity_version(header: bytes):
    """The Unity version in the header of a serialized file such as globalgamemanagers."""
    match = re.search(rb'(\d{1,4}\.\d+\.\d+[abfp]\d+)\0', header[:512])
    return match.group(1).decode() if match else None


def signer_is_unity(status, organization):
    """A Unity installer's Authenticode status and its signer's Organization attribute (winapi.authenticode)."""
    return (
        status == 'Valid'
        and re.fullmatch(r'Unity Technologies( ApS| SF)?', organization.strip(), re.IGNORECASE) is not None
    )


def signer_is_microsoft(status, organization):
    """A Microsoft installer's Authenticode status and its signer's Organization attribute (winapi.authenticode)."""
    return status == 'Valid' and organization.strip().lower() == 'microsoft corporation'


def license_log_problem(text, returncode, platform):
    """Why a short batch-mode run of the editor failed, or None if it worked."""
    for pattern in (
        'No valid Unity Editor license',
        'Failed to activate/update license',
        'License is not active',
        'not licensed',
        'Aborting batchmode due to failure',
    ):
        if pattern.lower() in text.lower():
            line = next(candidate for candidate in text.splitlines() if pattern.lower() in candidate.lower())
            return line.strip()[:200]
    if returncode != 0:
        return f'the editor exited with code {returncode}'
    if platform == 'vita' and not re.search(r'Register platform support module: .*PSP2Player', text):
        return 'the editor did not load its PS Vita module'
    return None


def missing(root: Path, relatives):
    return [r for r in relatives if not (root / r).exists()]


def find_sdk_root(folder: Path, depth=4):
    """The folder holding host_tools/ and target/ (what SCE_PSP2_SDK_DIR names) in or below folder."""
    folder = Path(folder)
    if (folder / SDK_TOOLS[0]).exists():
        return folder
    if depth == 0 or not folder.is_dir():
        return None
    try:
        children = sorted(p for p in folder.iterdir() if p.is_dir())
    except OSError:
        return None
    for child in children:
        found = find_sdk_root(child, depth - 1)
        if found:
            return found
    return None


STATUS_STYLES = {'ok': 'green', 'MISSING': 'bold red', 'optional': 'yellow'}


def summarize(checks):
    """The checklist as lines (Text, each status in its colour), and the number of required items that failed."""
    lines, failed = [], 0
    width = max((len(c.name) for c in checks), default=0)
    for check in checks:
        status = 'ok' if check.ok else ('MISSING' if check.required else 'optional')
        failed += not check.ok and check.required
        line = Text(f'  [{status:^8}] {check.name:<{width}}  {check.detail}'.rstrip())
        line.stylize(STATUS_STYLES[status], 2, 12)
        lines.append(line)
        if not check.ok and check.fix:
            lines.append(Text(f'  {"":10} {"":<{width}}  fix: {check.fix}'))
    return lines, failed


# ---------------------------------------------------------------- the machine


def steam_roots():
    import winreg

    roots = [str(STEAM)]
    for key, path, name in (
        (winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam', 'SteamPath'),
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Valve\Steam', 'InstallPath'),
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Valve\Steam', 'InstallPath'),
    ):
        try:
            with winreg.OpenKey(key, path) as handle:
                roots.append(str(Path(winreg.QueryValueEx(handle, name)[0])))
        except OSError:
            pass
    return roots


def read_text(path: Path):
    try:
        return path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None


def game_exe():
    return port.current().game.exe


def game_data_name():
    return f'{Path(game_exe()).stem}_Data'


def steam_game():
    """The game's folder in the first Steam library that has it, or None."""
    return next((c for c in game_candidates(steam_roots(), read_text) if (c / game_exe()).exists()), None)


def gog_values(name):
    """A value of the key GOG's installer writes for the game (path, ver), from each registry view that has it."""
    gog_id = doctor_table().get('gog_id')
    if not gog_id:
        return []
    import winreg

    values = []
    for path in (rf'SOFTWARE\WOW6432Node\GOG.com\Games\{gog_id}', rf'SOFTWARE\GOG.com\Games\{gog_id}'):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as handle:
                values.append(winreg.QueryValueEx(handle, name)[0])
        except OSError:
            pass
    return values


def gog_game():
    """The game's GOG install, from the key GOG's installer writes, else GOG's default folder; or None."""
    from vitakit import common

    folders = [Path(p) for p in gog_values('path')]
    default = common.GOG_GAME
    return next((f for f in [*folders, *([default] if default else [])] if (f / game_exe()).exists()), None)


def find_game():
    """The game's folder in a Steam library, else its GOG install, or None."""
    return steam_game() or gog_game()


def store_build(game: Path):
    """The install's store build ('Steam build 18838972', from its library's appmanifest; 'GOG 1.227', the version
    GOG's installer wrote for the folder with goggame-<id>.info), or None."""
    manifest = read_text(game.parent.parent / f'appmanifest_{port.current().game.steam_app_id}.acf') or ''
    if match := re.search(r'"buildid"\s+"(\d+)"', manifest):
        return f'Steam build {match[1]}'
    gog_id = doctor_table().get('gog_id')
    if gog_id and (game / f'goggame-{gog_id}.info').exists():
        folders = [os.path.normcase(p) for p in gog_values('path')]
        versions = gog_values('ver')
        if os.path.normcase(str(game)) in folders and versions:
            return f'GOG {versions[0]}'
        return 'GOG'
    return None


def sdk_version(sdk: Path):
    text = read_text(sdk / SDK_VERSION_FILE)
    return parse_sdk_version(text) if text else None


def sce_root_candidates():
    value, _ = env('SCE_ROOT_DIR')
    candidates = [Path(value)] if value else []
    candidates += [
        Path(os.environ[variable]) / 'SCE'
        for variable in ('ProgramFiles(x86)', 'ProgramFiles')
        if os.environ.get(variable)
    ]
    return candidates


def sce_root():
    """The first SCE folder with the Target Manager tools, or None."""
    return next((c for c in sce_root_candidates() if not missing(c, SCE_TOOLS)), None)


def sdk_status(sdk: Path):
    """(what is wrong with the SDK in a folder or None, its version as shown)."""
    gaps = missing(sdk, SDK_TOOLS)
    version = sdk_version(sdk)
    shown = format_sdk_version(version) if version else f'unknown, no {SDK_VERSION_FILE}'
    if gaps:
        return f'{sdk} lacks ' + ', '.join(Path(g).name for g in gaps), shown
    if version and version[:2] < MIN_SDK:
        return f'{sdk}: version {shown}; Unity needs {MIN_SDK[0]}.{MIN_SDK[1]} or later', shown
    return None, shown


def sdk_candidates():
    """Where a PS Vita SDK can be: SCE_PSP2_SDK_DIR, the shared home's, the folders the ports used (C:\\vitasdk),
    the Target Manager's PSP2 SDKs."""
    value, _ = env('SCE_PSP2_SDK_DIR')
    candidates = [Path(value)] if value else []
    candidates += [VITA_SDK, VITA_SDK_DOWNLOADED]
    for legacy in LEGACY_SDK_FOLDERS:
        candidates += [legacy / 'sdk', legacy / 'PSVITA' / 'sdk']
    for root in sce_root_candidates():
        candidates += sorted((root / 'PSP2 SDKs').glob('*'), reverse=True)
    return candidates


def dotnet35():
    """Whether .NET Framework 3.5 is on. Publishing Tools' installer needs it; a new Windows has it off."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\NET Framework Setup\NDP\v3.5') as key:
            return winreg.QueryValueEx(key, 'Install')[0] == 1
    except OSError:
        return False


def dotnet_sdks(folder=DOTNET):
    """The SDK versions in the shared home's .NET folder."""
    folder = Path(folder) / 'sdk'
    return sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []


def visual_cpp():
    """The installation path of a Visual Studio (or Build Tools) with the C++ x64 tools, or None."""
    vswhere = (
        Path(os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)'))
        / 'Microsoft Visual Studio'
        / 'Installer'
        / 'vswhere.exe'
    )
    if not vswhere.exists():
        return None
    result = subprocess.run(
        [
            str(vswhere),
            '-products',
            '*',
            '-latest',
            '-requires',
            'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
            '-property',
            'installationPath',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() or None


def free_gb(path: Path):
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free / 2**30


def folder_size(folder: Path):
    """Bytes in the files under folder, links not followed (a junction counts as nothing)."""
    total = 0
    for top, names, files in os.walk(folder):
        names[:] = [n for n in names if not (Path(top) / n).is_junction() and not (Path(top) / n).is_symlink()]
        for name in files:
            with contextlib.suppress(OSError):
                total += (Path(top) / name).lstat().st_size
    return total


# ---------------------------------------------------------------- checks


def check_home():
    """The shared tools' folder: where it is, whether VITA_PORT_KIT_HOME chose it, what it holds."""
    root = home.HOME
    how = 'VITA_PORT_KIT_HOME' if os.environ.get('VITA_PORT_KIT_HOME') else 'the default'
    if not root.exists():
        return Check('Shared tools', False, f'{root} ({how}) does not exist yet', setup_command())
    tools = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith('.'))
    return Check(
        'Shared tools',
        True,
        f'{root} ({how}): {", ".join(tools) or "empty"}; {free_gb(root):.0f} GB free on {root.anchor}',
    )


def check_python():
    table = doctor_table()
    modules = {**table.get('python_modules', PYTHON_MODULES), **table.get('extra_python_modules', {})}
    for module, package in modules.items():
        if importlib.util.find_spec(module) is None:
            return Check('Python packages', False, f'no {package} (module {module!r})', 'uv sync')
    return Check('Python packages', True, ', '.join(modules.values()))


def check_csc():
    return Check(
        '.NET Framework C# compiler',
        CSC.exists(),
        str(CSC),
        'part of Windows (.NET Framework 4.8); turn it on in Windows features',
    )


def check_game(game: Path):
    p = port.current()
    name, exe, data_name = p.game.name, game_exe(), game_data_name()
    fix = f'{setup_command()} --game <the folder with {exe}>'
    if not (game / exe).exists():
        found = find_game()
        hint = f'; found in {found}' if found and found != game else ''
        return Check(name, False, f'no {exe} in {game}{hint}', fix)
    data = game / data_name
    try:
        with (data / 'globalgamemanagers').open('rb') as handle:
            version = unity_version(handle.read(512))
    except OSError:
        version = None
    source = p.game.source_unity
    if version != source:
        return Check(name, False, f'{game}: built with Unity {version or "?"}, the rules expect {source}', fix)
    code_file = doctor_table().get('game_code_file', 'Managed/Assembly-CSharp.dll')
    code = game / code_file if code_file == 'GameAssembly.dll' else data / code_file
    if not code.exists():
        kind = 'an IL2CPP build' if code_file == 'GameAssembly.dll' else 'a Mono build'
        return Check(name, False, f'{game}: no {code.relative_to(game).as_posix()} (not {kind})', fix)
    releases = doctor_table().get('game_code', {})
    if not releases:
        return Check(name, True, f'{game} (Unity {version}; port.toml lists no release hashes)')
    release = releases.get(file_hash(code))
    if release is None:
        build = store_build(game)
        return Check(
            name,
            False,
            f'{game} ({f"{build}, " if build else ""}Unity {version}): another release than the '
            f'rules were written for ({", ".join(releases.values())}); it may build, but nothing checked it',
            'update the game, or have Steam or GOG Galaxy verify its files',
            required=False,
        )
    return Check(name, True, f'{game} ({release}, Unity {version})')


def check_assetripper():
    custom = custom_assetripper()
    if custom is not None:
        fix = (
            setup_command()
            if port.current().section('setup').get('module')
            else f'place the port AssetRipper at {custom} (set by [paths] assetripper in port.toml)'
        )
        return Check('AssetRipper (port)', custom.is_file(), str(custom), fix)
    return Check(f'AssetRipper {ASSETRIPPER_VERSION}', ASSETRIPPER.exists(), str(ASSETRIPPER.parent), setup_command())


def check_dotnet():
    """The .NET 8 SDK USCSandbox and the builder's type model generator run on."""
    sdks = [v for v in dotnet_sdks() if v.startswith('8.')]
    ok = (DOTNET / 'dotnet.exe').exists() and bool(sdks)
    return Check(
        '.NET 8 SDK',
        ok,
        f'{DOTNET} (SDK {", ".join(sdks)})' if ok else f'no .NET 8 SDK in {DOTNET}',
        setup_command(),
    )


def check_cecil():
    return Check(
        'Mono.Cecil',
        CECIL.exists(),
        str(CECIL.parent) if CECIL.exists() else 'not yet: pipeline.py code fetches it from NuGet on first use',
        setup_command(),
        required=False,
    )


def check_vgmstream():
    return Check(
        f'vgmstream {VGMSTREAM_VERSION}',
        VGMSTREAM.exists(),
        str(VGMSTREAM.parent) if VGMSTREAM.exists() else 'not yet: setup installs it or common.vgmstream() fetches it',
        setup_command(),
    )


def check_uscsandbox():
    built = sorted(home.HOME.glob(f'uscsandbox-{USCSANDBOX_COMMIT[:12]}*/USCSandbox/bin/Release/net8.0/USCSandbox.exe'))
    return Check(
        'USCSandbox',
        bool(built),
        str(built[-1].parents[4]) if built else 'not yet: pipeline.py project builds it on first use',
        'uv run tools/downgrade/pipeline.py project (builds it with the .NET 8 SDK)',
        required=False,
    )


def check_editor(module='editor', version=UNITY_VERSION):
    root = EDITORS / version
    fix = setup_command() if module == 'editor' else f'{setup_command()} --{module}'
    path = root / EDITOR_FILES[module]
    return Check(module_name(module, version), path.exists(), str(root if module == 'editor' else path), fix)


def check_editor_data(version, vita):
    """The editor files the pipeline and the builder read (common.editor_data): extracted from Unity's installers into
    the shared home by setup --vita, or an installed editor's."""
    data = editor_data(version)
    fix = (
        f'{setup_command()} --vita (extracts them from the Unity {version} installers into {unity_files(version)}; '
        'installs nothing)'
        if vita and vita_build_mode() == 'builder'
        else setup_command()
    )
    if not data.exists():
        return Check("Unity's files", False, f'no {data}', fix)
    gaps = missing(data, EDITOR_DATA_CHECKED + (EDITOR_DATA_CHECKED_VITA if vita else []))
    return Check("Unity's files", not gaps, f'{data} lacks ' + ', '.join(gaps) if gaps else str(data), fix)


def file_version(path: Path):
    """(major, minor, build, revision) from a DLL's version resource, or None."""
    import ctypes
    from ctypes import wintypes

    version = ctypes.WinDLL('version')
    size = version.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(path), 0, size, data):
        return None
    info, length = ctypes.c_void_p(), wintypes.UINT()
    if not version.VerQueryValueW(data, '\\', ctypes.byref(info), ctypes.byref(length)):
        return None
    fixed = ctypes.cast(info, ctypes.POINTER(wintypes.DWORD * 4)).contents  # signature, struct version, MS, LS
    return fixed[2] >> 16, fixed[2] & 0xFFFF, fixed[3] >> 16, fixed[3] & 0xFFFF


def vc_runtime():
    """The version of the 64-bit Visual C++ runtime (System32's msvcp140.dll), or None."""
    path = Path(os.environ.get('SYSTEMROOT', r'C:\Windows')) / 'System32' / 'msvcp140.dll'
    return file_version(path) if path.exists() else None


def check_vc_runtime():
    found = vc_runtime()
    shown = '.'.join(map(str, found)) if found else None
    ok = bool(found) and found[:2] >= VC_RUNTIME_MIN
    return Check(
        'Visual C++ runtime',
        ok,
        f'{shown} (msvcp140.dll)'
        if ok
        else f'{shown or "none"}; the builder needs {".".join(map(str, VC_RUNTIME_MIN))} or later',
        f'{setup_command()} --vita (installs the current Visual C++ Redistributable)',
    )


def check_visual_cpp():
    path = visual_cpp()
    return Check(
        'Visual Studio C++ tools',
        bool(path),
        path or 'not found (IL2CPP compiles the Windows player with them)',
        'winget install Microsoft.VisualStudio.2022.BuildTools --override '
        '"--quiet --wait --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"',
    )


def check_vita_sdk(unity=False):
    """The PS Vita SDK and the Target Manager tools, through the variables Unity reads. Only the editor's build (unity)
    needs Target Manager Server and Publishing Tools; the builder uses the SDK alone."""
    fix = f'{setup_command()} --vita (downloads the SDK), or --vita-sdk <your SDK archive or folder>'
    checks = []
    sdk, stale = env('SCE_PSP2_SDK_DIR')
    if not sdk:
        found = next((c for c in sdk_candidates() if (c / SDK_TOOLS[0]).exists()), None)
        checks.append(
            Check(
                'PS Vita SDK',
                False,
                'SCE_PSP2_SDK_DIR is not set' + (f'; an SDK is in {found}' if found else ''),
                f'{setup_command()} --vita-sdk "{found}"' if found else fix,
            )
        )
    else:
        problem, shown = sdk_status(Path(sdk))
        checks.append(
            Check('PS Vita SDK', False, problem, fix)
            if problem
            else Check(
                'PS Vita SDK',
                True,
                f'{sdk} (version {shown})' + (' - set for new shells; this one does not see it' if stale else ''),
            )
        )
    if not unity:
        return checks
    fix = f'{setup_command()} --vita --unity (installs Target Manager Server and Publishing Tools from the SDK)'
    root, stale = env('SCE_ROOT_DIR')
    if not root:
        found = sce_root()
        checks.append(
            Check(
                'Target Manager (SCE_ROOT_DIR)',
                False,
                'SCE_ROOT_DIR is not set' + (f'; the tools are in {found}' if found else ''),
                fix,
            )
        )
    else:
        gaps = missing(Path(root), SCE_TOOLS)
        checks.append(
            Check(
                'Target Manager (SCE_ROOT_DIR)',
                not gaps,
                f'{root} lacks ' + ', '.join(Path(g).name for g in gaps)
                if gaps
                else str(root) + (' - set for new shells; this one does not see it' if stale else ''),
                fix,
            )
        )
    return checks


def check_vita_host():
    name, value = vita_host_setting()
    wanted = port.current().env_name('VITA_HOST')
    return Check(
        'Console address',
        bool(value),
        f'{name}={value}' if value else f"{wanted} is not set (vita.py needs the console's address)",
        f"{setup_command()} --vita-host <the console's IP address>",
        required=False,
    )


def space_table(key, default):
    return {**default, **doctor_table().get(key, {})}


def space_needed(targets):
    """GB a build of the targets needs: a first build's or a rebuild's for each, by whether its project is there,
    with the export they share counted once."""
    from vitakit.common import project_folder

    p = port.current()
    first, rebuild = space_table('first_build_gb', FIRST_BUILD_GB), space_table('rebuild_gb', REBUILD_GB)
    need = 0
    for target in targets:
        exists = project_folder(p.target_unity, 'vita' if target == 'vita' else 'windows').exists()
        need += (rebuild if exists else first)[target]
    rip_gb = doctor_table().get('rip_gb', RIP_GB)
    shared = (len(targets) - 1) * rip_gb if not (p.work / f'rip-{p.target_unity}').exists() else 0
    return need - shared


def check_folder(targets=None):
    """The repository's folder is short enough for what the build writes into it (common.max_root)."""
    root = port.current().root
    limit = max_root(targets)
    return Check(
        'Folder path',
        not root_too_long(targets),
        f"{path_length(root)} characters; the build's deepest files need it at {limit} or fewer",
        rf'move the folder to a shorter one, such as %USERPROFILE%\{port.current().game.slug}',
    )


def check_il2cpp_paths(version, vita=True):
    """Unity's IL2CPP files have paths IL2CPP can open (common.il2cpp_paths_too_long)."""
    problem = il2cpp_paths_too_long(version, vita)
    return Check(
        'IL2CPP file paths',
        not problem,
        problem.split('\n')[0] if problem else 'all 259 characters or fewer',
        'set VITA_PORT_KIT_HOME to a shorter folder, or install the editor to a shorter folder',
    )


def check_space(targets):
    need = space_needed(targets)
    work = port.current().work
    free = free_gb(work)
    anchor = port.current().root.anchor
    return Check(
        'Free disk space',
        free >= need,
        f'{free:.0f} GB free on {anchor}; building {", ".join(targets)} from here needs about {need} GB',
        f'free space on {anchor} or move the repository to a larger drive',
    )


def check_license(version, platform):
    """Start the editor in batch mode with a new empty project and read its log (about a minute)."""
    unity = EDITORS / version / EDITOR_FILES['editor']
    name = LICENSE_CHECK
    fix = f'{setup_command()} removes its license checks with unigate (or activate a license in the editor)'
    if not unity.exists():
        return Check(name, False, 'no editor', setup_command())
    temp = tempfile.mkdtemp(prefix='vitakit-license-')
    try:
        log_path = Path(temp) / 'editor.log'
        try:
            result = subprocess.run(
                [
                    str(unity),
                    '-batchmode',
                    '-nographics',
                    '-quit',
                    '-createProject',
                    str(Path(temp) / 'project'),
                    '-buildTarget',
                    'PSP2' if platform == 'vita' else 'Win64',
                    '-logFile',
                    str(log_path),
                ],
                timeout=LICENSE_CHECK_SECONDS,
                check=False,
            )
            code = result.returncode
        except subprocess.TimeoutExpired:
            code = None
        text = read_text(log_path) or ''
        problem = (
            license_log_problem(text, code, platform)
            if code is not None
            else f'the editor did not quit within {LICENSE_CHECK_SECONDS // 60} minutes'
        )
        if problem and text:
            kept = home.tool('license-check.log')
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_text(text, encoding='utf-8')
            problem += f' (log: {kept})'
    finally:
        remove_soon(temp)
    if problem is None:
        LICENSE_STAMP.parent.mkdir(parents=True, exist_ok=True)
        with LICENSE_STAMP.open('a', encoding='utf-8') as handle:
            handle.write(license_key(version, platform) + '\n')
    return Check(name, problem is None, problem or f'the editor starts in batch mode with the {platform} target', fix)


def remove_soon(folder, seconds=10):
    """Delete a folder the editor has just used: for a moment after it quits, Windows can refuse to delete its project
    folder ("being used by another process"), which once stopped a first setup. Tried again for a few seconds; if it
    still can't go, it stays in the temp folder rather than stop the setup."""
    for _ in range(int(seconds / 0.5)):
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.5)
        else:
            return
    shutil.rmtree(folder, ignore_errors=True)


def license_key(version, platform):
    unity = EDITORS / version / EDITOR_FILES['editor']
    return f'{version} {platform} {unity.stat().st_mtime_ns if unity.exists() else 0}'


def license_checked(version, platform):
    text = read_text(LICENSE_STAMP)
    return bool(text) and license_key(version, platform) in text.splitlines()


def license_status(platform, version, license_check):
    """license_check: the check setup has just run, True to run it now, or False to report the last one."""
    if isinstance(license_check, Check):
        return license_check
    if license_check:
        return check_license(version, platform)
    if license_checked(version, platform):
        return Check(LICENSE_CHECK, True, f'the editor ran in batch mode with the {platform} target when last checked')
    return Check(LICENSE_CHECK, True, f'not checked; {setup_command()} doctor --license starts the editor once')


def port_checks(targets, game):
    """The port's own checks ([doctor] module: its checks(targets, game) -> [Check])."""
    name = doctor_table().get('module')
    if not name:
        return []
    here = str(port.current().tools / 'downgrade')
    if here not in sys.path:
        sys.path.insert(0, here)
    return list(importlib.import_module(name).checks(targets, game))


# ---------------------------------------------------------------- targets

TARGETS = ('windows', 'il2cpp', 'vita')


def port_targets():
    """The targets this port builds ([setup] targets, default TARGETS): a PS Vita-only port sets ["vita"]."""
    try:
        configured = port.current().section('setup').get('targets')
    except port.PortNotFound:
        return TARGETS
    if not configured:
        return TARGETS
    unknown = [t for t in configured if t not in TARGETS]
    if unknown:
        sys.exit(f'{port.current().root / port.FILE}: [setup] targets has unknown {", ".join(unknown)}')
    return tuple(t for t in TARGETS if t in configured)


def checks_for(targets, game: Path, license_check=False, unity=False):
    """Every requirement of the targets, for the doctor's full checklist. The PS Vita player is built without the
    editor (tools/builder) unless unity (pipeline.py build --unity) or the port builds it with the editor
    ([setup] vita = "editor"); the Windows players always need it."""
    version = port.current().target_unity
    vita = 'vita' in targets
    unity = unity or (vita and vita_build_mode() == 'editor')
    editor = unity or 'windows' in targets or 'il2cpp' in targets
    checks = [
        check_home(),
        check_python(),
        check_csc(),
        check_game(game),
        check_assetripper(),
        check_dotnet(),
        check_cecil(),
        check_uscsandbox(),
    ]
    if port.current().section('setup').get('vgmstream'):
        checks.append(check_vgmstream())
    if editor:
        checks.append(check_editor(version=version))
    if 'il2cpp' in targets:
        checks += [check_editor('il2cpp', version), check_visual_cpp()]
    if vita and unity:
        checks.append(check_editor('vita', version))
    checks.append(check_editor_data(version, vita))
    if vita:
        checks += [check_vc_runtime(), *check_vita_sdk(unity), check_vita_host()]
    if vita or 'il2cpp' in targets:
        checks += [check_folder([t for t in targets if t != 'windows']), check_il2cpp_paths(version, vita)]
    checks.append(check_space(targets))
    checks += port_checks(targets, game)
    # The license check starts the editor with the PS Vita target when the targets include it (that also checks the
    # module loads), else the Windows one. The builder needs neither.
    if editor:
        checks.append(license_status('vita' if vita and unity else 'windows', version, license_check))
    return checks


def target_of(platform, backend='mono'):
    """The doctor target name ('vita', 'il2cpp', or 'windows') for a platform and scripting backend."""
    return 'vita' if platform == 'vita' else ('il2cpp' if backend == 'il2cpp' else 'windows')


def stage_checks(stage, platform, backend, game: Path, version=None, unity=False):
    """The fast checks of one pipeline.py stage (no network, no editor start)."""
    from vitakit.common import project_folder

    p = port.current()
    version = version or p.target_unity
    target = target_of(platform, backend)
    project = project_folder(version, platform)
    stages = {'all': ('rip', 'code', 'project', 'build')}.get(stage, (stage,))
    editor_free = platform == 'vita' and vita_build_mode() == 'builder' and version == p.target_unity and not unity
    checks = []
    if 'rip' in stages:
        checks += [check_game(game), check_assetripper()]
    if any(s in stages for s in ('code', 'link', 'loadcheck')):
        checks += [
            check_game(game),
            check_csc(),
            check_editor_data(version, vita=platform == 'vita') if editor_free else check_editor('editor', version),
        ]
    if 'project' in stages:
        if 'rip' not in stages:
            checks.append(check_game(game))
            exported = p.work / f'rip-{version}' / 'ExportedProject' / 'ProjectSettings' / 'ProjectVersion.txt'
            checks.append(
                Check(
                    'AssetRipper export',
                    exported.exists(),
                    str(exported.parents[1]),
                    'uv run tools/downgrade/pipeline.py rip',
                )
            )
        checks += [
            check_csc(),
            check_dotnet(),
            check_editor_data(version, vita=platform == 'vita') if editor_free else check_editor('editor', version),
        ]
    if 'build' in stages:
        if 'project' not in stages:
            checks.append(
                Check(
                    'Assembled project',
                    project.exists(),
                    str(project),
                    'uv run tools/downgrade/pipeline.py project' + (' --platform vita' if platform == 'vita' else ''),
                )
            )
        if editor_free:
            checks += [check_editor_data(version, vita=True), check_vc_runtime(), *check_vita_sdk(unity=False)]
        else:
            checks.append(check_editor('editor', version))
            if target == 'il2cpp':
                checks += [check_editor('il2cpp', version), check_visual_cpp()]
            elif target == 'vita':
                checks += [check_editor('vita', version), *check_vita_sdk(unity=True)]
    if stage in ('rip', 'code', 'link', 'project', 'build', 'all'):
        if platform == 'vita' or target == 'il2cpp':
            checks += [check_folder([target]), check_il2cpp_paths(version, vita=platform == 'vita')]
        checks.append(check_space((target,)))
    if stage == 'deploy':
        host = check_vita_host()
        checks.append(Check(host.name, host.ok, host.detail, host.fix, required=True))
    unique = {}
    for check in checks:
        unique.setdefault(check.name, check)
    return list(unique.values())


def preflight(stage, platform, backend, game: Path, version=None, unity=False):
    """Stop before a stage whose requirements are missing, with the checklist and fixes. SDK variables set for new
    shells are adopted into this process so child tools and the editor see them."""
    for name in ('SCE_PSP2_SDK_DIR', 'SCE_ROOT_DIR'):
        value, stale = env(name)
        if value and stale:
            os.environ[name] = value
    checks = stage_checks(stage, platform, backend, game, version, unity)
    lines, failed = summarize(checks)
    if failed:
        progress.errors.print(f'pipeline.py {stage}: {failed} requirement(s) missing:')
        for line in lines:
            progress.errors.print(line)
        progress.errors.print(
            Text(
                f'Full checklist: {setup_command()} doctor --target {target_of(platform, backend)}. '
                'Skip these checks with --skip-checks.'
            )
        )
        sys.exit(1)


def main(argv=None, license_check=None):
    parser = argparse.ArgumentParser(
        prog='setup.py doctor', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        '--target',
        choices=('all', *TARGETS),
        action='append',
        help='vita (the VPK), windows (Mono player), il2cpp (Windows IL2CPP player), or all three (the default); '
        'repeat it for two',
    )
    parser.add_argument('--license', action='store_true', help='start the editor once in batch mode (about a minute)')
    parser.add_argument(
        '--unity',
        action='store_true',
        help='the PS Vita player built by the editor (pipeline.py build --unity): also the editor, its PS Vita module, '
        'Target Manager Server, Publishing Tools and the license',
    )
    args = parser.parse_args(argv)
    available = port_targets()
    chosen = args.target or ['all']
    targets = available if 'all' in chosen else tuple(t for t in TARGETS if t in chosen)
    checks = checks_for(targets, default_game(), license_check=license_check or args.license, unity=args.unity)
    lines, failed = summarize(checks)
    title = 'every target' if targets == TARGETS else f'the {" and ".join(targets)} target' + 's' * (len(targets) > 1)
    for line in [Text(f'Requirements for {title}:'), *lines]:
        progress.console.print(line)
    if failed:
        progress.console.print(Text(f'{failed} required item(s) missing.', 'bold red'))
        return 1
    progress.console.print(Text('Everything required is in place.', 'bold green'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
