"""Build the game for the PS Vita and/or Windows from your copy of it: set up, then run the pipeline's stages in order.
A port's root build.py calls main(); the paths below are the port's.

    uv run build.py                      # the VPK: builds/<slug>-2018.2.19f1-vita.vpk
    uv run build.py --unity              # the VPK built by the Unity editor (a port whose PS Vita player the builder
                                         # makes: builds/<slug>-2018.2.19f1-vita-unity.vpk)
    uv run build.py --windows            # a Windows (Mono) player: builds/<slug>-2018.2.19f1/<exe>
    uv run build.py --vita --il2cpp      # the VPK and a Windows IL2CPP player
    uv run build.py --dry-run            # list the stages, run nothing

Runs tools/setup.py for the targets (it installs what is missing and skips what is there), then the port's
tools/downgrade/pipeline.py: rip (skipped while the export matches the game, AssetRipper and its settings), project,
build and, for the PS Vita, package. With [setup] vita = "builder" the PS Vita player is built without the Unity
editor (tools/builder), from Unity's files that setup extracts into the shared home; --unity builds it with the
editor instead, as the Windows players are. The stages run under the vita-build or pc-build lock (the port's
tools/downgrade/lock.py, else vitakit.downgrade.lock), waiting for another job's pipeline to finish first.
"""

import argparse
import contextlib
import importlib
import os
import subprocess
import sys
from pathlib import Path

from vitakit import port
from vitakit.common import default_game, player_exe, registry_env, root_too_long, vita_build_mode
from vitakit.downgrade import progress

STAGES = ('rip', 'project', 'build', 'package')
RETRY = 'Fix what it says above and run uv run build.py again: it picks up where it stopped.'
LOCK_NOT_TAKEN = 75  # lock.py run's exit code when the lock stayed held


def paths():
    p = port.current()
    return p.root, p.tools / 'downgrade' / 'pipeline.py', p.tools / 'setup.py'


def lock_command():
    """The command that runs the stages under a build lock: the port's own tools/downgrade/lock.py when it has one,
    else the kit's."""
    own = port.current().tools / 'downgrade' / 'lock.py'
    return [sys.executable, own] if own.is_file() else [sys.executable, '-m', 'vitakit.downgrade.lock']


def environment():
    """This process's variables, with what setup has just set for the user winning over an older value this shell
    started with."""
    env = {**os.environ, 'VITAKIT_PORT_ROOT': str(port.current().root)}  # the kit's modules run as -m find it
    for name in ('SCE_PSP2_SDK_DIR', 'SCE_ROOT_DIR', port.current().env_name('GAME')):
        value = registry_env(name, 'user')
        if value:
            env[name] = value
    return env


def run(failed, command, env=None):
    """Run a command; stop with failed (what to tell the user) when it fails."""
    code = subprocess.run([str(c) for c in command], env=env or environment(), check=False).returncode
    if code:
        progress.fail(f'\nbuild.py: {failed} (exit code {code}).')


def plan(args):
    """[(stage, pipeline.py arguments, what it makes)] in order, from --from on: the rip, every target's project stage
    (they share the compiled tools in work/bin), the builds, then the PS Vita's package."""
    p = port.current()
    slug, target, exe = p.game.slug, p.target_unity, player_exe()
    game = ['--game', args.game] if args.game else []
    steps = []
    if not rip_current(args):
        steps.append(('rip', ['rip', *game], f'work/rip-{target}'))
    if args.vita:
        steps.append(('project', ['project', '--platform', 'vita', *game], f'work/{slug}-{target}-vita'))
    if args.windows or args.il2cpp:
        steps.append(('project', ['project', '--platform', 'windows', *game], f'work/{slug}-{target}'))
    editor = ['--unity'] if args.unity else []
    vita = f'builds/{slug}-{target}-vita' + ('-unity' if args.unity else '')
    if args.vita:
        steps.append(('build', ['build', '--platform', 'vita', *editor, *game], vita))
    if args.windows:
        steps.append(('build', ['build', '--platform', 'windows', *game], f'builds/{slug}-{target}/{exe}'))
    if args.il2cpp:
        arguments = ['build', '--platform', 'windows', '--backend', 'il2cpp', *game]
        steps.append(('build', arguments, f'builds/{slug}-{target}-il2cpp/{exe}'))
    if args.vita:
        steps.append(('package', ['package', *editor, *game], f'{vita}.vpk'))
    first = STAGES.index(args.start)
    return [step for step in steps if STAGES.index(step[0]) >= first]


