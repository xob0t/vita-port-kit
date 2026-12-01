"""Install what the pipeline needs, skipping what is already there, then check the result. The tools go into the
shared home (vitakit.home.HOME, %LOCALAPPDATA%\\vita-port-kit), one copy for every port; Unity editors into
%LOCALAPPDATA%\\Unity\\Editors.

    uv run tools/setup.py                        # the editor, AssetRipper, .NET 8 SDK, Mono.Cecil, Python packages
    uv run tools/setup.py --il2cpp               # also the editor's Windows IL2CPP module
    uv run tools/setup.py --vita                 # the PS Vita build: Unity's files and the PS Vita SDK, no editor
    uv run tools/setup.py --vita --vita-sdk <your SDK archive or folder>
    uv run tools/setup.py --vita --unity         # the editor with its PS Vita module, for pipeline.py build --unity
    uv run tools/setup.py doctor [--target all|vita|windows|il2cpp] [--unity] [--license]
    uv run tools/setup.py download editor il2cpp vita assetripper dotnet cecil --to <folder>
    uv run -m vitakit.setup adopt <port folder> [--dry-run]   # copy a port's tools/external into the shared home

(A port's tools/setup.py calls vitakit.setup.main(); `uv run -m vitakit.setup ...` is the same from a port's folder.)

The Unity installers come from Unity's CDN, the PS Vita module from its archive.org copy (Unity no longer serves it).
Every download is checked against a pinned hash (SHA-256; SHA-512 for the .NET SDK, from Microsoft's release metadata;
SHA-1 for the SDK's files, the only one archive.org lists), and the Unity installers must carry Unity Technologies'
Authenticode signature before they run or anything is extracted from them; Microsoft's Visual C++ Redistributable,
which Microsoft updates in place, must carry Microsoft's. The signatures are checked and the installers run from Python
(winapi: WinVerifyTrust, ShellExecuteEx), not Windows PowerShell, which fails to load its own modules when started
from PowerShell 7. Installers that need administrator rights ask for them (UAC).

With --vita (a port whose port.toml has [setup] vita = "builder", the default) setup installs no Unity: it downloads
the editor's and the PS Vita module's installers and extracts what the pipeline and the PS Vita build (tools/builder)
read, about 1.2 GB, into <HOME>/unity-<version>, with 7-Zip (an installed one, or 7-Zip's own package from GitHub). It
also installs the current Visual C++ runtime when Windows has an older one (the builder's texture encoder crashes in
the 2015 one). A port with [setup] vita = "editor" builds
its PS Vita player with the editor: --vita installs the editor's PS Vita module and Target Manager as --unity does.

The PS Vita SDK: an SDK the machine has (SCE_PSP2_SDK_DIR, or one found where the ports put it) is used where it is.
With none, setup downloads SDK 3.570 from archive.org, extracts it to <HOME>/psp2-sdk with the SDK in its sdk folder
(never a drive's root; --vita-sdk-dir picks another folder) and patches it to 3.570.071; --vita-sdk takes your own
copy instead, an archive (.zip, .7z, ...) or a folder. Either way setup checks the SDK's tools and version and sets
SCE_PSP2_SDK_DIR for your user.

The editor (the Windows players, and the editor's PS Vita build) is installed from Unity's installers. The editor's
PS Vita build also runs the SDK's Target Manager Server and Publishing Tools, which setup installs from the SDK's
installers (Publishing Tools need .NET Framework 3.5, which setup turns on) and points SCE_ROOT_DIR at. Setup removes
the editor's license checks with unigate (--no-unigate keeps them), then starts the editor once in batch mode to check
that it runs. --dry-run reports what would be done and changes nothing.
"""

import argparse
import contextlib
import fnmatch
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from rich.text import Text

from vitakit import home, port
from vitakit.common import (
    ASSETRIPPER,
    ASSETRIPPER_VERSION,
    CECIL,
    CECIL_SHA256,
    CECIL_URL,
    CECIL_VERSION,
    DOTNET,
    DOTNET_VERSION,
    DOWNLOADS,
    EDITORS,
    PARSE_CORE,
    PARSE_CORE_COMMIT,
    PARSE_CORE_SHA256,
    SEVEN_ZIP,
    UNIGATE,
    UNIGATE_SCRIPT,
    VGMSTREAM,
    VGMSTREAM_CLI_SHA256,
    VGMSTREAM_SHA256,
    VGMSTREAM_URL,
    VGMSTREAM_VERSION,
    custom_assetripper,
    default_game,
    download,
    file_hash,
    finish_deleting,
    mono_cecil,
    replace_path,
    root_too_long,
    unity_files,
    vgmstream,
    vita_build_mode,
)
from vitakit.downgrade import doctor, progress, winapi

# How deep below the SDK's folder its Target Manager and Publishing Tools installers are looked for.
INSTALLER_DEPTH = 4


def target_version():
    try:
        return port.current().target_unity
    except port.PortNotFound:
        return doctor.UNITY_VERSION


