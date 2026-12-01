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


def test_args_line():
    assert vita.args_line(['-example-heartbeat 5', '-example-mute']) == '-example-heartbeat 5 -example-mute'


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
