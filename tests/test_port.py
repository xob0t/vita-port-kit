from pathlib import Path

import pytest

from vitakit import home, port

TOML = """
[game]
name = "Example"
slug = "ex"
exe = "Example.exe"
steam_folder = "Example"
steam_app_id = "1"
env_prefix = "EX"
source_unity = "2020.3.49f1"

[target]
unity = "2018.2.19f1"

[livearea]
title_id = "EXMP00001"
"""


def test_load(tmp_path):
    (tmp_path / 'port.toml').write_text(TOML, encoding='utf-8')
    p = port.load(tmp_path)
    assert p.game.slug == 'ex'
    assert p.game.gog_folder is None
    assert p.work == tmp_path.resolve() / 'work'
    assert p.env_name('GAME') == 'EX_GAME'
    assert p.extra['livearea']['title_id'] == 'EXMP00001'


def test_find_root_from_subfolder(tmp_path, monkeypatch):
    (tmp_path / 'port.toml').write_text(TOML, encoding='utf-8')
    sub = tmp_path / 'tools' / 'downgrade'
    sub.mkdir(parents=True)
    monkeypatch.delenv('VITAKIT_PORT_ROOT', raising=False)
    monkeypatch.setattr('sys.argv', [str(sub / 'pipeline.py')])
    assert port.find_root() == tmp_path


def test_find_root_missing(tmp_path, monkeypatch):
    monkeypatch.setenv('VITAKIT_PORT_ROOT', str(tmp_path))
    with pytest.raises(port.PortNotFound):
        port.find_root()


def test_home_override(monkeypatch, tmp_path):
    monkeypatch.setenv('VITA_PORT_KIT_HOME', str(tmp_path))
    assert home.tools_home() == Path(tmp_path)


def test_section(tmp_path):
    (tmp_path / 'port.toml').write_text(TOML, encoding='utf-8')
    p = port.load(tmp_path)
    assert p.section('livearea') == {'title_id': 'EXMP00001'}
    assert p.section('doctor') == {}


def test_build_lock_command_prefers_the_ports_lock(make_port):
    import sys

    from vitakit import build

    root = make_port()
    assert build.lock_command() == [sys.executable, '-m', 'vitakit.downgrade.lock']
    own = root / 'tools' / 'downgrade' / 'lock.py'
    own.parent.mkdir(parents=True)
    own.write_text('', encoding='utf-8')
    assert build.lock_command() == [sys.executable, own]
