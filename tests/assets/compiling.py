"""Compile helpers for tests/assets: .NET Framework csc, Unity 2018.2 managed assemblies and Mono.Cecil.

Each finder returns None when the tool is not on this machine, so compile tests skip cleanly on a clean environment.
"""

import os
import subprocess
import sys
from pathlib import Path

from vitakit import home

UNITY = '2018.2.19f1'
CECIL = 'mono.cecil-0.10.0-beta6'


def scratch():
    """A folder for compiler output, below %TEMP% (never the kit's tree, never a drive's root)."""
    folder = Path(os.environ.get('TEMP') or os.environ.get('TMP') or Path.home()) / 'vitakit-tests' / 'assets'
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def csc():
    if sys.platform != 'win32':
        return None
    path = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Microsoft.NET' / 'Framework64' / 'v4.0.30319' / 'csc.exe'
    return path if path.is_file() else None


def unity_data():
    """Unity 2018.2's Editor/Data: VITAKIT_UNITY_DATA, the shared kit home, or the installed editor."""
    candidates = [
        os.environ.get('VITAKIT_UNITY_DATA'),
        home.tool(f'unity-{UNITY}') / 'Editor' / 'Data',
        home.EDITORS / UNITY / 'Editor' / 'Data',
    ]
    for candidate in candidates:
        if candidate and (Path(candidate) / 'Managed' / 'UnityEngine' / 'UnityEngine.CoreModule.dll').is_file():
            return Path(candidate)
    return None


def cecil():
    """Mono.Cecil.dll 0.10.0-beta6: VITAKIT_CECIL or the shared kit home."""
    candidates = [os.environ.get('VITAKIT_CECIL'), home.tool(CECIL) / 'Mono.Cecil.dll']
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


class CompileError(AssertionError):
    pass


def run_csc(arguments, out):
    """Run csc with these arguments, writing out; raises CompileError with csc's messages when it fails."""
    out.parent.mkdir(parents=True, exist_ok=True)
    command = [str(csc()), '/nologo', f'/out:{out}', *map(str, arguments)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        errors = [line for line in result.stdout.splitlines() if ': error ' in line]
        raise CompileError(f'csc failed for {out.name} ({len(errors)} errors):\n' + '\n'.join(errors[:40]))
    return out


def compat_references(data, modules, extra_bcl=(), ui=True):
    """The references a compat library is compiled with (pipeline.engine_library)."""
    bcl = data / 'MonoBleedingEdge' / 'lib' / 'mono' / 'unityaot'
    engine = data / 'Managed' / 'UnityEngine'
    refs = [bcl / name for name in ('mscorlib.dll', 'System.dll', 'System.Core.dll', *extra_bcl)]
    refs += [engine / f'UnityEngine.{name}.dll' for name in ('CoreModule', *modules)]
    if ui:
        refs += [engine / 'UnityEngine.dll', data / 'UnityExtensions' / 'Unity' / 'GUISystem' / 'UnityEngine.UI.dll']
    return refs


def compile_compat(sources, out, references, defines=()):
    arguments = [
        '/noconfig',
        '/target:library',
        '/nostdlib+',
        '/unsafe',
        '/nowarn:0105,0108,0162,0168,0169,0219,0414,0649',
    ]
    arguments += [f'/define:{name}' for name in defines]
    arguments += [f'/r:{ref}' for ref in references]
    return run_csc([*arguments, *sources], out)


def unity_editor_references(data):
    managed = data / 'Managed'
    refs = [managed / 'UnityEditor.dll', managed / 'UnityEngine.dll']
    refs.append(data / 'UnityExtensions' / 'Unity' / 'GUISystem' / 'UnityEngine.UI.dll')
    psp2 = data / 'PlaybackEngines' / 'PSP2Player' / 'UnityEditor.PSP2.Extensions.dll'
    if psp2.is_file():
        refs.append(psp2)
    return refs


def compile_editor(sources, out, references, defines=()):
    arguments = ['/target:library', '/nowarn:0162,0168,0169,0219,0414,0618,0649']
    arguments += [f'/define:{name}' for name in defines]
    arguments += [f'/r:{ref}' for ref in references]
    return run_csc([*arguments, *sources], out)
