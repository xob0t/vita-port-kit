"""vita.py, drive.py, livearea.py and run_player.py: what they take from port.toml, without a console."""

import hashlib

from vitakit.downgrade import drive, livearea, lock, run_player, vita


def test_console_paths(make_port):
    root = make_port()
    assert vita.REMOTE == 'ux0:/data/example'
    assert vita.ARGS == 'ux0:/data/example/args.txt'
    assert vita.SAVES == 'ux0:/data/Example'
    assert vita.APP == 'ux0:/app/EXMP00001'
    assert vita.CONSOLE_RECORD == 'ux0:/app/EXMP00001/example-sync.json'
    assert vita.NOT_RUNNING == 'EXAMPLE_GAME_NOT_RUNNING'
    assert root / 'artifacts' / 'vita' == vita.OUT
    assert vita.console()['test_saves'] is False


def test_console_paths_of_a_port_with_test_saves(make_port):
    make_port('data_folder = "ExampleData"\ntest_saves = true\n')  # more keys of the fixture's [vita] table
    assert vita.REMOTE == 'ux0:/data/ExampleData'
    assert vita.console()['test_saves'] is True
    assert drive.real_saves() == '-example-real-saves'


def test_probe_flag_and_data_folder_use_assets_flag(make_port, monkeypatch, tmp_path):
    """vita.py, drive.py, run_player.py and pipeline.py all follow [assets] flag (default prefix.lower()), falling back
    to [game] slug when [assets] is absent."""
    from vitakit.downgrade.pipeline import Pipeline

    make_port('test_saves = true\n\n[assets]\nprefix = "Demo"\ngame_assembly = "Recovered.Demo"\n')
    assert vita.REMOTE == 'ux0:/data/demo'
    assert vita.console()['flag'] == '-demo-'
    assert drive.flag('heartbeat') == '-demo-heartbeat'
    assert drive.real_saves() == '-demo-real-saves'
    assert Pipeline().scenes_option == '-demoScenes'

    captured = []
    monkeypatch.setattr(run_player.user32, 'CreateDesktopW', lambda *a: 1)

    def capture_cmdline(args):
        captured.extend(args)
        raise RuntimeError('stop')

    monkeypatch.setattr(run_player.subprocess, 'list2cmdline', capture_cmdline)
    try:
        run_player.run(tmp_path / 'Game.exe', tmp_path / 'run.log', [])
    except RuntimeError as error:
        assert str(error) == 'stop'
    assert '-demo-windowed' in captured
    assert '-demo-mute' in captured

    make_port('[assets]\nprefix = "Demo"\nflag = "custom"\ngame_assembly = "Recovered.Demo"\n')
    assert vita.REMOTE == 'ux0:/data/custom'
    assert vita.console()['flag'] == '-custom-'
    assert drive.flag('shot') == '-custom-shot'
    assert Pipeline().scenes_option == '-customScenes'


def test_args_line():
    import re

    import pytest

    from vitakit import assets

    # Exact regex from src/vitakit/assets/compat/ProbeFiles.cs (Args): "([^"]*)"|(\S+)
    probe_cs = assets.path('compat/ProbeFiles.cs').read_text(encoding='utf-8')
    assert r'Regex.Matches(text, "\"([^\"]*)\"|(\\S+)")' in probe_cs
    csharp_args = re.compile(r'"([^"]*)"|(\S+)')

    def parse_csharp(line):
        return [m.group(1) if m.group(1) is not None else m.group(2) for m in csharp_args.finditer(line)]

    assert vita.args_line([]) == ''
    assert parse_csharp(vita.args_line([])) == []

    # Whole flag string starting with '-' splits on whitespace.
    line = vita.args_line(['-example-heartbeat 5', '-example-mute'])
    assert line == '-example-heartbeat 5 -example-mute'
    assert parse_csharp(line) == ['-example-heartbeat', '5', '-example-mute']

    # Non-flag values with spaces or tabs are quoted and round-trip intact.
    flags = ['-x-level', 'Finale - Vault|1 The Gold Vault', '-x-note', 'a\tb', '-x-num', '-5']
    line = vita.args_line(flags)
    assert line == '-x-level "Finale - Vault|1 The Gold Vault" -x-note "a\tb" -x-num -5'
    assert parse_csharp(line) == flags
    assert vita.split_args(line) == flags

    # Leading/trailing whitespace in a non-flag value is preserved through quoting.
    spaced = ['-x-name', '  Station Square  ']
    assert parse_csharp(vita.args_line(spaced)) == spaced

    # Empty strings are ignored (so `args ""` clears args.txt).
    assert vita.args_line(['']) == ''

    # Double quotes are refused because ProbeFiles.Args cannot escape them.
    for bad in (['-x-level', 'say "hi"'], ['-x-level', 'a"b'], ['-x-level "Finale - Vault"']):
        with pytest.raises(ValueError, match='double quotes'):
            vita.args_line(bad)


