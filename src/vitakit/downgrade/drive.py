"""One console session under the shared vita-device lock (the caller wraps it in lock.py run): every press released,
the flags cleared, the game quit only when it is the running app, and the console held once for the whole session.
Sets the probe flags, launches, plays a scripted sequence of waits and button presses, then fetches the log and the
screenshots into work/runs/<tag>/ and quits the game.

    uv run -m vitakit.downgrade.lock run vita-device "example: boot" --wait 1800 -- \\
        uv run -m vitakit.downgrade.drive <tag> "<flags>" "<steps>" [--sync] [--real-saves]

    drive boot1 "-example-heartbeat 5 -example-shots 10 shot 5" "wait 40" --sync

steps: ';'-separated: `wait <s>`, `press <button>[+<button>...] [ms]` (pressed together, then released), `until <regex>
<timeout s>` (polls the log), `dark <s>` (the display off for s seconds for suspend/resume tests, then back on), `do
<command>` (one raw vitacompanion command; any `press` is tracked and released when the session ends).

Before launching without `--sync`, the session quits this app if it is still running (falling back to an unconditional
quit only when `perf` can't tell) so the launch never resumes an earlier run with stale flags. The flags are one
launch's (the player renames args.txt as it reads it, and the session clears them when it ends
before a launch reads them); every press is released, also when the session stops part way; the game is quit at the
end (only when it is the running app: another app is never quit), also after a launch whose reply was lost. Each step
of the end runs whatever the others did, and the session exits non-zero when one failed, when the launch wasn't
confirmed or when the launch wrote no log of its own.

The session holds the console once for all its steps: inside lock.py run (any port's), or, run alone, it takes the
vita-device lock itself (and stops if someone holds it) and hands it to its vita.py commands (<PREFIX>_HOLDER).

Screenshots, by port.toml's [vita] shot_style: "folder" (-<slug>-shot <s> <name> and -<slug>-shots <every> <name>
save <data_folder>/shots/<name>[-<s>].png), or "prefix" (each flag in [vita] shot_flags names a console path prefix,
whose matching files are fetched).

Saves ([vita] test_saves): a launch with flags plays on the scripted runs' own saves,
<data_folder>/test, so a test never writes over the player's; --real-saves (-<slug>-real-saves) plays on the
player's saves instead.
"""

import ftplib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from vitakit import port
from vitakit.common import vita_host
from vitakit.downgrade import lock
from vitakit.downgrade import vita as console

VITA = [sys.executable, '-m', 'vitakit.downgrade.vita']


def root():
    return port.current().root


def flag(name):
    """-<flag>-<name>: a probe flag."""
    return f'-{port.current().flag}-{name}'


def shots_folder():
    return console.console()['remote'] + '/shots'  # where the player saves screenshots (Probe.Shot), and only there


class Failed(Exception):
    """A vita.py command that exited non-zero, with its last words."""


def vita(*args, quiet=False, check=True):
    """vita.py's output. check: a non-zero exit raises Failed (a sync, flags or a press that didn't happen must
    stop the session, not go on as if it had)."""
    out = subprocess.run(
        [*VITA, *args],
        cwd=root(),
        env={**os.environ, 'VITAKIT_PORT_ROOT': str(root())},
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=False,
    )
    last = (out.stdout.strip().splitlines() or [out.stderr.strip()[-200:] or '?'])[-1]
    if not quiet or out.returncode:
        code = f' (exit code {out.returncode})' if out.returncode else ''
        print('vita', ' '.join(args), '->', last + code, flush=True)
    if check and out.returncode:
        raise Failed(f'vita.py {args[0]} failed (exit code {out.returncode}): {out.stderr.strip()[-300:] or last}')
    return out.stdout


def ftp():
    f = ftplib.FTP()
    f.connect(vita_host(), 1337, timeout=30)
    f.login()
    return f


SHOT_NAME = re.compile(r'[A-Za-z0-9_-]{1,48}')


