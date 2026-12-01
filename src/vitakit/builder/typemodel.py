"""Models of the fields Unity's managed serializer writes for script classes.

typemodel/Program.cs reads the player's assemblies with Mono.Cecil; models() builds it on first
use with setup's .NET 8 SDK (common.DOTNET) and returns {(assembly, full name): model}. A model is a
'struct' node whose fields hold nodes of kind prim, string, pptr, array, struct, bitfield
(LayerMask) or curve (AnimationCurve).
"""

import hashlib
import json
import os
import subprocess
from pathlib import Path

from vitakit import common

from .paths import WORK, progress

SOURCE = Path(__file__).resolve().parent / 'typemodel'
DOTNET = common.DOTNET / 'dotnet.exe'  # the .NET 8 SDK setup installs in the shared tools folder
BUILD = WORK / 'typemodel'


def generator():
    digest = hashlib.sha256(b''.join((SOURCE / n).read_bytes() for n in ('Program.cs', 'Gen.csproj'))).hexdigest()
    dll, stamp = BUILD / 'bin' / 'TypeModelGen.dll', BUILD / 'stamp'
    if dll.exists() and stamp.exists() and stamp.read_text() == digest:
        return dll
    command = [
        DOTNET,
        'build',
        '-c',
        'Release',
        '--disable-build-servers',  # they would hold the .NET SDK's files, which pipeline.py clean deletes
        '-o',
        BUILD / 'bin',
        f'-p:BaseIntermediateOutputPath={BUILD / "obj"}/',
        f'-p:CecilPath={common.mono_cecil()}',
        SOURCE / 'Gen.csproj',
    ]
    progress.run('Building TypeModelGen', command, BUILD / 'build.log')
    stamp.write_text(digest)
    return dll


def models(managed, classes):
    """classes: iterable of (assembly file name, full class name)."""
    BUILD.mkdir(parents=True, exist_ok=True)
    requests, output = BUILD / 'requests.json', BUILD / 'models.json'
    requests.write_text(json.dumps([{'assembly': a, 'fullname': f} for a, f in sorted(set(classes))]), encoding='utf-8')
    generator_dll = generator()
    with progress.step(f'Reading the field models of {len(set(classes))} scripts'):
        result = run_generator(generator_dll, managed, requests, output)
    if result.returncode:
        tail = (result.stdout + result.stderr).splitlines()[-30:]
        raise RuntimeError(f'TypeModelGen failed ({result.returncode}):\n' + '\n'.join(tail))
    return {(e['assembly'], e['fullname']): e for e in json.loads(output.read_text(encoding='utf-8'))}


def run_generator(generator_dll, managed, requests, output):
    return subprocess.run(
        [str(DOTNET), str(generator_dll), str(managed), str(requests), str(output)],
        capture_output=True,  # it writes only its file; anything else (an error) would print through the bars
        text=True,
        errors='replace',
        env={**os.environ, 'DOTNET_ROOT': str(DOTNET.parent)},
        check=False,
    )