class Setup:
    def __init__(self, args):
        self.args = args
        self.notes = []  # what the user still has to do
        self.license_check = None
        self.version = target_version()

    def say(self, step, message):
        progress.console.print(Text.assemble((f'[{step}]', 'cyan'), f' {message}'))

    def confirm(self, question):
        if self.args.yes:
            return True
        if not sys.stdin.isatty():
            print(f'  {question} Not asked here: rerun with --yes to accept.')
            return False
        try:
            return input(f'  {question} [y/N] ').strip().lower() in ('y', 'yes')
        except EOFError:  # nothing to read the answer from (stdin is NUL, which counts as a terminal)
            print('\n  Not answered: rerun with --yes to accept.')
            return False

    # ------------------------------------------------------------ Python, AssetRipper, .NET, Mono.Cecil

    def python(self):
        uv = shutil.which('uv')
        if not uv:
            self.say('python', 'uv is not on PATH; install it (https://docs.astral.sh/uv/), then run uv sync')
            return
        if self.args.dry_run:
            self.say('python', 'would run uv sync')
            return
        subprocess.run([uv, 'sync'], cwd=port.current().root, check=True)
        self.say('python', 'packages in sync with uv.lock')

    def assetripper(self):
        custom = custom_assetripper()
        if custom is not None:
            if custom.is_file():
                self.say('assetripper', f'using port AssetRipper ({custom})')
            else:
                self.say('assetripper', f'skipped stock AssetRipper {ASSETRIPPER_VERSION} (port uses {custom})')
            return
        target = ASSETRIPPER.parent
        if ASSETRIPPER.exists():
            self.say('assetripper', f'already installed ({target})')
            return
        if self.args.dry_run:
            self.say('assetripper', f'would download AssetRipper {ASSETRIPPER_VERSION} into {target}')
            return
        url, sha256 = doctor.ASSETRIPPER_ZIP
        with tempfile.TemporaryDirectory() as temp:
            archive = download(url, Path(temp) / 'AssetRipper_win_x64.zip', sha256)
            partial = target.with_name(target.name + '.part')
            if partial.exists():
                shutil.rmtree(partial)
            extract_zip(archive, partial)
            replace_path(partial, target, attempts=20)
        if not ASSETRIPPER.exists():
            sys.exit(f'AssetRipper: the archive has no {ASSETRIPPER.name}')
        self.say('assetripper', f'installed into {target}')

    def dotnet(self):
        """The .NET 8 SDK USCSandbox and the builder's type model generator run on, from Microsoft's zip into the
        shared home."""
        check = doctor.check_dotnet()
        if check.ok:
            self.say('dotnet', f'already installed ({check.detail})')
            return
        url, sha512 = doctor.DOTNET_ZIP
        if self.args.dry_run:
            self.say('dotnet', f'would download {url} and extract it into {DOTNET}')
            return
        archive = download(url, DOWNLOADS / url.rsplit('/', 1)[1], sha512)
        partial = DOTNET.with_name(DOTNET.name + '.part')
        if partial.exists():
            shutil.rmtree(partial)
        with progress.step(f'Extracting {archive.name}'):
            extract_zip(archive, partial)
        if DOTNET.exists():
            shutil.rmtree(DOTNET)
        replace_path(partial, DOTNET, attempts=20)  # a virus scanner can hold a folder just written
        if not self.args.keep_downloads:
            archive.unlink()
        self.say('dotnet', f'.NET SDK {DOTNET_VERSION} installed into {DOTNET}')

    def cecil(self):
        if CECIL.exists():
            self.say('cecil', f'Mono.Cecil {CECIL_VERSION} already installed ({CECIL.parent})')
        elif self.args.dry_run:
            self.say('cecil', f'would download Mono.Cecil {CECIL_VERSION} from NuGet into {CECIL.parent}')
        else:
            mono_cecil()
            self.say('cecil', f'Mono.Cecil {CECIL_VERSION} installed into {CECIL.parent}')

    def vgmstream(self):
        if VGMSTREAM.exists():
            self.say('vgmstream', f'vgmstream {VGMSTREAM_VERSION} already installed ({VGMSTREAM.parent})')
        elif self.args.dry_run:
            self.say('vgmstream', f'would download vgmstream {VGMSTREAM_VERSION} into {VGMSTREAM.parent}')
        else:
            vgmstream()
            self.say('vgmstream', f'vgmstream {VGMSTREAM_VERSION} installed into {VGMSTREAM.parent}')

    # ------------------------------------------------------------ Unity

    def unity(self, module):
        """The editor, or one of its modules ('il2cpp', 'vita'), in %LOCALAPPDATA%\\Unity\\Editors\\<version>."""
        name = doctor.module_name(module, self.version)
        target = EDITORS / self.version
        if (target / doctor.EDITOR_FILES[module]).exists():
            self.say(module, f'{name} already installed ({target})')
            return
        if module != 'editor' and not (target / doctor.EDITOR_FILES['editor']).exists() and not self.args.dry_run:
            sys.exit(f'{name}: install the editor first')
        url, sha256 = doctor.INSTALLERS[module]
        installer = DOWNLOADS / url.rsplit('/', 1)[1]
        if self.args.dry_run:
            self.say(module, f'would download {url}, check it and install it into {target}')
            return
        free = doctor.free_gb(EDITORS)
        if module == 'editor' and free < doctor.EDITOR_GB:
            sys.exit(f'{name}: {free:.1f} GB free on {EDITORS.anchor}; the editor needs about {doctor.EDITOR_GB} GB')
        download(url, installer, sha256)
        verify_unity_signature(installer)
        self.say(module, f'installing {name} into {target}')
        with progress.step(f'Installing {name}'):
            code = run_installer(installer, f'/S /D={target}')
        if code != 0 or not (target / doctor.EDITOR_FILES[module]).exists():
            sys.exit(f'{installer.name} exited with code {code} and did not install {doctor.EDITOR_FILES[module]}')
        if not self.args.keep_downloads:
            installer.unlink()
        self.say(module, f'{name} installed')

    def unigate(self):
        """Remove the editor's license checks with unigate; --no-unigate leaves a licensed editor as it is."""
        unity = EDITORS / self.version / doctor.EDITOR_FILES['editor']
        if self.args.no_unigate or not unity.exists():
            return
        url, sha256 = UNIGATE
        if self.args.dry_run:
            self.say('unigate', f'would remove the license checks of {unity} with unigate')
            return
        uv = shutil.which('uv')
        if not uv:
            self.say('unigate', 'uv is not on PATH; install it (https://docs.astral.sh/uv/), then run setup again')
            return
        script = download(url, UNIGATE_SCRIPT, sha256)
        # Its read-only check first: unigate's patch stops on an editor that is running (another project's build,
        # say), even when there is nothing left to patch.
        with progress.step('Checking the editor (unigate)'):
            check = subprocess.run(
                [uv, 'run', '--script', str(script), '--editor', str(unity.parent), '--check'],
                capture_output=True,
                text=True,
                check=False,
            )
        states = re.findall(r'^\s+\S+\s+off 0x[0-9A-Fa-f]+\s+(\S+)\s*$', check.stdout, re.MULTILINE)
        if check.returncode == 0 and states and all(state == 'patched' for state in states):
            self.say('unigate', 'already patched')
            return
        with progress.step('Patching the editor (unigate)'):
            result = subprocess.run(
                [uv, 'run', '--script', str(script), '--editor', str(unity.parent)],
                capture_output=True,
                text=True,
                check=False,
            )
        if result.returncode:
            print(result.stdout + result.stderr)
            self.notes.append(f'unigate could not patch {unity} (above); close Unity and run setup again')
        elif 'applied' in result.stdout:
            self.say('unigate', f'license checks removed (the original is kept beside {unity.name})')
        else:
            self.say('unigate', 'already patched')

    def cache_server(self):
        """Turn on the editor's local cache server (Preferences > Cache Server: Local), which keeps each asset as
        imported for a target, keyed by its source, import settings and target: a project that imports them again (a
        lost Library, a fresh clone, a setting changed and changed back) fetches them instead of re-importing thousands
        of clips. The preference is every Unity editor's on this machine (HKCU, "Unity Editor
        5.x"); one the user set to Remote or Disabled is left alone, and --no-cache-server skips this."""
        import winreg

        if self.args.no_cache_server:
            return
        key_path = r'Software\Unity Technologies\Unity Editor 5.x'
        mode, size = unity_pref_name('CacheServerMode'), unity_pref_name('LocalCacheServerSize')
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                current = winreg.QueryValueEx(key, mode)[0]
        except OSError:
            current = None
        if current == CACHE_SERVER_LOCAL:
            self.say('cache server', "the editor's local cache server is on")
            return
        if current is not None:
            self.say('cache server', f'left as the user set it (mode {current}; 0 is Local)')
            return
        if self.args.dry_run:
            self.say('cache server', f"would turn on the editor's local cache server ({CACHE_SERVER_GB} GB)")
            return
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            winreg.SetValueEx(key, mode, 0, winreg.REG_DWORD, CACHE_SERVER_LOCAL)
            winreg.SetValueEx(key, size, 0, winreg.REG_DWORD, CACHE_SERVER_GB)
        self.say('cache server', f"turned on the editor's local cache server ({CACHE_SERVER_GB} GB)")

    def unity_files(self):
        """What the pipeline and the PS Vita build read from Unity's editor and PS Vita module installers, extracted
        with 7-Zip into <HOME>/unity-<version>: nothing is installed or run."""
        check = doctor.check_editor_data(self.version, vita=True)
        target = unity_files(self.version)
        if check.ok and target.exists():
            self.say('unity-files', f'already in place ({check.detail})')
            return
        if self.args.dry_run:
            self.say(
                'unity-files',
                f'would download the Unity {self.version} editor and PS Vita module installers and extract their '
                f'files into {target}',
            )
            return
        free = doctor.free_gb(home.HOME)
        if free < doctor.UNITY_FILES_GB:
            sys.exit(
                f"Unity's files: {free:.1f} GB free on {home.HOME.anchor}; they need about {doctor.UNITY_FILES_GB} GB"
            )
        seven = self.seven_zip_nsis()
        partial = target.with_name(target.name + '.part')
        if partial.exists():
            shutil.rmtree(partial)
        for module in ('editor', 'vita'):
            url, sha256 = doctor.INSTALLERS[module]
            installer = DOWNLOADS / url.rsplit('/', 1)[1]
            download(url, installer, sha256)
            verify_unity_signature(installer)
            out = partial if module == 'editor' else partial / 'vita'
            with progress.step(f'Extracting from {installer.name}'):
                # 7-Zip exits with 1 for a warning: it reads the installer's script but not its commands.
                code = subprocess.run(
                    [seven, 'x', '-y', '-bso0', '-bsp0', f'-o{out}', str(installer), *doctor.UNITY_FILES[module]],
                    check=False,
                ).returncode
            if code not in (0, 1):
                sys.exit(f'7-Zip exited with code {code} extracting {installer.name}')
            if not self.args.keep_downloads:
                installer.unlink()
        player = partial / 'Editor' / 'Data' / 'PlaybackEngines' / 'PSP2Player'
        player.parent.mkdir(parents=True, exist_ok=True)
        replace_path(partial / 'vita' / doctor.UNITY_FILES_VITA_FOLDER, player)
        shutil.rmtree(partial / 'vita')
        if target.exists():
            shutil.rmtree(target)
        replace_path(partial, target)
        check = doctor.check_editor_data(self.version, vita=True)
        if not check.ok:
            sys.exit(f"Unity's files: {check.detail}")
        self.say('unity-files', f'extracted into {target}')

    def seven_zip_nsis(self):
        """A 7-Zip that reads NSIS installers: an installed one, or its package unpacked with 7zr into the shared
        home."""
        installed = seven_zip()
        if installed and Path(installed).stem.lower() == '7z':  # 7za has no NSIS reader
            return installed
        local = SEVEN_ZIP
        if not local.exists():
            url, sha256 = doctor.SEVEN_ZIP['7zr']
            seven_zr = download(url, DOWNLOADS / '7zr.exe', sha256)
            url, sha256 = doctor.SEVEN_ZIP['package']
            package = download(url, DOWNLOADS / url.rsplit('/', 1)[1], sha256)
            self.say('unity-files', f'unpacking 7-Zip into {local.parent}')
            subprocess.run([str(seven_zr), 'x', '-y', '-bso0', '-bsp0', f'-o{local.parent}', str(package)], check=True)
            for path in (seven_zr, package):
                path.unlink()
        return str(local)

    def vc_runtime(self):
        """Microsoft's current Visual C++ Redistributable, when System32's msvcp140.dll is older than the builder's
        native packages need."""
        check = doctor.check_vc_runtime()
        if check.ok:
            self.say('vc-runtime', f'Visual C++ runtime {check.detail}')
            return
        if self.args.dry_run:
            self.say('vc-runtime', f'{check.detail}: would install {doctor.VC_REDIST_URL}')
            return
        installer = DOWNLOADS / 'vc_redist.x64.exe'
        download(doctor.VC_REDIST_URL, installer, None)
        # Its hash can't be pinned (the link serves the current release), so revocation is checked too.
        status, subject, organization = authenticode(installer, revocation=True)
        if not doctor.signer_is_microsoft(status, organization):
            sys.exit(
                f'{installer.name}: no valid Authenticode signature of Microsoft (status {status}, '
                f'signer {subject or "none"}). Not running it.'
            )
        print(f'  signature: {status}, {subject}')
        self.say('vc-runtime', f'{check.detail}: installing the current Visual C++ Redistributable')
        with progress.step('Installing the Visual C++ Redistributable'):
            code = run_elevated(installer, '/install /quiet /norestart')
        installer.unlink(missing_ok=True)
        # 3010: installed, a restart pending; 1638: a newer version is already installed.
        if code not in (0, 3010, 1638) or not doctor.check_vc_runtime().ok:
            sys.exit(f'{installer.name} exited with code {code}; {doctor.check_vc_runtime().detail}')
        self.say('vc-runtime', f'Visual C++ runtime {doctor.check_vc_runtime().detail}')

    def license(self, platform):
        """Start the editor once in batch mode; a pass is remembered until the editor changes."""
        unity = EDITORS / self.version / doctor.EDITOR_FILES['editor']
        if self.args.dry_run or self.args.skip_license_check or not unity.exists():
            return
        if doctor.license_checked(self.version, platform):
            self.say('license', f'already checked: the editor runs in batch mode with the {platform} target')
            return
        self.say('license', 'starting the editor once in batch mode (about a minute)')
        self.license_check = doctor.check_license(self.version, platform)  # the checklist at the end shows it
        self.say('license', self.license_check.detail)

    # ------------------------------------------------------------ PS Vita SDK

    def vita_sdk(self):
        source = self.args.vita_sdk
        found = None
        if source:
            sdk = self.install_sdk(Path(source))
        else:
            found = next((c for c in doctor.sdk_candidates() if (c / doctor.SDK_TOOLS[0]).exists()), None)
            sdk = found or self.download_sdk()
        if sdk is None:
            if self.args.dry_run:
                self.say(
                    'vita-sdk',
                    'would set SCE_PSP2_SDK_DIR, then install Target Manager Server and Publishing Tools '
                    '(from the SDK, or archive.org) and set SCE_ROOT_DIR, unless they are installed',
                )
            return
        if not source and (found is None or found in (doctor.VITA_SDK, doctor.VITA_SDK_DOWNLOADED)):
            self.patch_sdk(sdk)
        self.validate_sdk(sdk)
        # An SDK found on the machine is offered; one passed with --vita-sdk or downloaded is what the user asked for.
        self.set_env('vita-sdk', 'SCE_PSP2_SDK_DIR', sdk, ask=found is not None)
        if not self.args.unity:  # the builder uses the SDK alone
            return
        root = doctor.sce_root() or self.install_target_manager(sdk)
        if root is not None:
            self.set_env('vita-sdk', 'SCE_ROOT_DIR', root, ask=found is not None)

    def sdk_destination(self):
        """Where an SDK archive goes: --vita-sdk-dir, else <HOME>/psp2-sdk (doctor.VITA_SDK_FOLDER)."""
        destination = Path(self.args.vita_sdk_dir or doctor.VITA_SDK_FOLDER)
        if destination.resolve() == Path(destination.resolve().anchor):
            sys.exit(f'--vita-sdk-dir: {destination} is the root of a drive; pick a folder in it')
        return destination

    def download_sdk(self):
        """SDK 3.570 from archive.org, extracted as an archive passed with --vita-sdk is."""
        url, digest = doctor.VITA_SDK_ZIP
        archive = DOWNLOADS / url.rsplit('/', 1)[1]
        destination = self.sdk_destination()
        existing = doctor.find_sdk_root(destination) if destination.exists() else None
        if existing:  # extracted there by an earlier run
            self.say('vita-sdk', f'already installed ({existing})')
            return existing
        if self.args.dry_run:
            self.say(
                'vita-sdk',
                f'no PS Vita SDK found; would download {url}, extract it to {destination} and patch it to '
                + doctor.format_sdk_version(doctor.VITA_SDK_PATCHED),
            )
            return None
        self.say('vita-sdk', 'no PS Vita SDK found; downloading SDK 3.570 (350 MB)')
        download(url, archive, digest)
        sdk = self.install_sdk(archive)
        if not self.args.keep_downloads:
            archive.unlink()
        return sdk

    def patch_sdk(self, sdk: Path):
        """Sony's patches over the downloaded SDK, up to VITA_SDK_PATCHED. Each zip holds sdk/..., the files it
        replaces."""
        if (doctor.sdk_version(sdk) or (0, 0, 0)) >= doctor.VITA_SDK_PATCHED or self.args.dry_run:
            return
        for url, digest in doctor.VITA_SDK_PATCHES:
            patch = download(url, DOWNLOADS / url.rsplit('/', 1)[1], digest)
            self.say('vita-sdk', f'applying {patch.name}')
            extract_zip(patch, sdk.parent)
            if not self.args.keep_downloads:
                patch.unlink()

    def install_sdk(self, source: Path):
        if not source.exists():
            sys.exit(f'--vita-sdk: {source} does not exist')
        if source.is_dir() and (
            not self.args.vita_sdk_dir or Path(self.args.vita_sdk_dir).resolve() == source.resolve()
        ):
            sdk = doctor.find_sdk_root(source)
            if sdk is None:
                sys.exit(f'--vita-sdk: no PS Vita SDK in {source} (looked for {doctor.SDK_TOOLS[0]})')
            self.say('vita-sdk', f'using the SDK in place: {sdk}')
            return sdk
        destination = self.sdk_destination()
        existing = doctor.find_sdk_root(destination) if destination.exists() else None
        if existing:
            self.say('vita-sdk', f'already installed ({existing})')
            return existing
        if self.args.dry_run:
            self.say('vita-sdk', f'would {"copy" if source.is_dir() else "extract"} {source} to {destination}')
            return None
        if source.is_dir():
            self.say('vita-sdk', f'copying {source} to {destination}')
            with progress.step(f'Copying {source.name}'):
                shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            command = extract_command(source, destination, seven_zip(), windows_tar())
            self.say('vita-sdk', f'extracting {source.name} to {destination}')
            destination.mkdir(parents=True, exist_ok=True)
            with progress.step(f'Extracting {source.name}'):
                if command is None:
                    extract_zip(source, destination)
                else:
                    subprocess.run(command, check=True)
        sdk = doctor.find_sdk_root(destination)
        if sdk is None:
            sys.exit(f'--vita-sdk: no PS Vita SDK in {destination} after extracting (looked for {doctor.SDK_TOOLS[0]})')
        if destination == doctor.VITA_SDK_FOLDER:
            sdk = settle_sdk(destination, sdk)
        return sdk

    def validate_sdk(self, sdk: Path):
        problem, shown = doctor.sdk_status(sdk)
        if problem:
            sys.exit(f'PS Vita SDK: {problem}')
        self.say('vita-sdk', f'{sdk}: version {shown}, tools present')

    def install_target_manager(self, sdk: Path):
        """Target Manager Server and Publishing Tools (psp2ctrl, psp2run, psp2pubcmd), from the SDK's installers."""
        search = [sdk.parent] + (
            [Path(self.args.vita_sdk)] if self.args.vita_sdk and Path(self.args.vita_sdk).is_dir() else []
        )
        wanted = {
            pattern: tools
            for pattern, tools in doctor.SCE_INSTALLERS.items()
            if not any(not doctor.missing(c, tools) for c in doctor.sce_root_candidates())  # not installed
        }
        msis = msi_files(search) if wanted else []
        installers, downloaded = [], []
        for pattern in wanted:
            found = next((p for p in msis if fnmatch.fnmatch(p.name, pattern)), None)
            if found is None:  # not beside the SDK: archive.org's copy
                url, digest = doctor.SCE_INSTALLER_DOWNLOADS[pattern]
                found = DOWNLOADS / url.rsplit('/', 1)[1]
                if not self.args.dry_run:
                    download(url, found, digest)
                downloaded.append(found)
            installers.append(found)
        # Publishing Tools' installer stops with error 1603 without .NET Framework 3.5, a Windows feature.
        need_net35 = any(p.name.lower().startswith('publishingtools') for p in installers) and not doctor.dotnet35()
        net35 = ' and turn on .NET Framework 3.5, which Publishing Tools needs' if need_net35 else ''
        if self.args.dry_run:
            fetch = f'download {", ".join(p.name for p in downloaded)} from archive.org, ' if downloaded else ''
            self.say('vita-sdk', f'would {fetch}install ' + ', '.join(p.name for p in installers) + net35)
            return None
        if not self.confirm(
            'Install ' + ', '.join(p.name for p in installers) + net35 + ' (needs administrator rights)?'
        ):
            self.notes.append(
                'Install '
                + ', '.join(str(p) for p in installers)
                + (' (after turning on .NET Framework 3.5 in Windows features)' if need_net35 else '')
                + ', then rerun setup --vita'
            )
            return None
        if need_net35:
            # DISM downloads it from Windows Update.
            self.say('vita-sdk', 'turning on .NET Framework 3.5 (a few minutes)')
            with progress.step('Turning on .NET Framework 3.5'):
                dism = winapi.system_program('dism.exe')
                code = run_elevated(dism, '/Online /Enable-Feature /FeatureName:NetFx3 /All /NoRestart /Quiet')
            if code not in (0, 3010) or not doctor.dotnet35():
                sys.exit(
                    f'DISM exited with code {code} and did not turn on .NET Framework 3.5. Turn it on in '
                    '"Turn Windows features on or off", then rerun.'
                )
        for msi in installers:
            self.say('vita-sdk', f'installing {msi.name}')
            with progress.step(f'Installing {msi.name}'):
                code = run_elevated(winapi.system_program('msiexec.exe'), f'/i "{msi}" /qn /norestart')
            if code not in (0, 3010):
                sys.exit(f'{msi.name}: msiexec exited with code {code}')
        if not self.args.keep_downloads:
            for msi in downloaded:
                msi.unlink()
        root = doctor.sce_root()
        if root is None:
            sys.exit(
                'Target Manager Server installed, but psp2ctrl.exe is in none of: '
                + ', '.join(str(c) for c in doctor.sce_root_candidates())
            )
        return root

    # ------------------------------------------------------------ environment

    def set_env(self, step, name, value, ask=False):
        value = str(value)
        current, stale = doctor.env(name)
        if current and os.path.normcase(current.rstrip('\\')) == os.path.normcase(value.rstrip('\\')):
            self.say(step, f'{name} already set to {current}' + (' (open a new shell to see it)' if stale else ''))
            return
        if self.args.dry_run:
            self.say(step, f'would set {name}={value} for your user' + (f' (now {current})' if current else ''))
            return
        if ask and not self.confirm(f'Set {name}={value} for your user?'):
            self.notes.append(f'Set {name}: {doctor.setup_command()} --yes ... or setx {name} "{value}"')
            return
        set_user_env(name, value)
        self.say(step, f'{name} set to {value} for your user; new shells see it')

    def game(self):
        p = port.current()
        exe, variable, name = p.game.exe, p.env_name('GAME'), p.game.name
        if self.args.game:
            game = Path(self.args.game)
            if not (game / exe).exists():
                sys.exit(f'--game: no {exe} in {game}')
            self.set_env('game', variable, game)
            return
        current, _ = doctor.env(variable)
        if current:
            if (Path(current) / exe).exists():
                self.say('game', f'already found: {variable}={current}')
            else:
                self.say('game', f'{variable}={current} has no {exe}; pass --game <folder>')
                self.notes.append(f'Point {variable} at the game: {doctor.setup_command()} --game <folder>')
            return
        found = doctor.find_game()
        if found is None:
            self.say('game', f'{name} is in no Steam library or GOG install; install it, or pass --game <folder>')
            self.notes.append(f'Install {name}, or: {doctor.setup_command()} --game <folder>')
        elif os.path.normcase(str(found)) == os.path.normcase(str(default_game())):
            self.say('game', f'already found in {found}, where the pipeline looks for it')
        else:
            self.say('game', f'found in {found}')
            self.set_env('game', variable, found, ask=True)

    def vita_host(self):
        host = self.args.vita_host
        if not re.fullmatch(r'[A-Za-z0-9.:-]+', host):
            sys.exit(f'--vita-host: {host!r} is not an address')
        self.set_env('vita-host', port.current().env_name('VITA_HOST'), host)

    def port_steps(self):
        """The port's own steps ([setup] module: its steps(setup)), run after the shared tools."""
        module = setup_module()
        if module is not None:
            module.steps(self)


