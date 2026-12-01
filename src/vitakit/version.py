"""The app's version on the PS Vita (param.sfo APP_VER, PlayerSettings.PSVita.appVersion), from the port's release tags.

The rule is the latest tag matching v[0-9]* reachable from HEAD (`git describe --tags --abbrev=0 --match "v[0-9]*"` in
the port's root): vMAJOR.MINOR.PATCH -> "0M.mp" and vMAJOR.MINOR -> "0M.m0" (v1.4.3 -> 01.43, v1.2 -> 01.20): APP_VER
is XX.YY. With no such tag, or a tag whose parts are not single digits (v1.10, v1.2.3-rc), the version is 01.00 and
the reason is logged. port.toml's [builder] app_version = "01.23" overrides it.

A git checkout needs its tags (a shallow CI clone needs fetch-depth 0 or fetch-tags). For release ZIPs built with
`git archive` (no `.git`), add a `VERSION` file containing `$Format:%(describe:tags=true,match=v[0-9]*)$` and one line
in `.gitattributes`: `VERSION export-subst`. When `.git` is absent, `VERSION` is read instead of running git.
"""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT = '01.00'
VERSION_FILE = 'VERSION'
TAG = re.compile(r'v(\d)\.(\d)(?:\.(\d))?')
DESCRIBE_SUFFIX = re.compile(r'-\d+-g[0-9a-f]+$')
APP_VER = re.compile(r'\d\d\.\d\d')


@dataclass(frozen=True)
class AppVersion:
    version: str  # "01.43"
    tag: str | None  # the tag it came from, or None
    why: str = ''  # why it is DEFAULT, or where an override came from

    def __str__(self):
        line = f'App version {self.version} (tag {self.tag or "none"})'
        return f'{line}: {self.why}' if self.why else line


def release_tag(root):
    """The latest v[0-9]* tag reachable from HEAD in root, or (None, why not)."""
    try:
        result = subprocess.run(
            ['git', 'describe', '--tags', '--abbrev=0', '--match', 'v[0-9]*'],
            cwd=Path(root),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        return None, f'git did not run ({error})'
    if result.returncode:
        reason = (result.stderr.strip().splitlines() or ['git describe failed'])[-1]
        return None, f'no v[0-9]* tag reachable from HEAD ({reason}); a shallow clone needs its tags fetched'
    return result.stdout.strip(), ''


def version_file_tag(root):
    """The release tag recorded in <root>/VERSION (filled in by `git archive` export-subst), or (None, why not)."""
    path = Path(root) / VERSION_FILE
    try:
        text = path.read_text(encoding='utf-8').strip()
    except OSError as error:
        return None, f'could not read {VERSION_FILE} ({error})'
    if not text:
        return None, f'{VERSION_FILE} is empty'
    if text.startswith('$Format:') and text.endswith('$'):
        return (
            None,
            f'{VERSION_FILE} has an unexpanded git archive placeholder (add "VERSION export-subst" to .gitattributes)',
        )
    return DESCRIBE_SUFFIX.sub('', text), ''


def from_tag(tag):
    """The APP_VER a release tag gives: (version, why it is the default instead)."""
    if tag is None:
        return DEFAULT, 'no release tag'
    match = TAG.fullmatch(tag)
    if not match:
        return DEFAULT, f'{tag} is not vM.m or vM.m.p with single digits (APP_VER is XX.YY)'
    major, minor, patch = match.groups()
    return f'0{major}.{minor}{patch or 0}', ''


def app_version(root, override=None):
    """The port's AppVersion: override ([builder] app_version), else VERSION when there is no .git, else its latest
    release tag (the module's doc)."""
    if override is not None:
        if not APP_VER.fullmatch(str(override)):
            raise ValueError(f'port.toml [builder] app_version {override!r}: APP_VER is XX.YY, e.g. "01.23"')
        return AppVersion(str(override), None, 'port.toml [builder] app_version')
    root = Path(root)
    git_entry = root / '.git'
    if git_entry.is_dir() or git_entry.is_file():
        tag, why = release_tag(root)
    elif (root / VERSION_FILE).is_file():
        tag, why = version_file_tag(root)
    else:
        tag, why = None, f'no .git or {VERSION_FILE} in {root}'
    version, bad = from_tag(tag) if tag else (DEFAULT, why)
    return AppVersion(version, tag, bad)


def of_port(port):
    """app_version for a vitakit.port.Port, with its [builder] app_version."""
    return app_version(port.root, port.section('builder').get('app_version'))