def shot_names(flags):
    """The -<slug>-shot and -<slug>-shots names in flags, as the player takes them (Probe.ShotName: letters, digits, '-'
    and '_', a '.png' dropped): (single, series), each None when not asked for. A name the player would refuse (a
    path, say) raises ValueError, before anything is launched."""
    words = console.split_args(flags)
    found = []
    for name in (flag('shot'), flag('shots')):
        if name in words and words.index(name) + 2 < len(words):
            value = words[words.index(name) + 2]
            stem = value[:-4] if value.lower().endswith('.png') else value
            if not SHOT_NAME.fullmatch(stem):
                raise ValueError(
                    f'{name} {value}: a screenshot is a name (letters, digits, - and _), saved in {shots_folder()}'
                )
            found.append(stem)
        else:
            found.append(None)
    return found[0], found[1]


def fetch_shots(flags, out: Path):
    """The screenshots the flags asked for, fetched into out and deleted from the console ([vita] shot_style): the
    -<slug>-shot name's file and the -<slug>-shots name's <name>-<seconds>.png, nothing else, or each shot flag's
    path prefix."""
    if port.current().section('vita').get('shot_style', 'folder') == 'prefix':
        fetch_prefixes(flags, out)
        return
    shots = shots_folder()
    single, series = shot_names(flags)
    if single is None and series is None:
        return
    wanted = re.compile(
        '|'.join(
            ([re.escape(single) + r'\.png'] if single else []) + ([re.escape(series) + r'-\d+\.png'] if series else [])
        )
    )
    f = ftp()
    count = 0
    try:
        for leaf in [n.rsplit('/', 1)[-1] for n in f.nlst(shots + '/')]:
            if not wanted.fullmatch(leaf):
                continue
            part = out / (leaf + '.part')
            with open(part, 'wb') as file:
                f.retrbinary(f'RETR {shots}/{leaf}', file.write)
            part.replace(out / leaf)
            f.delete(f'{shots}/{leaf}')
            count += 1
    finally:
        f.quit()
    print(f'fetched {count} shots into {out}', flush=True)


def release(button):
    """Release a button (or a chord, a+b), tried three times; whether vita.py did it."""
    for _ in range(3):
        try:
            vita('do', '; '.join(f'release {b}' for b in reversed(button.split('+'))), quiet=True)
        except Failed as error:
            last = error
            time.sleep(1)
        else:
            print(f'drive: released {button}', flush=True)
            return True
    print(f'drive: WARNING {button} may still be held: {last}', flush=True)
    return False


def cleanup(name, failures, action):
    """One step of the session's end: run on its own, so a failed step (a log file that can't be written, a
    console that doesn't answer) doesn't skip the ones after it; a failure is recorded in failures."""
    try:
        if action() is False:
            failures.append(name)
    except (Failed, OSError, EOFError, ftplib.Error) as error:
        print(f'drive: {name} failed: {error}', flush=True)
        failures.append(name)


def fetch_prefixes(flags, out: Path):
    """Prefix-style screenshots: each [vita] shot_flags flag's value (its second word) is a console path prefix; the
    files under it are fetched and deleted."""
    words = console.split_args(flags)
    names = port.current().section('vita').get('shot_flags', [flag('shots')])
    for name in names:
        if name in words and words.index(name) + 2 < len(words):
            folder, stem = words[words.index(name) + 2].rsplit('/', 1)
            f = ftp()
            try:
                found = [n for n in f.nlst(folder) if n.rsplit('/', 1)[-1].startswith(stem)]
                for path in found:
                    leaf = path.rsplit('/', 1)[-1]
                    part = out / (leaf + '.part')
                    with open(part, 'wb') as file:
                        f.retrbinary(f'RETR {folder}/{leaf}', file.write)
                    part.replace(out / leaf)
                    f.delete(f'{folder}/{leaf}')
            finally:
                f.quit()
            print(f'fetched {len(found)} shots into {out}', flush=True)


def real_saves():
    """The flag that runs a scripted launch on the player's own saves, or None for a port without test saves."""
    return flag('real-saves') if console.console()['test_saves'] else None