# ---------------------------------------------------------------- helpers


# The editor's local cache server (Setup.cache_server): CacheServerMode 0 is Local; its size in GB.
CACHE_SERVER_LOCAL = 0
CACHE_SERVER_GB = 40


def unity_pref_name(key):
    """The registry value name of an EditorPrefs key: the key, "_h", and its djb2 (xor) hash."""
    value = 5381
    for byte in key.encode():
        value = ((value * 33) ^ byte) & 0xFFFFFFFF
    return f'{key}_h{value}'


def msi_files(folders, depth=INSTALLER_DEPTH):
    """The .msi files in the folders and up to depth levels below them, each once, in order: one walk, as an SDK's
    folder can sit in a large one."""
    found = []
    for folder in folders:
        for current, subfolders, files in os.walk(folder):
            if len(Path(current).relative_to(folder).parts) >= depth:
                subfolders.clear()
            subfolders.sort()
            found += [Path(current) / name for name in sorted(files) if name.lower().endswith('.msi')]
    return list(dict.fromkeys(found))


def extract_zip(archive: Path, destination: Path):
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as handle:
        handle.extractall(destination)


def seven_zip():
    found = shutil.which('7z') or shutil.which('7za')
    if found:
        return found
    for variable in ('ProgramFiles', 'ProgramFiles(x86)'):
        candidate = Path(os.environ.get(variable, '')) / '7-Zip' / '7z.exe'
        if os.environ.get(variable) and candidate.exists():
            return str(candidate)
    return None


