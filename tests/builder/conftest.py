"""The builder's tests run against a made-up port in %TEMP% (VITAKIT_PORT_ROOT), with no game files."""

import os
import tempfile
from pathlib import Path

PORT_TOML = """
[game]
name = "Example Game"
slug = "ex"
exe = "Example Game.exe"
steam_folder = "Example Game"
steam_app_id = "1"
env_prefix = "EX"
source_unity = "2020.3.49f1"

[target]
unity = "2018.2.19f1"

[builder]
content_id = "IV0000-EXMP00001_00-EXAMPLEGAMEVITA0"
execution_order = { "UnityEngine.UI.ToggleGroup" = 10, "GlobalManager" = -50 }
"""

ROOT = Path(tempfile.mkdtemp(prefix='vitakit-builder-test-'))
(ROOT / 'port.toml').write_text(PORT_TOML, encoding='utf-8')
os.environ['VITAKIT_PORT_ROOT'] = str(ROOT)
os.environ.setdefault('VITA_PORT_KIT_HOME', str(ROOT / 'kit-home'))