def main():
    tag, flags, steps = sys.argv[1], sys.argv[2], sys.argv[3]
    if port.current().section('vita').get('shot_style', 'folder') != 'prefix':
        try:
            shot_names(flags)
        except ValueError as error:
            sys.exit(f'drive: {error}; nothing was launched')
    real = real_saves()
    words = console.split_args(flags)
    if real and '--real-saves' in sys.argv[4:] and real not in words:
        flags = f'{flags} {real}'
        words.append(real)
    if real and real in words:
        remote = console.console()['remote']
        print(
            f"drive: WARNING this session plays on the player's own saves ({remote}), not the scripted runs' "
            f'({remote}/test): whatever it reaches is saved over theirs. Back them up first.',
            flush=True,
        )
    # One session, one holder: every vita.py this session runs acts under the same hold of the console. Run alone
    # (not in lock.py run), each vita.py took the lock for its own command, so another job could take the console
    # between the flags' upload and the launch, or between a press and its release.
    holder = None
    if not lock.ours('vita-device'):
        holder = f'drive.py {os.getpid()}: {tag}'
        if lock.take('vita-device', holder, 0, process=True) != 0:
            sys.exit(f'drive: the console is held by "{lock.holder_of("vita-device")}"; nothing was launched')
        os.environ[lock.variable('HOLDER')] = holder  # the vita.py children's lock.ours
    try:
        session(tag, flags, steps)
    finally:
        if holder is not None:
            lock.release('vita-device', holder)


def quit_before_launch():
    """Quit a running instance of this app before uploading flags and launching, so launch never resumes a previous
    run with stale flags. Uses vita.quit_game(), which only quits this app; falls back to unconditional quit_all()
    only when perf can't tell which app runs."""
    quitted, message = console.quit_game()
    print(f'drive: {message}', flush=True)
    if quitted is None:
        if "perf can't tell which app runs" in message:
            print(
                "drive: perf can't tell which app runs; falling back to unconditional quit before launch",
                flush=True,
            )
            try:
                print(console.quit_all(), flush=True)
            except OSError as error:
                sys.exit(f'drive: quit before launch failed ({error}); nothing was launched')
        else:
            sys.exit(f'drive: {message}; nothing was launched')