def windows_tar():
    """Windows' own tar (bsdtar), which also reads .7z and .rar; Git's GNU tar on PATH does not."""
    candidate = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'System32' / 'tar.exe'
    return str(candidate) if candidate.exists() else None


def extract_command(archive: Path, destination: Path, seven, tar):
    """How to extract an archive: None for a .zip (Python's zipfile), else 7-Zip's or Windows' tar command."""
    if archive.suffix.lower() == '.zip':
        return None
    if seven:
        return [seven, 'x', '-y', '-bso0', '-bsp0', f'-o{destination}', str(archive)]  # quiet: under a step
    if tar:
        return [tar, '-xf', str(archive), '-C', str(destination)]
    sys.exit(
        f'No tool to extract {archive.name}: install 7-Zip (winget install 7zip.7zip) or extract it yourself '
        'and pass the folder'
    )


def authenticode(path: Path, revocation=False):
    """(Status, signer subject, signer organization) of an installer's Authenticode signature (WinVerifyTrust)."""
    with progress.step(f'Checking the signature of {path.name}'):
        return winapi.authenticode(path, revocation)


def verify_unity_signature(path: Path):
    status, subject, organization = authenticode(path)
    if not doctor.signer_is_unity(status, organization):
        sys.exit(
            f'{path.name}: no valid Authenticode signature of Unity Technologies (status {status}, '
            f'signer {subject or "none"}). Not running it.'
        )
    print(f'  signature: {status}, {subject}')


