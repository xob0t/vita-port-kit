"""Build the PS Vita player from the translated project without Unity, in one go.

    python -m vitakit.builder.make [--out dir] [--vpk] [--serial]

Lays out the build folder (package.py), writes the serialized data and streams (build.py), builds the game code
module (il2cpp.py), then runs the port's finish hook: what the port's pipeline does to the editor's build (such as
sorting globalgamemanagers' lists, setting its build GUID, adding native plugins, and patching boot.config). With
--vpk the port's package hook packages it like the pipeline's `package` stage.

port.toml's [builder] options change what it does around that (docs/builder.md):

- code_module_beside_data: the code module is built on a thread beside the data files: il2cpp
  reads the project's plugins and Unity's files, and the data pass reads the project, so neither waits for the
  other. The one thing the module takes from the data is g_PSP2FileCount, the number of data files, which goes
  into its ApplicationInfo.o. The thread uses the number the folder has (or builds/'s, or the record hook's);
  when the data pass ends with another number, the module is built again with it (il2cpp's object cache makes
  that the conversion and the link). --serial: the data first, then the module.
- remove_stale: the data files an older build left in the folder that this one didn't write are removed, so a
  reused folder ends like a new one (they would ship in the VPK and count in g_PSP2FileCount).
- incomplete_marker: <out>.incomplete beside the folder until the build is whole.
- build_lock: make.py run on its own holds the port's build lock (the lock hook) while it writes.

The record hook gets the build's numbers at the end.
"""

import argparse
import sys
import threading
import time
from pathlib import Path

from . import build as data
from . import hooks, il2cpp, package, paths
from .paths import progress


def make(out=paths.OUT, serial=None):
    """Build the whole player into out. serial: the code module after the data (default: not
    [builder] code_module_beside_data)."""
    hooks.load()
    out = Path(out)
    if serial is None:
        serial = not paths.OPTIONS['code_module_beside_data']
    # Before the data's minutes: from a deeper folder IL2CPP can't read Unity's files.
    il2cpp.check_path_lengths()
    start = time.time()
    marker = None
    if paths.OPTIONS['incomplete_marker']:
        marker = paths.build_incomplete(out)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f'make.py started {time.strftime("%Y-%m-%d %H:%M:%S")}', encoding='utf-8')
    with progress.display():
        with progress.step('Preparing the build folder', timed=True):
            paths.builtin_shaders()
            package.vita_folder(out)
        code = CodeModule(out, None if serial else predicted_data_files(out))
        if not serial:
            code.start()
        try:
            with progress.step('Reading the project', timed=True):  # its asset index: minutes the first time
                build = data.Build(out, platform='vita')
            data.write_all(build)
        except BaseException:
            if code.thread:
                progress.console.print('The data pass failed: waiting for the code module to stop')
                code.join()
            raise
        written = time.time()
        if paths.OPTIONS['remove_stale']:
            remove_stale(out, build)
        files = il2cpp.data_file_count(out)
        if serial:
            code.run()
        else:
            code.join()
            if code.data_files != files:
                progress.console.print(
                    f'Code module: built for {code.data_files} data files, the data pass wrote {files}: again'
                )
                code.data_files = files
                code.run()
        times = code.times
        if finish := hooks.get('finish'):
            with progress.step("The port's finishing steps", timed=True):
                finish(out)
        if record := hooks.get('record'):
            with progress.step('Recording the build', timed=True):
                record(
                    out,
                    {
                        'data_files': files,
                        'data_seconds': written - start,
                        'code_times': times,
                        'code_seconds': code.seconds,
                        'code_runs': code.runs,
                    },
                )
    if marker is not None:
        marker.unlink()  # whole: package and the console tools take it now
    if times['reused']:
        progress.console.print('Code module: reused, its inputs have not changed')
    else:
        steps = ', '.join(f'{k} {times[k]:.0f} s' for k in ('unitylinker', 'il2cpp', 'compile', 'link') if k in times)
        progress.console.print(f'Code module: {steps}')
    if not serial:
        progress.console.print(f'Data pass {written - start:.0f} s, the code module beside it ({code.seconds:.0f} s)')
    progress.done(f'Built {out} in {time.time() - start:.0f} s')
    return times


class CodeModule:
    """il2cpp.build on a thread (or not), for a given number of data files (None: those in the folder when it
    runs)."""

    def __init__(self, out, data_files, swap=None):
        self.out, self.data_files, self.swap = out, data_files, swap
        self.thread, self.error, self.times, self.seconds, self.runs = None, None, None, 0, 0

    def run(self):
        start = time.time()
        with progress.step('Code module', timed=True):
            self.times = il2cpp.build(self.out, data_files=self.data_files, swap=self.swap)
        self.seconds += time.time() - start
        self.runs += 1

    def start(self):
        def body():
            try:
                self.run()
            except BaseException as e:  # raised again by join, on the main thread
                self.error = e

        self.thread = threading.Thread(target=body, name='code module', daemon=True)
        self.thread.start()

    def join(self):
        self.thread.join()
        self.thread = None
        if self.error:
            raise self.error


def remove_stale(out, build):
    """Remove the data files of an older build that this one didn't write (streams of files that have none now, old
    bundles), so a reused folder ends like a new one: they would ship in the VPK and count in g_PSP2FileCount."""
    media = out / 'Media'
    kept = {'boot.config', 'Resources/unity default resources'}  # package.vita_folder's
    for path in sorted(p for p in media.rglob('*') if p.is_file()):
        name = path.relative_to(media).as_posix()
        if il2cpp.is_code_output('Media/' + name) or name in kept:
            continue
        if name not in build.written:
            progress.console.print(f'Removing {name}: an older build wrote it, this one did not')
            path.unlink()


def predicted_data_files(out):
    """The number of data files the data pass will leave in `out`, before it runs: the files it has, else builds/'s
    (the pipeline's build folder), else the record hook's last count (hooks.get('record').data_files(out), if the
    hook has one)."""
    if any((out / 'Media').glob('level*')):
        return il2cpp.data_file_count(out)
    if out != paths.OUT and any((paths.OUT / 'Media').glob('level*')):
        return il2cpp.data_file_count(paths.OUT)
    record = hooks.get('record')
    recorded = getattr(record, 'data_files', None)
    if recorded is not None and (count := recorded(out)) is not None:
        return count
    return il2cpp.data_file_count(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--out', type=Path, default=paths.OUT)
    parser.add_argument('--vpk', action='store_true', help="also package it as a VPK beside the folder (the port's)")
    parser.add_argument('--serial', action='store_true', help='the code module after the data, not beside it')
    args = parser.parse_args(argv)
    hooks.load()
    package_hook = hooks.get('package')
    if args.vpk and package_hook is None:
        parser.error("--vpk: the port's hooks register no 'package'")
    # Under the port's build lock, as its pipeline's build and package are: no other writer between the .incomplete
    # marker and its removal, and none while the VPK is packed (build_lock).
    with paths.build_lock('builder: make.py'):
        make(args.out, True if args.serial else None)
        if args.vpk:
            package_hook(args.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