def session(tag, flags, steps):
    out = port.current().work / 'runs' / tag
    out.mkdir(parents=True, exist_ok=True)
    for old in ('log.txt', 'log.stale.txt'):  # a tag run again: no log of the last session's left to read as this one's
        (out / old).unlink(missing_ok=True)
    if '--sync' in sys.argv:
        try:
            vita('sync')  # a failed sync would run the build before
        except Failed as error:
            sys.exit(f'drive: {error}; nothing was launched')
    else:
        quit_before_launch()
    held = []
    screen_off = False
    # Set before the launch is asked for: a launch whose "Launched" reply was lost (a timeout) may still have
    # started the game, which the session's end then quits (only if it is the running app: vita.py quit).
    tried = False
    stale = False
    failures = []
    # From the flags' upload on, whatever stops the session (a failure, Ctrl+C) clears flags no launch read: the
    # upload may have landed even when its reply was lost. Before (Nov 2026) an interrupt between the upload and
    # the session's try left them for the next launch.
    try:
        vita('args', '--', *console.split_args(flags))
        # The run before's whole log: a new run's differs. None on this console yet (a first run) is ''.
        before = vita('log', '--missing-ok', quiet=True)
    except BaseException as error:
        vita('args', '--', quiet=True, check=False)
        if isinstance(error, Failed):
            sys.exit(f'drive: {error}; nothing was launched')
        raise
    try:
        tried = True
        if 'Launched' not in vita('launch', check=False):
            failures.append('launch')
            sys.exit('drive: the launch was not confirmed (is the console busy with another app?)')
        started = time.time()
        for step in [s.strip() for s in steps.split(';') if s.strip()]:
            word, *rest = step.split()
            if word == 'wait':
                # The display kept on: when it goes off on its idle timer the system pauses the game.
                end = time.time() + float(rest[0])
                while time.time() < end:
                    time.sleep(min(5.0, max(0.0, end - time.time())))
                    vita('do', 'nosleep on; screen on', quiet=True, check=False)  # the next one tries again
            elif word == 'press':
                hold = rest[1] if len(rest) > 1 else '150'
                # A chord (right+cross: Future War 3 needs right held while jumping) presses and releases each.
                buttons = rest[0].split('+')
                for button in buttons:
                    if button not in held:
                        held.append(button)
                vita(
                    'do',
                    '; '.join(
                        [f'press {b}' for b in buttons]
                        + [f'wait {hold}ms']
                        + [f'release {b}' for b in reversed(buttons)]
                    ),
                    quiet=True,
                )
                for button in buttons:
                    if button in held:
                        held.remove(button)
                print(f'{time.time() - started:6.1f} press {rest[0]}', flush=True)
            elif word == 'dark':
                # The display off for s seconds, nothing sent meanwhile, then on: the system suspends the game while
                # the display is off, as for the PS button or standby, and resumes it after (the suspend test).
                if not rest:
                    sys.exit(f'unknown step {step!r}')
                screen_off = True
                vita('do', 'screen off', quiet=True)
                print(f'{time.time() - started:6.1f} dark {rest[0]}', flush=True)
                time.sleep(float(rest[0]))
                vita('do', 'nosleep on; screen on', quiet=True)
                screen_off = False
                print(f'{time.time() - started:6.1f} screen on', flush=True)
            elif word == 'do':
                # One vitacompanion command, as the words after "do" (no ';': steps split there). A `press` is tracked
                # in `held` so cleanup releases it if the script forgets or stops partway.
                if not rest:
                    sys.exit(f'unknown step {step!r}')
                verb = rest[0].lower()
                if verb == 'press' and len(rest) >= 2 and rest[1] not in held:
                    held.append(rest[1])
                reply = vita('do', ' '.join(rest), quiet=True).strip()[-200:]
                if verb == 'release' and len(rest) >= 2:
                    if rest[1].lower() == 'all':
                        held.clear()
                    elif rest[1] in held:
                        held.remove(rest[1])
                elif verb == 'screen' and len(rest) >= 2:
                    if rest[1].lower() == 'off':
                        screen_off = True
                    elif rest[1].lower() == 'on':
                        screen_off = False
                print(f'{time.time() - started:6.1f} do {" ".join(rest)} ->', reply, flush=True)
            elif word == 'until':
                pattern, limit = re.compile(rest[0]), float(rest[1])
                end = time.time() + limit
                while time.time() < end:
                    text = vita('log', quiet=True, check=False)
                    if text.strip() and text != before and pattern.search(text):
                        print(f'{time.time() - started:6.1f} until {rest[0]}: matched', flush=True)
                        break
                    time.sleep(5)
                else:
                    print(f'{time.time() - started:6.1f} until {rest[0]}: TIMED OUT', flush=True)
            else:
                sys.exit(f'unknown step {step!r}')
        time.sleep(2)
    except Failed as error:
        failures.append('session')
        print(f'drive: {error}; the session stopped there', flush=True)
    finally:
        if screen_off:
            cleanup('screen on', failures, lambda: vita('do', 'nosleep on; screen on', quiet=True))
        if held:
            buttons = '+'.join(held)
            cleanup(f'release {buttons}', failures, lambda: release(buttons))
        if tried:

            def collect():
                nonlocal stale
                text = vita('log', quiet=True)
                # The same text as before the launch: the player wrote no log of its own (it rotates log.txt as
                # it starts), so this is the previous run's, kept apart rather than recorded as this one's.
                stale = text == before
                (out / ('log.stale.txt' if stale else 'log.txt')).write_text(text, encoding='utf-8')
                if stale:
                    print(
                        "drive: WARNING the log is the previous run's; this launch wrote none (log.stale.txt)",
                        flush=True,
                    )

            cleanup('reading the log', failures, collect)
            # Only this game: vita.py quit asks perf which app runs first and never quits another one.
            cleanup('quit', failures, lambda: vita('quit') and None)

        def clear_flags():  # the flags are one launch's: if the launch never read them, they go now
            if vita('args', '--show', quiet=True).strip() not in ('', 'args.txt: (empty)'):
                vita('args', '--')

        cleanup('clearing the flags', failures, clear_flags)
        if tried:
            cleanup('fetching the shots', failures, lambda: fetch_shots(flags, out))
    if failures or stale:
        sys.exit(f'drive: {", ".join(failures + (["no log of its own"] if stale else []))} failed')


if __name__ == '__main__':
    main()