def run_installer(installer: Path, arguments: str):
    """Run an NSIS installer silently; through UAC when it asks for administrator rights. NSIS wants /D= last and
    unquoted, so the command line is passed as one string."""
    try:
        return subprocess.run(f'"{installer}" {arguments}', check=False).returncode
    except OSError as error:
        if getattr(error, 'winerror', None) != 740:  # ERROR_ELEVATION_REQUIRED
            raise
    return run_elevated(installer, arguments)


def settle_sdk(destination: Path, sdk: Path):
    """Move the folder an archive put the SDK in (archive.org's PSVITA.zip: PSVITA/sdk, beside the installers) up into
    destination, so the SDK is <destination>/sdk: where vitakit.common.vita_sdk() looks when SCE_PSP2_SDK_DIR is not
    set (doctor.VITA_SDK). Left where it is when it is not a folder named sdk, or a name would clash."""
    top = sdk.parent
    if sdk.name != 'sdk' or top == destination or destination not in top.parents:
        return sdk
    children = list(top.iterdir())
    if any((destination / child.name).exists() for child in children):
        return sdk
    for child in children:
        child.rename(destination / child.name)
    while top != destination and not any(top.iterdir()):
        top.rmdir()
        top = top.parent
    return destination / 'sdk'


def run_elevated(program, arguments: str):
    print('  Windows asks for administrator rights for this installer.', flush=True)
    try:
        return winapi.run_elevated(program, arguments)
    except OSError as error:
        if error.errno != winapi.ERROR_CANCELLED:
            raise
    sys.exit(f'{Path(program).name}: administrator rights were refused, so it did not run. Run setup again.')