def parallel_builds(steps):
    """The steps in groups to run in turn: the builds of different Unity projects (the PS Vita's, the Windows one)
    together, since each editor imports on one thread; the Windows Mono and IL2CPP builds share a project, which one
    editor at a time may open, so they stay apart. Every other step is a group of its own."""
    groups = []
    for step in steps:
        project = 'vita' if 'vita' in step[1] else 'windows'
        last = groups[-1] if groups else None
        if (
            step[0] == 'build'
            and last
            and last[0][0] == 'build'
            and project not in {('vita' if 'vita' in s[1] else 'windows') for s in last}
        ):
            last.append(step)
        else:
            groups.append([step])
    return groups


def port_pipeline():
    """The port's Pipeline (its tools/downgrade/pipeline.py's PIPELINE)."""
    here = str(port.current().tools / 'downgrade')
    if here not in sys.path:
        sys.path.insert(0, here)
    return importlib.import_module('pipeline').PIPELINE


def rip_current(args):
    """Whether work/rip-<version> is the export of this game with this AssetRipper and its settings
    (Pipeline.rip_is_current); the rip stage itself always exports again."""
    if args.start != 'rip':
        return True
    if not paths()[1].exists():  # no pipeline of the port's yet: rip
        return False
    pipeline = port_pipeline()
    target = port.current().target_unity
    rip = port.current().work / f'rip-{target}'
    if not (rip / pipeline.rip_stamp_name).exists():  # no export yet
        return False
    game = Path(args.game) if args.game else default_game()
    return pipeline.rip_is_current(game, rip, target)


def build(args):
    """The pipeline's stages, in this process, under a build lock."""
    root, pipeline, _ = paths()
    steps = plan(args)
    if not steps:
        progress.done('Nothing to run from that stage for these targets.')
        return
    env = environment()
    for group in parallel_builds(steps):
        if len(group) == 1:
            stage, arguments, output = group[0]
            progress.console.print(f'\nbuild.py: pipeline.py {" ".join(arguments)}  ->  {output}')
            run(f'pipeline.py {stage} failed. {RETRY}', [sys.executable, pipeline, *arguments], env)
        else:
            run_together(group, env)
    made = [root / output for _, _, output in steps if output.startswith('builds/')]
    progress.done('\nDone:\n' + '\n'.join(f'  {path}' for path in made))


def run_together(group, env):
    """Builds side by side, each one's output in artifacts/build.py-<platform>.out, shown when all are done."""
    root, pipeline, _ = paths()
    outputs = root / 'artifacts'
    outputs.mkdir(exist_ok=True)
    running = []
    for _, arguments, output in group:
        platform = arguments[arguments.index('--platform') + 1] if '--platform' in arguments else 'build'
        log_path = outputs / f'build.py-{platform}.out'
        progress.console.print(f'\nbuild.py: pipeline.py {" ".join(arguments)}  ->  {output}  (output: {log_path})')
        command = [str(c) for c in [sys.executable, pipeline, *arguments]]
        with log_path.open('w', encoding='utf-8') as out:
            process = subprocess.Popen(command, env=env, stdout=out, stderr=subprocess.STDOUT)
        running.append((arguments, log_path, process))
    progress.console.print(f'build.py: {len(running)} builds running side by side')
    with progress.display(), contextlib.ExitStack() as steps:
        for arguments, log_path, _ in running:
            name = ' '.join(a for a in arguments if not a.startswith('-'))
            steps.enter_context(progress.following(f'pipeline.py {name}', log_path))
        codes = [process.wait() for _, _, process in running]
    failed = []
    for (arguments, log_path, _), code in zip(running, codes, strict=True):
        lines = log_path.read_text(encoding='utf-8', errors='replace').splitlines()
        progress.console.print(f'\nbuild.py: pipeline.py {" ".join(arguments)} (exit code {code}):')
        progress.console.print('\n'.join(lines[-8:]), markup=False, highlight=False)
        if code:
            failed.append(' '.join(arguments))
    if failed:
        progress.fail(f'\nbuild.py: {"; ".join(failed)} failed. {RETRY}')


