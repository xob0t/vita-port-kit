import os
from pathlib import Path

import pytest

from vitakit import port

PORT_TOML = """
[game]
name = "Example"
slug = "example"
exe = "Example.exe"
steam_folder = "Example"
steam_app_id = "123450"
gog_folder = "Example"
env_prefix = "EXAMPLE"
source_unity = "2019.4.13f1"

[target]
unity = "2018.2.19f1"

[vita]
title_id = "EXMP00001"
saves_folder = "Example"
{extra}
"""


@pytest.fixture
def make_port(tmp_path, monkeypatch):
    """A port in a temporary folder, the current one: make_port(extra='[downgrade]\\n...') -> its root."""
    variables = [name for name in os.environ if name.startswith('EXAMPLE_') or name.endswith('VITA_HOST')]
    for name in variables:
        monkeypatch.delenv(name)
    monkeypatch.setattr('vitakit.common.registry_env', lambda name, scope: None)

    def make(extra='', root=None):
        root = Path(root or tmp_path / 'port')
        root.mkdir(parents=True, exist_ok=True)
        (root / 'port.toml').write_text(PORT_TOML.format(extra=extra), encoding='utf-8')
        monkeypatch.setenv('VITAKIT_PORT_ROOT', str(root))
        monkeypatch.setattr(port, '_port', None)
        return root.resolve()

    yield make
    port._port = None


@pytest.fixture
def kit_home(tmp_path, monkeypatch):
    """The shared home in a temporary folder."""
    from vitakit import home

    folder = tmp_path / 'home'
    folder.mkdir()
    monkeypatch.setattr(home, 'HOME', folder)
    return folder