def set_user_env(name, value):
    """Set a variable for the user (HKCU\\Environment) and tell running programs, so new shells, Git Bash included,
    see it."""
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment', 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    os.environ[name] = value
    environment_changed()


def environment_changed():
    import ctypes

    result = ctypes.c_ulong()
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, 'Environment', 0x0002, 5000, ctypes.byref(result))


def setup_module():
    """The port's own setup module ([setup] module), or None."""
    try:
        p = port.current()
    except port.PortNotFound:
        return None
    name = p.section('setup').get('module')
    if not name:
        return None
    here = str(p.tools / 'downgrade')
    if here not in sys.path:
        sys.path.insert(0, here)
    return importlib.import_module(name)


def port_downloads():
    """Extra downloadable pins ({name: (url, digest)}) the port's setup module provides, if any."""
    module = setup_module()
    return dict(getattr(module, 'DOWNLOADS', {})) if module is not None else {}


DOWNLOADABLE = [*doctor.INSTALLERS, 'assetripper', 'dotnet', 'cecil', 'vgmstream']


def download_only(args):
    """Download and verify installers into a folder without installing anything."""
    folder = Path(args.to)
    extra = port_downloads()
    for item in args.items:
        if item in extra:
            url, digest = extra[item]
        elif item == 'dotnet':
            url, digest = doctor.DOTNET_ZIP  # SHA-512
        elif item == 'assetripper':
            url, digest = doctor.ASSETRIPPER_ZIP
        elif item == 'cecil':
            url, digest = CECIL_URL, CECIL_SHA256
        elif item == 'vgmstream':
            url, digest = VGMSTREAM_URL, VGMSTREAM_SHA256
        else:
            url, digest = doctor.INSTALLERS[item]
        path = download(url, folder / url.rsplit('/', 1)[1], digest)
        print(f'{item}: {path} ({"SHA-512" if len(digest) == 128 else "SHA-256"} matches)')
        if item in doctor.INSTALLERS:
            verify_unity_signature(path)


# ---------------------------------------------------------------- adopt: seeding the shared home from a port


class Adoptable:
    """A tool a port kept in tools/external/<one of names>, and the shared home's folder for it (home): verify(folder)
    returns '' when the folder holds the pinned version, else what is wrong."""

    def __init__(self, home_name, names, verify, what):
        self.home_name, self.names, self.verify, self.what = home_name, names, verify, what

    @property
    def target(self):
        return home.tool(self.home_name)


def verify_unity_files(folder: Path):
    """The extracted Unity files of the pinned version: the files the pipeline and the builder read, and the PS Vita
    player of 2018.2.19f1 (its shader patcher sizes where that player keeps them)."""
    data = folder / 'Editor' / 'Data'
    gaps = doctor.missing(data, doctor.EDITOR_DATA_CHECKED + doctor.EDITOR_DATA_CHECKED_VITA)
    if gaps:
        return 'lacks ' + ', '.join(gaps)
    from vitakit.downgrade import pipeline

    player = data / 'PlaybackEngines' / 'PSP2Player' / 'PSP2Player_Il2cpp.self'
    at = pipeline.VITA_PATCHER_USSE_OFFSET
    with player.open('rb') as handle:
        handle.seek(at - 4)
        words = handle.read(8)
    if words != pipeline.VITA_PATCHER_USSE_UNITY.to_bytes(4, 'little') * 2:
        return f"{player.name} is not 2018.2.19f1's PS Vita player (no shader patcher sizes at {at - 4:#x})"
    return ''


def verify_assetripper(folder: Path):
    exe = folder / ASSETRIPPER.name
    if not exe.exists():
        return f'no {exe.name}'
    version = doctor.file_version(exe)
    if version is None:
        return f'{exe.name} has no version info'
    if version[:3] != tuple(int(v) for v in ASSETRIPPER_VERSION.split('.')):
        return f'{exe.name} is version {".".join(map(str, version))}, not {ASSETRIPPER_VERSION}'
    return ''


def verify_dotnet(folder: Path):
    if not (folder / 'dotnet.exe').exists():
        return 'no dotnet.exe'
    if DOTNET_VERSION not in doctor.dotnet_sdks(folder):
        return f'no SDK {DOTNET_VERSION} (has {", ".join(doctor.dotnet_sdks(folder)) or "none"})'
    return ''


