"""Where the shared tools live: one copy per user for every port.

    %LOCALAPPDATA%\\vita-port-kit        (VITA_PORT_KIT_HOME overrides it)

Downloaded and extracted tools go in versioned folders below it (unity-2018.2.19f1, assetripper-2.0.0,
mono.cecil-0.10.0-beta6, ...), so ports that need different versions share the folder without clashing. Unity
editors stay in %LOCALAPPDATA%\\Unity\\Editors, where Unity Hub puts them.
"""

import os
from pathlib import Path


def local_app_data():
    return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')


def tools_home():
    """The folder the shared tools are installed in."""
    if override := os.environ.get('VITA_PORT_KIT_HOME'):
        return Path(override)
    return local_app_data() / 'vita-port-kit'


HOME = tools_home()
# Unity editors installed by setup (or Unity Hub): <EDITORS>/<version>/Editor/Unity.exe
EDITORS = local_app_data() / 'Unity' / 'Editors'


def tool(name):
    """<HOME>/<name>: a shared tool's folder, e.g. tool('assetripper-2.0.0')."""
    return HOME / name
