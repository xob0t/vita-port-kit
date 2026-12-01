"""Paths the Unity-free build reads and writes, from the port (vitakit.port) and the shared tools (vitakit.home).

    PROJECT    work/<slug>-<target>-vita: the translated project the pipeline's rules produce
    REFERENCE  builds/<slug>-<target>-vita-unity[-diag]: the player Unity built from it, the checks' reference
    OUT        builds/<slug>-<target>-vita[-diag]: the pipeline's build folder
    WORK       work/builder: scratch space and caches
    EDITOR_DATA  Unity's Editor/Data: setup's extracted copy, <HOME>/unity-<target>/Editor/Data, else an installed
               editor's, <EDITORS>/<target>/Editor/Data
    SDK        the PS Vita SDK: common.vita_sdk(), SCE_PSP2_SDK_DIR, else <HOME>/psp2-sdk/sdk

With [builder] shared_work, work/ and EDITOR_DATA are taken with their junctions resolved (useful when worktrees
or build snapshots junction work/ to a main checkout): the shader-program, UI-sprite and code-module caches key on
these paths, so every checkout then uses the same caches.
"""

import contextlib
import os
import sys
from pathlib import Path

from vitakit import common, home, port

from . import hooks, options
from . import ui as progress  # noqa: F401  (the builder's modules import it from here)

PORT = port.current()
OPTIONS = options.current()
ROOT = PORT.root
SLUG = PORT.game.slug
TARGET = PORT.target_unity
SHARED_WORK = Path(os.path.realpath(PORT.work)) if OPTIONS['shared_work'] else PORT.work
# The translated project the pipeline's rules produce (pipeline.py project --platform vita).
PROJECT = SHARED_WORK / f'{SLUG}-{TARGET}-vita'
# Whether the project has the parity probe in (pipeline.py project --diag); its builds go to -diag folders.
DIAG_MARKER = PROJECT / 'ProjectSettings' / 'downgrade-diag.txt'
DIAG = DIAG_MARKER.exists() and DIAG_MARKER.read_text(encoding='utf-8') == 'True'
# The player Unity built from that project (pipeline.py build --platform vita --unity): the reference the
# checks compare against.
REFERENCE = PORT.builds / (f'{SLUG}-{TARGET}-vita-unity' + ('-diag' if DIAG else ''))
REFERENCE_MEDIA = REFERENCE / 'Media'
# Files taken from Unity's installers (CGIncludes, the PS Vita player and its shader includes, IL2CPP):
# what setup extracted from them into the shared tools folder, or an installed editor's.
UNITY_FILES = home.tool(f'unity-{TARGET}')
INSTALLED_EDITOR = home.EDITORS / TARGET / 'Editor'
EDITOR_DATA = UNITY_FILES / 'Editor' / 'Data'
if not EDITOR_DATA.exists():
    EDITOR_DATA = INSTALLED_EDITOR / 'Data'
if OPTIONS['shared_work']:
    EDITOR_DATA = Path(os.path.realpath(EDITOR_DATA))
# The Windows build's player and tools, which only an installed editor has.
INSTALLED_EDITOR_DATA = INSTALLED_EDITOR / 'Data'
CGINCLUDES = EDITOR_DATA / 'CGIncludes'
PSP2_PLAYER = EDITOR_DATA / 'PlaybackEngines' / 'PSP2Player'
# Sony's PS Vita SDK: SCE_PSP2_SDK_DIR (setup sets it for the user), else setup's copy in the shared tools folder.
SDK = common.vita_sdk()
PSP2CGC = SDK / 'host_tools' / 'bin' / 'psp2cgc.exe'
# Scratch space and outputs.
WORK = SHARED_WORK / 'builder'
# The pipeline's build folder (pipeline.py build --platform vita).
OUT = PORT.builds / (f'{SLUG}-{TARGET}-vita' + ('-diag' if DIAG else ''))

# Unity's built-in shader source (Sprites/Default, Unlit/Transparent and the engine's shaders the
# build compiles), from Unity's download server, pinned by hash.
BUILTIN_SHADERS_URL = 'https://download.unity3d.com/download_unity/06990f28ba00/builtin_shaders-2018.2.19f1.zip'
BUILTIN_SHADERS_SHA256 = 'cf29363ba6832f1e420defa4db3493d78c2f6f1aceacfa0817e7cd8fedb40d00'
BUILTIN_SHADERS = WORK / 'builtin_shaders'


def builtin_shaders():
    """The unpacked built-in shader source, fetched and checked on first use."""
    if not (BUILTIN_SHADERS / 'DefaultResourcesExtra').exists():
        import zipfile

        archive = common.download(
            BUILTIN_SHADERS_URL,
            WORK / 'builtin_shaders_zip' / BUILTIN_SHADERS_URL.rsplit('/', 1)[1],
            BUILTIN_SHADERS_SHA256,
        )
        with zipfile.ZipFile(archive) as z:
            z.extractall(BUILTIN_SHADERS)
    return BUILTIN_SHADERS


# <build>.incomplete, beside a PS Vita build folder ([builder] incomplete_marker): written before the builder's first
# write into the folder and removed by make.py when the build is whole (data, code module, the finish hook). The
# pipeline's package and vita.py refuse the folder while it is there (pipeline.require_complete): a build that stopped
# at IL2CPP leaves the new player data beside the last build's code module.
build_incomplete = common.build_incomplete


BUILD_LOCK = 'vita-build'
BUILD_LOCK_WAIT = OPTIONS['build_lock_wait']  # how long build.py and make.py, run on their own, wait for the lock


@contextlib.contextmanager
def build_lock(holder, wait=None):
    """Hold vita-build while the builder writes a build folder ([builder] build_lock), as the port's pipeline.py build
    does: build.py on its own wrote the shared build's data unlocked, so a full build could remove the .incomplete
    marker in the middle of it and package or the console's install take the half-written data as whole. Nothing to
    take when this job already holds it (the pipeline calls make.make under it). The lock is vitakit.downgrade.lock's
    (the ports' tools/downgrade/lock.py), or the port's 'lock' hook (hooks.py). Without the option, nothing is held."""
    if not OPTIONS['build_lock']:
        yield
        return
    lock = hooks.get('lock')
    if lock is None:
        from vitakit.downgrade import lock
    wait = BUILD_LOCK_WAIT if wait is None else wait
    if lock.ours(BUILD_LOCK):
        yield
        return
    if hasattr(lock, 'join_job_ending_with_this_process'):
        lock.join_job_ending_with_this_process()
    if lock.take(BUILD_LOCK, holder, wait, process=True) != 0:
        sys.exit(f'{holder}: another job held {BUILD_LOCK} for {wait:.0f} s; try again later.')
    try:
        yield
    finally:
        lock.release(BUILD_LOCK, holder)