def verify_cecil(folder: Path):
    """Mono.Cecil.dll byte for byte the one in the pinned NuGet package (downloaded to compare: 300 KB)."""
    dll = folder / CECIL.name
    if not dll.exists():
        return f'no {CECIL.name}'
    with tempfile.TemporaryDirectory() as temp:
        package = download(CECIL_URL, Path(temp) / 'mono.cecil.nupkg', CECIL_SHA256)
        with zipfile.ZipFile(package) as archive:
            pinned = archive.read('lib/net40/Mono.Cecil.dll')
    return '' if dll.read_bytes() == pinned else f'{CECIL.name} differs from Mono.Cecil {CECIL_VERSION}'


def verify_parse_core(folder: Path):
    """vita-parse-core's files those of the pinned commit's GitHub zip (downloaded to compare), line endings aside: an
    older vita.py cloned it with Git, which wrote them with CRLF."""
    with tempfile.TemporaryDirectory() as temp:
        url = f'https://github.com/xyzz/vita-parse-core/archive/{PARSE_CORE_COMMIT}.zip'
        archive = download(url, Path(temp) / 'source.zip', PARSE_CORE_SHA256)
        with zipfile.ZipFile(archive) as handle:
            for member in handle.infolist():
                name = member.filename.split('/', 1)[1]
                if name and not member.is_dir():
                    ours = folder / name
                    if not ours.exists() or lf(ours.read_bytes()) != lf(handle.read(member)):
                        return f'{name} differs from commit {PARSE_CORE_COMMIT[:12]}'
    return ''


def lf(data: bytes):
    return data.replace(b'\r\n', b'\n')


def verify_unigate(folder: Path):
    script = folder / UNIGATE_SCRIPT.name
    if not script.exists():
        return f'no {script.name}'
    return '' if file_hash(script) == UNIGATE[1] else f'{script.name} is not the pinned unigate'


VGMSTREAM_DLLS = (
    'avcodec-vgmstream-59.dll',
    'avformat-vgmstream-59.dll',
    'avutil-vgmstream-57.dll',
    'libatrac9.dll',
    'libcelt-0061.dll',
    'libcelt-0110.dll',
    'libg719_decode.dll',
    'libmpg123-0.dll',
    'libspeex-1.dll',
    'libvorbis.dll',
    'swresample-vgmstream-4.dll',
)


def verify_vgmstream(folder: Path):
    exe = folder / VGMSTREAM.name
    if not exe.exists():
        return f'no {exe.name}'
    if file_hash(exe) != VGMSTREAM_CLI_SHA256:
        return f'{exe.name} differs from vgmstream {VGMSTREAM_VERSION}'
    if gaps := doctor.missing(folder, VGMSTREAM_DLLS):
        return 'lacks ' + ', '.join(gaps)
    return ''


ADOPTABLE = [
    Adoptable(unity_files(doctor.UNITY_VERSION).name, ['unity-2018.2.19f1'], verify_unity_files, "Unity's files"),
    Adoptable(ASSETRIPPER.parent.name, [f'assetripper-{ASSETRIPPER_VERSION}'], verify_assetripper, 'AssetRipper'),
    Adoptable(DOTNET.name, ['dotnet', DOTNET.name], verify_dotnet, f'.NET SDK {DOTNET_VERSION}'),
    Adoptable(CECIL.parent.name, [CECIL.parent.name], verify_cecil, f'Mono.Cecil {CECIL_VERSION}'),
    Adoptable(PARSE_CORE.name, ['vita-parse-core'], verify_parse_core, 'vita-parse-core'),
    Adoptable(UNIGATE_SCRIPT.parent.name, ['unigate'], verify_unigate, 'unigate'),
    Adoptable(
        VGMSTREAM.parent.name, ['vgmstream', VGMSTREAM.parent.name], verify_vgmstream, f'vgmstream {VGMSTREAM_VERSION}'
    ),
]
# What a port's tools/external may hold that adopt leaves alone: build outputs, caches, and unpinned tools.
NOT_ADOPTED = {
    'USCSandbox': 'built on first use per patch set (shader_rules), into <HOME>/uscsandbox-<commit>-<patches>',
    'downgrade-bin': 'a port build output',
    'ilspycmd': 'no pinned version',
    'unity-cache-server': 'npm package, no pinned hash',
    'vgmstream-codebooks': 'no pinned download',
    'dotnet-install.ps1': 'installer script',
    'downloads': 'installer cache',
}
ADOPTED_LOG = 'adopted.json'
# Left out of a copy: a Git clone's history (vita-parse-core's, from older tools) and Python's caches.
COPY_IGNORED = shutil.ignore_patterns('.git', '__pycache__')


def adopt(port_root: Path, dry_run=False):
    """Copy (never move: the port's own branches still read them) each tool in <port_root>/tools/external that the
    shared home lacks, after checking it is the pinned version. Returns the list of (tool, outcome, bytes)."""
    external = Path(port_root) / 'tools' / 'external'
    if not external.is_dir():
        sys.exit(f'adopt: no {external}')
    results = []
    for tool in ADOPTABLE:
        source = next((external / n for n in tool.names if (external / n).is_dir()), None)
        if source is None:
            continue
        if tool.target.exists():
            results.append((tool.home_name, f'already in {tool.target}; not copied', 0))
            continue
        if problem := tool.verify(source):
            results.append((tool.home_name, f'{source}: {problem}; not copied', 0))
            continue
        size = doctor.folder_size(source.resolve())
        if dry_run:
            results.append((tool.home_name, f'would copy {source} ({tool.what})', size))
            continue
        partial = tool.target.with_name(tool.target.name + '.part')
        if partial.exists():
            shutil.rmtree(partial)
        partial.parent.mkdir(parents=True, exist_ok=True)
        with progress.step(f'Copying {tool.what} into {tool.target}', timed=True):
            # A junction (most ports' tools/external entries point at a shared folder) is copied through, as files.
            shutil.copytree(source.resolve(), partial, symlinks=False, ignore=COPY_IGNORED)
        if problem := tool.verify(partial):
            shutil.rmtree(partial, ignore_errors=True)
            results.append((tool.home_name, f'the copy failed its check ({problem}); removed', 0))
            continue
        replace_path(partial, tool.target, attempts=20)
        record(tool, source, size)
        results.append((tool.home_name, f'copied from {source}', size))
    for path in sorted(external.iterdir()):
        known = any(path.name in tool.names for tool in ADOPTABLE)
        if not known:
            results.append((path.name, f'left in the port: {NOT_ADOPTED.get(path.name, "not a shared tool")}', 0))
    return results