def parser():
    p = port.current()
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument('--vita', action='store_true', help='the PS Vita VPK (the default without --windows/--il2cpp)')
    result.add_argument('--windows', action='store_true', help='a Windows player with Mono')
    result.add_argument('--il2cpp', action='store_true', help='a Windows player with IL2CPP (as the Vita runs code)')
    result.add_argument('--game', metavar='FOLDER', help=f"{p.game.name}, if not in Steam's or GOG's default folder")
    result.add_argument('--vita-sdk', metavar='PATH', help='your own PS Vita SDK, an archive or a folder')
    if vita_build_mode() == 'builder':
        result.add_argument(
            '--unity',
            action='store_true',
            help='build the VPK with the Unity editor instead of the builder: installs the editor, needs a Unity '
            'license (setup patches it with unigate)',
        )
    result.add_argument('--skip-setup', action='store_true', help='go straight to the pipeline')
    result.add_argument(
        '--no-unigate', action='store_true', help="keep the editor's license checks (your editor has a license)"
    )
    result.add_argument(
        '--from',
        dest='start',
        choices=STAGES,
        default='rip',
        help='start at this stage (the earlier ones are done); rip is skipped anyway while the export is current',
    )
    result.add_argument(
        '--wait',
        type=float,
        default=6 * 3600,
        metavar='SECONDS',
        help="how long to wait for another job's pipeline (the build lock); default 6 hours",
    )
    result.add_argument('--dry-run', action='store_true', help='list the setup command and the stages, run nothing')
    result.add_argument('--locked', action='store_true', help=argparse.SUPPRESS)  # build.py under lock.py run
    return result


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    args = parser().parse_args(argv)
    args.unity = getattr(args, 'unity', False)
    if not (args.vita or args.windows or args.il2cpp):
        args.vita = True
    root, _, setup_script = paths()
    # First, before setup's downloads: from a deeper folder the build fails at IL2CPP, well into it.
    targets = [t for t in ('vita', 'windows', 'il2cpp') if getattr(args, t)]
    if problem := root_too_long([t for t in targets if t != 'windows'] or None):
        progress.fail(f'build.py: {problem}')
    if args.locked or os.environ.get(port.current().env_name('LOCK')):
        build(args)
        return
    flags = [f'--{t}' for t, on in (('vita', args.vita), ('windows', args.windows), ('il2cpp', args.il2cpp)) if on]
    setup = [sys.executable, setup_script, *flags, '--then-build']
    setup += ['--game', args.game] if args.game else []
    setup += ['--vita-sdk', args.vita_sdk] if args.vita_sdk else []
    setup += ['--no-unigate'] if args.no_unigate else []
    setup += ['--unity'] if args.unity and args.vita else []
    name = 'vita-build' if args.vita else 'pc-build'
    if args.dry_run:
        if not args.skip_setup:
            print('setup: ' + ' '.join(map(str, ['uv run tools/setup.py', *setup[2:]])))
        print(f'then, under the {name} lock:')
        for stage, arguments, output in plan(args):
            print(f'  {stage:8} uv run tools/downgrade/pipeline.py {" ".join(arguments)}  ->  {output}')
        return
    if not args.skip_setup:
        run(f'setup stopped. {RETRY}', setup)
    # The stages under one build lock, so no other job's pipeline runs between them. lock run waits for the lock,
    # ends the editor with build.py if it is stopped, and releases the lock.
    holder = 'build.py: ' + ', '.join(targets)
    rerun = [sys.executable, root / 'build.py', '--locked', *argv]
    command = [*lock_command(), 'run', name, holder, '--wait', str(args.wait), '--']
    code = subprocess.run([str(c) for c in [*command, *rerun]], env=environment(), check=False).returncode
    if code == LOCK_NOT_TAKEN:
        progress.fail(f'\nbuild.py: another job held the {name} lock for {args.wait:.0f} s; try again later.')
    sys.exit(code)


def entry():
    """The port's build.py: main(), with Ctrl+C a message."""
    try:
        main()
    except KeyboardInterrupt:
        progress.fail('\nStopped. Run uv run build.py again to continue.')


if __name__ == '__main__':
    entry()