def test_args_command_test_saves_and_quotes(make_port, monkeypatch, capsys):
    import argparse

    import pytest

    make_port('test_saves = true\n')
    written = []
    monkeypatch.setattr(vita, 'set_args', lambda flags: (line := vita.args_line(flags), written.append(line))[0])

    # -example-real-saves inside a quoted value is not mistaken for the real-saves flag.
    args = argparse.Namespace(
        command='args',
        build=None,
        show=False,
        rest=['-example-level', 'Test -example-real-saves Level'],
    )
    vita.dispatch(args)
    out = capsys.readouterr().out
    assert 'keeps its saves in ux0:/data/example/test' in out
    assert 'WARNING' not in out
    assert written == ['-example-level "Test -example-real-saves Level"']

    # Double quote produces a clean SystemExit from the CLI.
    bad_args = argparse.Namespace(command='args', build=None, show=False, rest=['-example-level', 'bad "quote"'])
    with pytest.raises(SystemExit, match='double quotes'):
        vita.dispatch(bad_args)


def test_drive_quoted_flags_round_trip(make_port, monkeypatch):
    make_port()
    assert drive.shot_names('-example-level "Finale - Vault|1 The Gold Vault" -example-shot 5 title') == ('title', None)
    sent = []

    def fake_vita(*args, **_kwargs):
        sent.append(args)
        if args[0] == 'launch':
            return 'Launched'
        if args == ('log',):
            return 'new run log\n'
        return ''

    monkeypatch.setattr(drive, 'vita', fake_vita)
    monkeypatch.setattr(drive.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(drive.console, 'quit_game', lambda: (False, 'quit: not running'))
    drive.session('quoted', '-example-level "Finale - Vault|1 The Gold Vault" -example-heartbeat 5', '')
    assert sent[0] == ('args', '--', '-example-level', 'Finale - Vault|1 The Gold Vault', '-example-heartbeat', '5')
    assert vita.args_line(sent[0][2:]) == '-example-level "Finale - Vault|1 The Gold Vault" -example-heartbeat 5'


def test_keep_awake_starts_once(monkeypatch):
    import threading

    started = threading.Event()
    stop = threading.Event()
    calls = []
    monkeypatch.setattr(vita, '_awake', None)
    monkeypatch.setattr(vita, 'nudge', lambda: (calls.append(1), started.set()))
    monkeypatch.setattr(vita.time, 'sleep', lambda _: stop.wait())
    try:
        vita.keep_awake()
        first = vita._awake
        assert first is not None and first.daemon
        assert started.wait(timeout=2)
        vita.keep_awake()
        assert vita._awake is first
        assert calls == [1]
    finally:
        monkeypatch.setattr(vita, '_awake', None)
        stop.set()


def test_fingerprint():
    data = b'xxxx' + b'LIBIL2CPP_PRX\0' + bytes(0x30 - 14) + (0x12345678).to_bytes(4, 'little')
    assert vita.fingerprint(data) == 0x12345678
    assert vita.fingerprint(b'nothing') is None


def test_shot_names(make_port):
    make_port()
    assert drive.shot_names('-example-shot 5 title -example-heartbeat 5') == ('title', None)
    assert drive.shot_names('-example-shots 10 run.png') == (None, 'run')
    try:
        drive.shot_names('-example-shot 5 ../escape')
    except ValueError as error:
        assert 'a screenshot is a name' in str(error)
    else:
        raise AssertionError('a path was taken for a screenshot name')


def test_drive_prefix_shot_style_allows_paths(make_port, monkeypatch):
    make_port('shot_style = "prefix"\n')
    seen = []
    monkeypatch.setattr(drive.sys, 'argv', ['drive.py', 'tag1', '-example-shots 5 ux0:data/example/run 30', 'wait 1'])
    monkeypatch.setattr(drive.lock, 'ours', lambda _name: True)
    monkeypatch.setattr(drive, 'session', lambda tag, flags, steps: seen.append((tag, flags, steps)))
    drive.main()
    assert seen == [('tag1', '-example-shots 5 ux0:data/example/run 30', 'wait 1')]


def test_run_player_desktop(make_port):
    make_port()
    assert run_player.desktop_name_of_port() == 'example-runs'
    make_port('[downgrade]\ndesktop = "example-game-runs"')
    assert run_player.desktop_name_of_port() == 'example-game-runs'


LIVEAREA = """
[livearea.sources]
"wide.png" = ["wide.png", "{wide}"]
"logo.png" = ["logo.png", "{logo}"]
[livearea.images]
"icon0.png" = {{ source = "wide.png", crop = [0, 0, 64, 64] }}
"bg0.png" = {{ source = "wide.png" }}
"gate.png" = {{ source = "logo.png", logo = 0.92 }}
"pic0.png" = {{ source = "wide.png" }}
"""


def test_livearea_from_port_toml(make_port, tmp_path):
    from PIL import Image

    pictures = tmp_path / 'pictures'
    pictures.mkdir()
    Image.new('RGB', (616, 353), (200, 30, 30)).save(pictures / 'wide.png')
    logo = Image.new('RGBA', (400, 200), (0, 0, 0, 0))
    logo.paste((255, 255, 255, 255), (100, 50, 300, 150))
    logo.save(pictures / 'logo.png')
    digests = {name: hashlib.sha256((pictures / f'{name}.png').read_bytes()).hexdigest() for name in ('wide', 'logo')}
    root = make_port(LIVEAREA.format(**digests))
    store = root / 'work' / 'livearea' / 'store'
    store.mkdir(parents=True)
    for name in ('wide.png', 'logo.png'):  # cached: nothing is downloaded
        (store / name).write_bytes((pictures / name).read_bytes())
    out = livearea.generate()
    sizes = {name: Image.open(out / name).size for name in livearea.FILES}
    assert sizes == livearea.SIZES
    assert all(Image.open(out / name).mode == 'P' for name in livearea.FILES)  # 8-bit indexed
    assert 'transparency' in Image.open(out / 'gate.png').info
    stamp = (out / 'stamp.txt').read_text()
    assert livearea.generate() == out
    assert (out / 'stamp.txt').read_text() == stamp


PORT_LIVEAREA = """
SOURCES = {{'wide.png': ('https://example.invalid/wide.png', '{wide}')}}
EXTRA = __import__('pathlib').Path(__file__).resolve().parents[2] / 'work' / 'extra.bin'


def inputs():
    return [EXTRA]


def compose(paths):
    from PIL import Image

    image = Image.open(paths['wide.png']).convert('RGB')
    return {{name: image.resize(size).quantize(16) for name, size in SIZES.items()}}


SIZES = {{'icon0.png': (128, 128), 'bg0.png': (840, 500), 'gate.png': (280, 158), 'pic0.png': (960, 544)}}
"""


def test_livearea_port_module_inputs(make_port, tmp_path):
    """A port's livearea module's inputs() are part of the stamp: a change to one makes the images again."""
    import sys

    from PIL import Image

    wide = tmp_path / 'wide.png'
    Image.new('RGB', (616, 353), (20, 30, 200)).save(wide)
    digest = hashlib.sha256(wide.read_bytes()).hexdigest()
    root = make_port('[livearea]\nmodule = "port_livearea_inputs"\n')
    here = root / 'tools' / 'downgrade'
    here.mkdir(parents=True, exist_ok=True)
    (here / 'port_livearea_inputs.py').write_text(PORT_LIVEAREA.format(wide=digest), encoding='utf-8')
    store = root / 'work' / 'livearea' / 'store'
    store.mkdir(parents=True)
    (store / 'wide.png').write_bytes(wide.read_bytes())
    (root / 'work' / 'extra.bin').write_bytes(b'one')
    try:
        out = livearea.generate()
        first = (out / 'stamp.txt').read_text()
        livearea.generate()
        assert (out / 'stamp.txt').read_text() == first
        (root / 'work' / 'extra.bin').write_bytes(b'two')
        livearea.generate()
        assert (out / 'stamp.txt').read_text() != first
    finally:
        sys.modules.pop('port_livearea_inputs', None)
        if str(here) in sys.path:
            sys.path.remove(str(here))


def test_lock_is_person_and_keep_awake():
    assert lock.is_person('user: playing 12:00')
    assert lock.is_person('USER: testing')
    assert not lock.is_person('coordinator: sync 12:00')
    assert vita.KEEP_AWAKE_SECONDS == 10


def test_livearea_custom_module_files(make_port, tmp_path, monkeypatch):
    import sys

    from PIL import Image

    src = tmp_path / 'wide.png'
    Image.new('RGB', (128, 128), (10, 20, 30)).save(src)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    root = make_port('[livearea]\nmodule = "custom_livearea"\n')
    downgrade = root / 'tools' / 'downgrade'
    downgrade.mkdir(parents=True)
    (downgrade / 'custom_livearea.py').write_text(
        f"""from PIL import Image
from vitakit.downgrade.livearea import indexed

FILES = ['icon0.png', 'bg0.png', 'gate.png', 'pic0.png', 'splash.png']
SOURCES = {{'wide.png': ('https://example.invalid/wide.png', {digest!r})}}

def compose(paths):
    image = Image.open(paths['wide.png']).convert('RGB')
    return {{
        'icon0.png': indexed(image),
        'bg0.png': indexed(image),
        'gate.png': indexed(image),
        'pic0.png': indexed(image),
        'splash.png': image,
    }}
""",
        encoding='utf-8',
    )
    store = root / 'work' / 'livearea' / 'store'
    store.mkdir(parents=True)
    (store / 'wide.png').write_bytes(src.read_bytes())
    monkeypatch.delitem(sys.modules, 'custom_livearea', raising=False)
    try:
        out = livearea.generate()
        assert (out / 'splash.png').exists()
        assert Image.open(out / 'splash.png').mode == 'RGB'
        assert Image.open(out / 'icon0.png').mode == 'P'
        (out / 'splash.png').unlink()
        livearea.generate()
        assert (out / 'splash.png').exists()
    finally:
        sys.modules.pop('custom_livearea', None)


class FakeFTP:
    """In-memory FTP server for testing vita.sync_files without contacting a console."""

    def __init__(self, files=None, fail_delete=None):
        self.files = dict(files or {})  # full path -> (bytes, modify)
        self.fail_delete = dict(fail_delete or {})  # full path -> exception (or callable)
        self.deleted = []
        self.tick = 1
        self.closed = False

    def cwd(self, directory):
        prefix = directory.rstrip('/') + '/'
        if not any(path.startswith(prefix) for path in self.files):
            raise vita.ftplib.error_perm('550 No such directory')

    def mkd(self, _directory):
        return None

    def mlsd(self, directory, facts=()):
        del facts
        prefix = directory.rstrip('/') + '/'
        entries = {}
        for path, (data, modify) in self.files.items():
            if not path.startswith(prefix):
                continue
            rest = path[len(prefix) :]
            if '/' in rest:
                entries.setdefault(rest.split('/', 1)[0], {'type': 'dir'})
            else:
                entries[rest] = {'type': 'file', 'size': str(len(data)), 'modify': modify}
        return list(entries.items())

    def retrbinary(self, cmd, callback):
        path = cmd.removeprefix('RETR ')
        if path not in self.files:
            raise vita.ftplib.error_perm('550 File not found')
        callback(self.files[path][0])

    def storbinary(self, cmd, fp, blocksize=8192):
        del blocksize
        path = cmd.removeprefix('STOR ')
        self.tick += 1
        self.files[path] = (fp.read(), f'202612011200{self.tick:02d}')

    def delete(self, path):
        if path in self.fail_delete:
            action = self.fail_delete[path]
            raise action() if callable(action) else action
        if path not in self.files:
            raise vita.ftplib.error_perm('550 File not found')
        del self.files[path]
        self.deleted.append(path)

    def rename(self, src, dst):
        if src not in self.files:
            raise vita.ftplib.error_perm('550 No such file')
        self.files[dst] = self.files.pop(src)

    def close(self):
        self.closed = True


def test_sync_files_deletes_removed_files(make_port, monkeypatch, tmp_path):
    import json

    make_port()
    app = vita.APP
    keep_data = b'keep-bytes'
    keep_sha = hashlib.sha1(keep_data).hexdigest()
    old_data = b'old-plugin'
    old_sha = hashlib.sha1(old_data).hexdigest()
    new_data = b'new-bytes'
    record = {
        'state': 'clean',
        'by': 'prev',
        'at': '2026-12-01 10:00:00',
        'files': {
            'keep.bin': [keep_sha, str(len(keep_data)), '20261201100000'],
            'Media/Plugins/old.suprx': [old_sha, str(len(old_data)), '20261201100000'],
        },
    }
    fake = FakeFTP(
        {
            f'{app}/keep.bin': (keep_data, '20261201100000'),
            f'{app}/Media/Plugins/old.suprx': (old_data, '20261201100000'),
            f'{app}/sce_sys/untracked.dat': (b'leave-me', '20261201100000'),
            vita.CONSOLE_RECORD: (json.dumps(record).encode(), '20261201100000'),
        }
    )
    monkeypatch.setattr(vita, 'ftp', lambda: fake)
    monkeypatch.setattr(vita.engine, 'require_complete', lambda _build: None)
    monkeypatch.setattr(vita.engine, 'vita_app_files', lambda _build: [('keep.bin', keep_data), ('new.bin', new_data)])
    vita.sync_files(tmp_path)
    assert f'{app}/Media/Plugins/old.suprx' in fake.deleted
    assert f'{app}/Media/Plugins/old.suprx' not in fake.files
    assert f'{app}/new.bin' in fake.files
    assert f'{app}/sce_sys/untracked.dat' in fake.files  # never deletes files outside the record
    final_record = json.loads(fake.files[vita.CONSOLE_RECORD][0].decode())
    assert final_record['state'] == 'clean'
    assert sorted(final_record['files']) == ['keep.bin', 'new.bin']


def test_sync_files_keeps_record_consistent_when_delete_fails(make_port, monkeypatch, tmp_path):
    import json

    import pytest

    make_port()
    app = vita.APP
    keep_data = b'keep'
    keep_sha = hashlib.sha1(keep_data).hexdigest()
    stuck_data = b'stuck'
    stuck_sha = hashlib.sha1(stuck_data).hexdigest()
    already_gone_sha = hashlib.sha1(b'gone').hexdigest()
    record = {
        'state': 'clean',
        'by': 'prev',
        'at': '2026-12-01 10:00:00',
        'files': {
            'keep.bin': [keep_sha, str(len(keep_data)), '20261201100000'],
            'stuck.bin': [stuck_sha, str(len(stuck_data)), '20261201100000'],
            'already_gone.bin': [already_gone_sha, '4', '20261201100000'],
        },
    }
    fake = FakeFTP(
        {
            f'{app}/keep.bin': (keep_data, '20261201100000'),
            f'{app}/stuck.bin': (stuck_data, '20261201100000'),
            vita.CONSOLE_RECORD: (json.dumps(record).encode(), '20261201100000'),
        },
        fail_delete={f'{app}/stuck.bin': vita.ftplib.error_perm('550 Permission denied')},
    )
    monkeypatch.setattr(vita, 'ftp', lambda: fake)
    monkeypatch.setattr(vita.engine, 'require_complete', lambda _build: None)
    monkeypatch.setattr(vita.engine, 'vita_app_files', lambda _build: [('keep.bin', keep_data)])
    vita.sync_files(tmp_path)
    # stuck.bin failed to delete and is still on the console, so it stays in the record for the next sync.
    # already_gone.bin is not on the console, so it is pruned.
    final_record = json.loads(fake.files[vita.CONSOLE_RECORD][0].decode())
    assert final_record['state'] == 'clean'
    assert 'stuck.bin' in final_record['files']
    assert 'already_gone.bin' not in final_record['files']
    assert 'stuck.bin' in json.loads(vita.MANIFEST.read_text())

    # Network failure on second delete after first succeeded: record reflects the first deletion and keeps the second.
    record2 = {
        'state': 'clean',
        'by': 'prev',
        'at': '2026-12-01 10:00:00',
        'files': {
            'keep.bin': [keep_sha, str(len(keep_data)), '20261201100000'],
            'a_gone.bin': [stuck_sha, str(len(stuck_data)), '20261201100000'],
            'b_drop.bin': [stuck_sha, str(len(stuck_data)), '20261201100000'],
        },
    }
    fake2 = FakeFTP(
        {
            f'{app}/keep.bin': (keep_data, '20261201100000'),
            f'{app}/a_gone.bin': (stuck_data, '20261201100000'),
            f'{app}/b_drop.bin': (stuck_data, '20261201100000'),
            vita.CONSOLE_RECORD: (json.dumps(record2).encode(), '20261201100000'),
        },
        fail_delete={f'{app}/b_drop.bin': OSError('connection dropped')},
    )
    monkeypatch.setattr(vita, 'ftp', lambda: fake2)
    monkeypatch.setattr(vita.time, 'sleep', lambda _s: None)
    with pytest.raises(OSError, match='connection dropped'):
        vita.sync_files(tmp_path)
    partial_record = json.loads(fake2.files[vita.CONSOLE_RECORD][0].decode())
    assert partial_record['state'] == 'syncing'
    assert 'a_gone.bin' not in partial_record['files']
    assert 'b_drop.bin' in partial_record['files']


def test_drive_dark_and_do_steps(make_port, monkeypatch):
    make_port()
    calls = []
    sleeps = []
    log_calls = 0

    def fake_vita(*args, quiet=False, check=True):
        nonlocal log_calls
        del quiet, check
        calls.append(args)
        if args[0] == 'launch':
            return 'Launched'
        if args[0] == 'log':
            log_calls += 1
            return 'old log\n' if log_calls == 1 else 'new log\n'
        if args[:2] == ('args', '--show'):
            return 'args.txt: (empty)'
        if args[0] == 'do':
            return 'ok'
        return ''

    monkeypatch.setattr(drive.sys, 'argv', ['drive.py', 'dark-test', '-example-heartbeat 5', ''])
    monkeypatch.setattr(drive, 'vita', fake_vita)
    monkeypatch.setattr(drive.console, 'quit_game', lambda: (False, 'quit: not running'))
    monkeypatch.setattr(drive, 'fetch_shots', lambda _f, _o: None)
    monkeypatch.setattr(drive.time, 'sleep', lambda s: sleeps.append(s))

    drive.session('dark-test', '-example-heartbeat 5', 'dark 3; do perf; do press ps; do release ps')
    do_commands = [args[1] for args in calls if args[0] == 'do']
    assert do_commands == ['screen off', 'nosleep on; screen on', 'perf', 'press ps', 'release ps']
    assert 3.0 in sleeps


def test_drive_do_press_releases_on_cleanup(make_port, monkeypatch):
    import pytest

    make_port()
    calls = []
    log_calls = 0

    def fake_vita(*args, quiet=False, check=True):
        nonlocal log_calls
        del quiet, check
        calls.append(args)
        if args[0] == 'launch':
            return 'Launched'
        if args[0] == 'log':
            log_calls += 1
            return 'before\n' if log_calls == 1 else 'after\n'
        if args[:2] == ('args', '--show'):
            return 'args.txt: (empty)'
        if args == ('do', 'boom'):
            raise drive.Failed('boom failed')
        return 'ok'

    monkeypatch.setattr(drive.sys, 'argv', ['drive.py', 'held-test', '-example-heartbeat 5', ''])
    monkeypatch.setattr(drive, 'vita', fake_vita)
    monkeypatch.setattr(drive.console, 'quit_game', lambda: (False, 'quit: not running'))
    monkeypatch.setattr(drive, 'fetch_shots', lambda _f, _o: None)
    monkeypatch.setattr(drive.time, 'sleep', lambda _s: None)

    # A raw `do press` left held when the session ends or fails is released in cleanup.
    with pytest.raises(SystemExit, match='session failed'):
        drive.session('held-test', '-example-heartbeat 5', 'do press ps; do press cross; do boom')
    do_commands = [args[1] for args in calls if args[0] == 'do']
    assert 'release cross; release ps' in do_commands


def test_drive_quit_before_launch_without_sync(make_port, monkeypatch, capsys):
    import pytest

    make_port()
    events = []

    def fake_vita(*args, quiet=False, check=True):
        del quiet, check
        events.append(('vita', args))
        if args[0] == 'launch':
            return 'Launched'
        if args[0] == 'log':
            return 'before\n' if sum(1 for e in events if e[0] == 'vita' and e[1][0] == 'log') == 1 else 'after\n'
        if args[:2] == ('args', '--show'):
            return 'args.txt: (empty)'
        return 'ok'

    monkeypatch.setattr(drive, 'vita', fake_vita)
    monkeypatch.setattr(drive, 'fetch_shots', lambda _f, _o: None)
    monkeypatch.setattr(drive.time, 'sleep', lambda _s: None)

    # Without --sync, safe quit_game() runs; when another app (or none) runs, quit_all() is NOT called.
    monkeypatch.setattr(drive.sys, 'argv', ['drive.py', 't1', '-example-mute', ''])
    monkeypatch.setattr(
        drive.console, 'quit_game', lambda: events.append(('quit_game',)) or (False, 'quit: not running')
    )
    monkeypatch.setattr(drive.console, 'quit_all', lambda: events.append(('quit_all',)) or 'Quit')
    drive.session('t1', '-example-mute', '')
    assert ('quit_game',) in events
    assert ('quit_all',) not in events

    # When perf can't tell which app runs, drive logs a line and falls back to unconditional quit_all().
    events.clear()
    monkeypatch.setattr(
        drive.console,
        'quit_game',
        lambda: events.append(('quit_game',)) or (None, "quit: perf can't tell which app runs, so nothing was quit"),
    )
    drive.session('t2', '-example-mute', '')
    assert ('quit_game',) in events
    assert ('quit_all',) in events
    assert 'falling back to unconditional quit' in capsys.readouterr().out

    # When quit_game() already sent quit all and the game still runs, abort without launching.
    events.clear()
    monkeypatch.setattr(
        drive.console,
        'quit_game',
        lambda: events.append(('quit_game',)) or (None, 'quit: sent quit all (ok), but EXMP00001 still runs'),
    )
    with pytest.raises(SystemExit, match='still runs'):
        drive.session('t3', '-example-mute', '')
    assert ('quit_all',) not in events
    assert not any(e[0] == 'vita' and e[1][0] == 'launch' for e in events)

    # With --sync, sync already quits the game, so quit_before_launch is skipped.
    events.clear()
    monkeypatch.setattr(drive.sys, 'argv', ['drive.py', 't4', '-example-mute', '', '--sync'])
    monkeypatch.setattr(drive.console, 'quit_game', lambda: events.append(('quit_game',)) or (True, 'Quit'))
    drive.session('t4', '-example-mute', '')
    assert ('quit_game',) not in events
    assert ('vita', ('sync',)) in events