def record(tool, source, size):
    """A line in <HOME>/adopted.json: what was copied from where, when."""
    log_path = home.tool(ADOPTED_LOG)
    try:
        entries = json.loads(log_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        entries = []
    entries.append(
        {'tool': tool.home_name, 'from': str(source), 'bytes': size, 'at': time.strftime('%Y-%m-%d %H:%M:%S')}
    )
    log_path.write_text(json.dumps(entries, indent=1), encoding='utf-8')


def adopt_main(argv):
    parser = argparse.ArgumentParser(prog='vitakit.setup adopt', description=adopt.__doc__)
    parser.add_argument('port', type=Path, help="a port's folder (its tools/external is read)")
    parser.add_argument('--dry-run', action='store_true', help='check and report, copy nothing')
    args = parser.parse_args(argv)
    results = adopt(args.port, args.dry_run)
    total = 0
    for name, outcome, size in results:
        total += size
        shown = f' ({size / 2**20:,.0f} MB)' if size else ''
        progress.console.print(f'  {name:32} {outcome}{shown}')
    verb = 'would copy' if args.dry_run else 'copied'
    progress.console.print(f'{verb} {total / 2**30:.2f} GB into {home.HOME}')
    return 0


# ---------------------------------------------------------------- the command line


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['adopt']:
        sys.exit(adopt_main(argv[1:]))
    if argv[:1] == ['doctor']:
        sys.exit(doctor.main(argv[1:]))
    if argv[:1] == ['download']:
        parser = argparse.ArgumentParser(prog='setup.py download', description=download_only.__doc__)
        parser.add_argument('items', nargs='+', choices=[*DOWNLOADABLE, *port_downloads()])
        parser.add_argument('--to', required=True, help='the folder to download into')
        download_only(parser.parse_args(argv[1:]))
        return
    p = port.current()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--windows', action='store_true', help='the Unity editor for the Windows Mono player')
    parser.add_argument('--il2cpp', action='store_true', help="the editor's Windows IL2CPP module")
    parser.add_argument(
        '--vita',
        action='store_true',
        help="the PS Vita build: Unity's files from its installers (no editor) and the SDK (downloaded if the machine "
        'has none); with [setup] vita = "editor", the editor\'s PS Vita module and Target Manager too',
    )
    parser.add_argument(
        '--unity',
        action='store_true',
        help="with --vita: what the editor's PS Vita build (pipeline.py build --unity) needs instead: the editor and "
        'its PS Vita module, Target Manager Server, Publishing Tools and .NET Framework 3.5, and the license check',
    )
    parser.add_argument(
        '--vita-sdk', metavar='PATH', help='your own PS Vita SDK: an archive or a folder (implies --vita)'
    )
    parser.add_argument(
        '--vita-sdk-dir',
        metavar='DIR',
        help=f'where to extract (or copy) the SDK; default {doctor.VITA_SDK_FOLDER} for an archive, in place for a '
        'folder (never a drive root)',
    )
    parser.add_argument('--vita-host', metavar='ADDRESS', help=f"set {p.env_name('VITA_HOST')}, the console's address")
    parser.add_argument('--game', metavar='FOLDER', help=f'set {p.env_name("GAME")} to this copy of {p.game.name}')
    parser.add_argument(
        '--yes', '-y', action='store_true', help='accept the offers (set variables, run SDK installers)'
    )
    parser.add_argument('--dry-run', action='store_true', help='report what would be done, change nothing')
    parser.add_argument(
        '--keep-downloads', action='store_true', help=f'keep the installers and the SDK archive in {DOWNLOADS}'
    )
    parser.add_argument(
        '--no-unigate', action='store_true', help="keep the editor's license checks (your editor has a license)"
    )
    parser.add_argument('--skip-license-check', action='store_true', help='do not start the editor at the end')
    parser.add_argument(
        '--no-cache-server', action='store_true', help="leave the editor's cache server preference as it is"
    )
    parser.add_argument('--then-build', action='store_true', help=argparse.SUPPRESS)  # build.py builds next
    args = parser.parse_args(argv)
    vita_only = doctor.port_targets() == ('vita',)
    if args.vita_sdk or (vita_only and not (args.windows or args.il2cpp)):
        args.vita = True
    if args.vita and vita_build_mode() == 'editor':
        args.unity = True  # the port's PS Vita player is the editor's
    # Before the downloads: from a deeper folder the PS Vita build fails at IL2CPP (common.max_root).
    if args.vita and (problem := root_too_long(['vita'])):
        sys.exit(f'setup: {problem}')
    setup = Setup(args)
    targets = [t for t, on in (('vita', args.vita), ('windows', args.windows), ('il2cpp', args.il2cpp)) if on] or [
        'windows'
    ]
    if not args.dry_run:  # what an interrupted extraction or delete left, so nothing half there is trusted
        finish_deleting(home.HOME, p.work)
    setup.python()
    # The PS Vita build reads Unity's files from its installers; the editor is installed only for the builds that run
    # it (--unity, and the Windows players).
    editor = not args.vita or args.unity or args.windows or args.il2cpp
    if editor:
        setup.unity('editor')
    if args.il2cpp:
        setup.unity('il2cpp')
    if args.vita and args.unity:
        setup.unity('vita')
    if args.vita and vita_build_mode() == 'builder':
        setup.unity_files()
        setup.vc_runtime()
    setup.assetripper()
    setup.dotnet()
    setup.cecil()
    if p.section('setup').get('vgmstream'):
        setup.vgmstream()
    setup.game()
    if args.vita:
        setup.vita_sdk()
    if args.vita_host:
        setup.vita_host()
    setup.port_steps()
    if editor:
        setup.unigate()
        setup.cache_server()
        setup.license('vita' if args.vita and args.unity else 'windows')
    print()
    if args.dry_run:
        print('Dry run: nothing was changed.')
        return
    with contextlib.suppress(OSError):
        if DOWNLOADS.exists() and not any(DOWNLOADS.iterdir()):
            DOWNLOADS.rmdir()
    unity = args.unity and vita_build_mode() == 'builder'
    code = doctor.main([f'--target={t}' for t in targets] + (['--unity'] if unity else []), setup.license_check)
    for note in setup.notes:
        print('To do: ' + note)
    if code == 0 and not setup.notes and not args.then_build:
        flags = (
            ''
            if vita_only and targets == ['vita'] and not unity
            else ' '.join([*(f'--{t}' for t in targets), *(['--unity'] if unity else [])])
        )
        print('Next: uv run build.py' + (f' {flags}' if flags else ''))
    sys.exit(code or (1 if args.then_build and setup.notes else 0))  # build.py stops for the to-dos


if __name__ == '__main__':
    main()
