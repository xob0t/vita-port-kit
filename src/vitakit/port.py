"""The port the kit is running for: its repository folder and its game, from the port's port.toml.

A port is a repository with a port.toml at its root:

    [game]
    name = "Example"              # for messages
    slug = "example"              # work/<slug>-<version>[-vita], builds/<slug>-...
    exe = "Example.exe"           # the PC release's executable, in its install folder
    steam_folder = "Example"      # steamapps/common/<steam_folder>
    steam_app_id = "123456"
    gog_folder = "Example"        # C:\\GOG Games\\<gog_folder>; leave out if there is no GOG release
    env_prefix = "EXAMPLE"        # EXAMPLE_GAME (install folder), EXAMPLE_VITA_HOST (console address)
    source_unity = "2021.3.45f1"  # the Unity version the PC release was built with

    [target]
    unity = "2018.2.19f1"         # the Unity the port rebuilds the game with

Other tables are the port's own; the kit hands them over as PORT.extra[<table>].

The root is found from VITAKIT_PORT_ROOT, else by walking up from the running script, else from the working
directory, to the first folder with a port.toml. Worktrees work the same way, since each has its own port.toml.
"""

import contextlib
import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

FILE = 'port.toml'


class PortNotFound(RuntimeError):
    pass


@dataclass(frozen=True)
class Game:
    name: str
    slug: str
    exe: str
    steam_folder: str
    steam_app_id: str
    env_prefix: str
    source_unity: str
    gog_folder: str | None = None


@dataclass(frozen=True)
class Port:
    root: Path
    game: Game
    target_unity: str
    extra: dict = field(default_factory=dict)

    @property
    def tools(self):
        return self.root / 'tools'

    @property
    def work(self):
        return self.root / 'work'

    @property
    def builds(self):
        return self.root / 'builds'

    @property
    def artifacts(self):
        return self.root / 'artifacts'

    def env_name(self, suffix):
        """<env_prefix>_<suffix>, e.g. env_name('GAME') -> 'EXAMPLE_GAME'."""
        return f'{self.game.env_prefix}_{suffix}'

    def section(self, name):
        """A table of the port's own (PORT.extra[name]), or {} when port.toml has none: [downgrade], [doctor],
        [livearea], [setup], [paths], [vita] (docs/downgrade.md lists the keys the kit reads)."""
        return self.extra.get(name, {})

    @property
    def flag(self):
        """The probe flag stem and default ux0:data folder: [assets] flag, else [assets] prefix in lower case (matching
        rendered compat C#), else [game] slug."""
        table = self.section('assets')
        return table.get('flag') or table.get('prefix', '').lower() or self.game.slug


_PACKAGE_ROOT = Path(__file__).resolve().parent


def _skip_script(script: Path):
    """Ignore sys.argv[0] when it points into the vitakit package itself, site-packages or a .venv (e.g. `python -m
    vitakit...` run from another checkout's virtual environment), so cwd selects the port."""
    if script.is_relative_to(_PACKAGE_ROOT):
        return True
    parts = {part.lower() for part in script.parts}
    return bool(parts & {'site-packages', 'dist-packages', '.venv'})


def _candidates():
    if explicit := os.environ.get('VITAKIT_PORT_ROOT'):
        yield Path(explicit).resolve()
        return
    if sys.argv and sys.argv[0] and sys.argv[0] not in ('-c', '-m'):
        script = Path(sys.argv[0]).resolve()
        if not _skip_script(script):
            yield script.parent
    yield Path.cwd().resolve()


def find_root():
    for start in _candidates():
        for folder in (start, *start.parents):
            if (folder / FILE).is_file():
                return folder
    raise PortNotFound(f'No {FILE} found above the running script or {Path.cwd()} (VITAKIT_PORT_ROOT overrides it).')


def load(root=None):
    root = Path(root) if root else find_root()
    data = tomllib.loads((root / FILE).read_text(encoding='utf-8'))
    game = data.pop('game')
    target = data.pop('target', {})
    return Port(
        root=root.resolve(),
        game=Game(**game),
        target_unity=target.get('unity', '2018.2.19f1'),
        extra=data,
    )


_port = None


def current():
    """The port this process runs for, loaded once."""
    global _port
    if _port is None:
        _port = load()
    return _port


@contextlib.contextmanager
def use(port_obj):
    """Temporarily bind `current()` to `port_obj` and restore the previous binding on exit."""
    global _port
    previous = _port
    _port = port_obj
    try:
        yield port_obj
    finally:
        _port = previous
