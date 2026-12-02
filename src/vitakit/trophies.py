"""PS Vita trophy pack (TROPHY.TRP v2) builder, Steam fetcher, grade fitter, ID lock, validator and CLI.

    python -m vitakit.trophies fetch [--port DIR] [--force]
    python -m vitakit.trophies build [--out DIR] [--port DIR] [--offline] [--force]
    python -m vitakit.trophies verify [TROPHY.TRP] [--port DIR] [--no-pubcmd]
    python -m vitakit.trophies dump TROPHY.TRP [--extract DIR]

A port configures trophy structure and optional overrides in port.toml under [trophies] and commits a plain-text
ID lock (default `trophies.lock`) so trophy IDs never shift once shipped (docs/trophies.md). Achievement names,
descriptions, hidden flags, global unlock percentages and icons are fetched from Steam at build time into
`work/trophies/cache/` and are never committed in the port repository.

Both the editor-free builder (vitakit.builder) and the editor pipeline (vitakit.downgrade.pipeline) run fetch+build
automatically when [trophies] exists, writing TROPHY.TRP to `sce_sys/trophy/<np_comm_id>/TROPHY.TRP` and the runtime
key->id map to `Media/Plugins/trophies.tsv`. Offline with no cache, builds fall back to generated placeholders and
port.toml/lock text with a clear log line instead of crashing.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from vitakit import common, trophy_icons, trophy_steam
from vitakit import port as ports
from vitakit.downgrade import progress

TRP_MAGIC = 0xDCA24D00
TRP_VERSION = 2
TRP_HEADER_SIZE = 64
TRP_ENTRY_SIZE = 64
TRP_ALIGN = 16
TRP_HEADER_FMT = '>IIQIII20s16s'
TRP_ENTRY_FMT = '>32sQQI12s'

UNSIGNED_SIGNATURE = '<!--Sce-Np-Trophy-Signature: ' + ('x' * 320) + '-->\n'

MAX_TROPHIES = 128
# Sony's SceNpTrophy* buffers are 128 and 1024 bytes including the NUL terminator; psp2pubcmd rejects >= 128 / 1024.
MAX_NAME_BYTES = 127
MAX_DETAIL_BYTES = 1023
# Sony's psp2pubcmd enforces at most 3 lines for title-name and 1 line for each trophy's name.
MAX_TITLE_LINES = 3
MAX_NAME_LINES = 1
ICON0_SIZE = trophy_icons.ICON0_SIZE
TROPHY_ICON_SIZE = trophy_icons.TROPHY_ICON_SIZE

NP_COMM_ID_RE = re.compile(r'^[A-Z0-9]{9}_\d\d$')
VERSION_RE = re.compile(r'^\d\d\.\d\d$')
RETAIL_PREFIXES = ('NPWR',)

GRADE_MAP = {
    'b': 'B',
    'bronze': 'B',
    's': 'S',
    'silver': 'S',
    'g': 'G',
    'gold': 'G',
}
GRADE_POINTS = {'P': 0, 'B': 15, 'S': 30, 'G': 90}
POLICY_POINTS = {'large': (950, 1050), 'small': (285, 315), 'freemium': (15, 315)}
# Ideal PlayStation tier ratios (Gold, Silver, Bronze) in integer percent (sum = 100) for deterministic grade fitting.
IDEAL_GRADE_RATIOS = (15, 30, 55)

DEFAULT_LOCK_FILE = 'trophies.lock'
KEY_MAP_REL = Path('Media') / 'Plugins' / 'trophies.tsv'

_TOP_KEYS = {
    'np_comm_id',
    'policy',
    'version',
    'parental_level',
    'title',
    'detail',
    'icon',
    'icon_source',
    'icon_crop',
    'language',
    'languages',
    'lock_file',
    'platinum',
    'overrides',
}
_PLATINUM_KEYS = {'name', 'detail', 'icon', 'hidden'}
_OVERRIDE_KEYS = {'grade', 'hidden', 'name', 'detail', 'key', 'steam_name', 'exclude', 'icon'}

_PUBCMD_CANDIDATES = (
    Path(r'C:\Program Files (x86)\SCE\PSP2\Tools\Publishing Tools\bin\psp2pubcmd.exe'),
    Path(r'C:\Program Files\SCE\PSP2\Tools\Publishing Tools\bin\psp2pubcmd.exe'),
)


class TrophyError(ValueError):
    pass


@dataclass(frozen=True)
class TrophyOverride:
    grade: str | None = None  # 'G', 'S', or 'B'
    hidden: bool | None = None
    name: str | None = None
    detail: str | None = None
    key: str | None = None  # runtime key passed to Trophies.Unlock
    steam_name: str | None = None  # display-name match when Steam API name is unavailable
    exclude: bool = False
    icon: Path | None = None


@dataclass(frozen=True)
class PlatinumConfig:
    name: str
    detail: str
    icon: Path | None = None


@dataclass(frozen=True)
class TrophyConfig:
    np_comm_id: str
    policy: str  # 'large', 'small', or 'freemium'
    version: str
    parental_level: int
    title: str
    detail: str
    language: str
    languages: tuple[str, ...]
    lock_file: Path
    icon: Path | None
    icon_source: str | None
    icon_crop: tuple[int, int, int, int] | None
    platinum: PlatinumConfig | None
    overrides: dict[str, TrophyOverride]


@dataclass(frozen=True)
class GradeFit:
    grades: tuple[str, ...]  # 'G', 'S', or 'B' matching input order
    points: int
    feasible: bool
    counts: tuple[int, int, int]  # (gold, silver, bronze) across all items
    message: str | None = None


@dataclass(frozen=True)
class TrophyItem:
    id: int
    key: str | None  # None for platinum (unlocked automatically by firmware)
    grade: str  # 'P', 'G', 'S', or 'B'
    hidden: bool
    name: str
    detail: str
    icon: Path | None = None  # resolved PNG or source path; None means draw placeholder on build
    steam_id: str | None = None  # Steam API name (or display name) recorded in trophies.lock


@dataclass(frozen=True)
class TrophySet:
    np_comm_id: str
    policy: str  # 'large', 'small', or 'freemium'
    version: str  # 'XX.YY'
    parental_level: int
    title: str
    detail: str
    icon: Path | None
    platinum: TrophyItem | None
    items: tuple[TrophyItem, ...]
    # Optional extra Sony language SFM payloads: sony_code ('02') -> (title, detail, ((id, name, detail), ...))
    localized: dict[str, tuple[str, str, tuple[tuple[int, str, str], ...]]] = field(default_factory=dict)
    extra_warnings: tuple[str, ...] = ()

    @property
    def all_trophies(self) -> tuple[TrophyItem, ...]:
        return (self.platinum, *self.items) if self.platinum is not None else self.items

    @property
    def points(self) -> int:
        return sum(GRADE_POINTS[t.grade] for t in self.all_trophies)

    @property
    def warnings(self) -> list[str]:
        warnings: list[str] = list(self.extra_warnings)
        low, high = POLICY_POINTS[self.policy]
        pts = self.points
        if not (low <= pts <= high) and not any('points' in w.lower() for w in warnings):
            warnings.append(
                f'Trophy set {self.np_comm_id} totals {pts} points; Sony\'s "{self.policy}" policy expects '
                f'{low}-{high} (the firmware does not enforce points, but psp2pubcmd file_verify will flag it).'
            )
        if (
            self.policy == 'large'
            and not any(t.grade == 'G' for t in self.items)
            and not any('gold' in w.lower() for w in warnings)
        ):
            warnings.append(
                f'Trophy set {self.np_comm_id} uses policy "large" with no Gold trophy; '
                "Sony's psp2pubcmd file_verify requires at least one Gold trophy linked to the platinum."
            )
        return warnings


@dataclass(frozen=True)
class TrpEntry:
    name: str
    offset: int
    size: int
    flag: int
    data: bytes


@dataclass(frozen=True)
class TrpArchive:
    version: int
    file_size: int
    dev_flag: int
    sha1: bytes
    sha1_ok: bool
    entries: tuple[TrpEntry, ...]

    def get(self, name: str) -> TrpEntry | None:
        return next((e for e in self.entries if e.name == name), None)


@dataclass(frozen=True)
class PubcmdResult:
    returncode: int
    errors: tuple[str, ...]
    unexpected_errors: tuple[str, ...]
    warnings: tuple[str, ...]
    stdout: str

    @property
    def ok(self) -> bool:
        if self.unexpected_errors:
            return False
        return self.returncode == 0 or bool(self.errors)


def configured(port_obj=None) -> bool:
    """Whether port.toml defines a [trophies] table."""
    p = port_obj or ports.current()
    return bool(p.section('trophies'))


def trp_relpath(np_comm_id: str) -> Path:
    """Path of TROPHY.TRP inside the PS Vita app folder."""
    return Path('sce_sys') / 'trophy' / np_comm_id / 'TROPHY.TRP'


def _default_title_id(port_obj) -> str | None:
    if tid := port_obj.section('vita').get('title_id'):
        return tid
    content_id = port_obj.section('builder').get('content_id') or ''
    if len(content_id) >= 16:
        return content_id[7:16]
    return None


def _check_keys(table: dict, allowed: set[str], where: str):
    unknown = sorted(set(table) - allowed)
    if unknown:
        hint = ''
        if 'items' in unknown:
            hint = (
                ' — inline [[trophies.items]] was replaced by build-time Steam fetch + '
                '[trophies.overrides] + trophies.lock'
            )
        raise TrophyError(f'{where}: unknown key(s) {", ".join(unknown)} (known: {", ".join(sorted(allowed))}){hint}')


def _validate_str(
    value: object,
    where: str,
    *,
    max_bytes: int | None = None,
    max_lines: int | None = None,
    normalize_newlines: bool = False,
    check_control: bool = False,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise TrophyError(f'{where}: expected string, got {type(value).__name__}')
    if normalize_newlines:
        value = value.replace('\r\n', '\n').replace('\r', '\n')
    if not allow_empty and not value.strip():
        raise TrophyError(f'{where}: must not be empty')
    if check_control:
        for ch in value:
            code = ord(ch)
            if code < 0x20 and ch != '\n':
                raise TrophyError(f'{where}: must not contain control character 0x{code:02X}')
    if max_lines is not None:
        lines = value.count('\n') + 1
        if lines > max_lines:
            noun = 'line' if max_lines == 1 else 'lines'
            raise TrophyError(f'{where}: has {lines} lines, exceeds limit of {max_lines} {noun}')
    if max_bytes is not None:
        raw = value.encode('utf-8')
        if len(raw) > max_bytes:
            raise TrophyError(
                f'{where}: {len(raw)} UTF-8 bytes, exceeds limit of {max_bytes} bytes ({max_bytes + 1} with NUL)'
            )
    return value


def _require_bool(table: dict, key: str, where: str, default: bool = False) -> bool:
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, bool):
        raise TrophyError(f'{where}.{key}: expected boolean, got {type(value).__name__}')
    return value


def _resolve_path(raw: str, root: Path) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (root / path)


def _validate_key_token(key: str, where: str) -> str:
    if not isinstance(key, str) or not key.strip():
        raise TrophyError(f'{where}: key must be a non-empty string')
    if any(ch in key for ch in ('\t', '\r', '\n')):
        raise TrophyError(f'{where}: {key!r} must not contain tabs or newlines')
    for ch in key:
        if ord(ch) < 0x20:
            raise TrophyError(f'{where}: must not contain control character 0x{ord(ch):02X}')
    return key


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    ellipsis = '...'
    budget = max(0, max_bytes - len(ellipsis))
    trimmed = raw[:budget].decode('utf-8', errors='ignore').rstrip()
    return trimmed + ellipsis


def _sanitize_steam_text(text: str, *, max_bytes: int, single_line: bool, fallback: str) -> str:
    """Clean Steam-provided text so control characters, line breaks or overlong strings never break TRP packing."""
    cleaned = text.replace('\r\n', '\n').replace('\r', '\n')
    cleaned = ''.join(' ' if (ord(ch) < 0x20 and ch != '\n') else ch for ch in cleaned)
    if single_line:
        cleaned = ' '.join(cleaned.splitlines())
    cleaned = cleaned.strip()
    if not cleaned:
        cleaned = fallback
    return _truncate_utf8(cleaned, max_bytes)


def validate_np_comm_id(np_comm_id_val: str, where: str = '[trophies].np_comm_id') -> str:
    if not isinstance(np_comm_id_val, str) or not NP_COMM_ID_RE.fullmatch(np_comm_id_val):
        raise TrophyError(f'{where}: {np_comm_id_val!r} must be 12 characters matching ^[A-Z0-9]{{9}}_\\d\\d$')
    if any(np_comm_id_val.startswith(prefix) for prefix in RETAIL_PREFIXES):
        raise TrophyError(
            f'{where}: refusing {np_comm_id_val!r} — IDs starting with {", ".join(RETAIL_PREFIXES)} belong to retail '
            'PlayStation titles; use your homebrew title ID (e.g. "<TITLE_ID>_00")'
        )
    if np_comm_id_val.endswith(('_08', '_09')):
        raise TrophyError(
            f'{where}: refusing {np_comm_id_val!r} — Unity 2018.2 editor builds write the two-digit suffix verbatim '
            'as a C++ integer literal, making 08 and 09 invalid octal; use _00.._07 or _10.._99'
        )
    return np_comm_id_val


def parse_config(
    table: dict,
    *,
    root: Path,
    default_title: str = '',
    default_title_id: str | None = None,
) -> TrophyConfig:
    """Validate and parse port.toml's [trophies] table (structure and overrides only; no inline asset list)."""
    if not isinstance(table, dict) or not table:
        raise TrophyError('port.toml: [trophies] table is missing or empty')
    _check_keys(table, _TOP_KEYS, '[trophies]')

    comm_id = table.get('np_comm_id')
    if comm_id is None:
        if not default_title_id:
            raise TrophyError(
                '[trophies]: np_comm_id is not set and neither [vita] title_id nor [builder] content_id is set'
            )
        comm_id = f'{default_title_id}_00'
    validate_np_comm_id(comm_id)

    version = table.get('version', '01.00')
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise TrophyError(f'[trophies].version: {version!r} must match XX.YY (e.g. "01.00")')

    parental_level = table.get('parental_level', 0)
    if isinstance(parental_level, bool) or not isinstance(parental_level, int) or not (0 <= parental_level <= 11):
        raise TrophyError(f'[trophies].parental_level: expected integer 0..11, got {parental_level!r}')

    if 'title' in table:
        title = _validate_str(
            table['title'],
            '[trophies].title',
            max_bytes=MAX_NAME_BYTES,
            max_lines=MAX_TITLE_LINES,
            normalize_newlines=True,
            check_control=True,
        )
    elif default_title:
        title = _validate_str(
            default_title,
            '[trophies].title',
            max_bytes=MAX_NAME_BYTES,
            max_lines=MAX_TITLE_LINES,
            normalize_newlines=True,
            check_control=True,
        )
    else:
        raise TrophyError('[trophies]: missing required key "title"')

    default_detail = f'Trophies for {title.splitlines()[0]}.'
    detail = _validate_str(
        table.get('detail', default_detail),
        '[trophies].detail',
        max_bytes=MAX_DETAIL_BYTES,
        normalize_newlines=True,
        check_control=True,
    )

    raw_language = table.get('language', trophy_steam.DEFAULT_LANGUAGE)
    language = _validate_str(raw_language, '[trophies].language').strip().lower()
    raw_languages = table.get('languages', [])
    if not isinstance(raw_languages, list) or not all(isinstance(lang, str) for lang in raw_languages):
        raise TrophyError('[trophies].languages: expected list of Steam language names (e.g. ["french", "german"])')
    extra_languages: list[str] = []
    seen_codes: set[str] = set()
    for raw_lang in raw_languages:
        lang = raw_lang.strip().lower()
        code = trophy_steam.STEAM_TO_SONY_LANG.get(lang)
        if code is None:
            known = ', '.join(sorted(trophy_steam.STEAM_TO_SONY_LANG))
            raise TrophyError(f'[trophies].languages: unsupported language {raw_lang!r} (supported: {known})')
        if code in seen_codes:
            raise TrophyError(f'[trophies].languages: duplicate Sony language code {code} for {raw_lang!r}')
        seen_codes.add(code)
        extra_languages.append(lang)

    lock_file = _resolve_path(_validate_str(table.get('lock_file', DEFAULT_LOCK_FILE), '[trophies].lock_file'), root)

    icon = _resolve_path(_validate_str(table['icon'], '[trophies].icon'), root) if 'icon' in table else None
    icon_source = _validate_str(table['icon_source'], '[trophies].icon_source') if 'icon_source' in table else None
    icon_crop = None
    if 'icon_crop' in table:
        raw_crop = table['icon_crop']
        if (
            not isinstance(raw_crop, list)
            or len(raw_crop) != 4
            or any(isinstance(v, bool) or not isinstance(v, int) for v in raw_crop)
        ):
            raise TrophyError('[trophies].icon_crop: expected [left, top, right, bottom] integers')
        left, top, right, bottom = raw_crop
        if not (0 <= left < right and 0 <= top < bottom):
            raise TrophyError(
                f'[trophies].icon_crop: invalid crop box {raw_crop!r} '
                '(must satisfy 0 <= left < right and 0 <= top < bottom)'
            )
        icon_crop = (left, top, right, bottom)

    has_plat_table = 'platinum' in table
    policy = table.get('policy', 'large' if has_plat_table else 'small')
    if policy not in POLICY_POINTS:
        raise TrophyError(f'[trophies].policy: {policy!r} must be "large", "small", or "freemium"')
    if policy != 'large' and has_plat_table:
        raise TrophyError(f'[trophies]: policy "{policy}" cannot include [trophies.platinum] (use policy = "large")')

    platinum: PlatinumConfig | None = None
    if policy == 'large':
        plat = table.get('platinum', {})
        if not isinstance(plat, dict):
            raise TrophyError('[trophies.platinum]: expected table')
        _check_keys(plat, _PLATINUM_KEYS, '[trophies.platinum]')
        if _require_bool(plat, 'hidden', '[trophies.platinum]', default=False):
            raise TrophyError('[trophies.platinum].hidden: platinum trophy cannot be hidden on PS Vita')
        short_title = title.splitlines()[0]
        plat_name = _validate_str(
            plat.get('name', _truncate_utf8(f'{short_title} Platinum', MAX_NAME_BYTES)),
            '[trophies.platinum].name',
            max_bytes=MAX_NAME_BYTES,
            max_lines=MAX_NAME_LINES,
            normalize_newlines=True,
            check_control=True,
        )
        plat_detail = _validate_str(
            plat.get('detail', _truncate_utf8(f'Unlock every trophy in {short_title}.', MAX_DETAIL_BYTES)),
            '[trophies.platinum].detail',
            max_bytes=MAX_DETAIL_BYTES,
            normalize_newlines=True,
            check_control=True,
        )
        plat_icon = (
            _resolve_path(_validate_str(plat['icon'], '[trophies.platinum].icon'), root) if 'icon' in plat else None
        )
        platinum = PlatinumConfig(name=plat_name, detail=plat_detail, icon=plat_icon)

    overrides: dict[str, TrophyOverride] = {}
    raw_overrides = table.get('overrides', {})
    if not isinstance(raw_overrides, dict):
        raise TrophyError('[trophies.overrides]: expected table keyed by Steam API name or display name')
    for ov_key, entry in raw_overrides.items():
        where = f'[trophies.overrides.{ov_key}]'
        _validate_key_token(ov_key, where)
        if not isinstance(entry, dict):
            raise TrophyError(f'{where}: expected table')
        _check_keys(entry, _OVERRIDE_KEYS, where)

        grade = None
        if 'grade' in entry:
            raw_grade = _validate_str(entry['grade'], f'{where}.grade')
            if raw_grade.lower() in ('p', 'platinum'):
                raise TrophyError(f'{where}.grade: define the platinum trophy under [trophies.platinum], not overrides')
            grade = GRADE_MAP.get(raw_grade.lower())
            if grade is None:
                raise TrophyError(f'{where}.grade: {raw_grade!r} must be B, S, or G (bronze, silver, gold)')

        hidden = _require_bool(entry, 'hidden', where) if 'hidden' in entry else None
        name = (
            _validate_str(
                entry['name'],
                f'{where}.name',
                max_bytes=MAX_NAME_BYTES,
                max_lines=MAX_NAME_LINES,
                normalize_newlines=True,
                check_control=True,
            )
            if 'name' in entry
            else None
        )
        ov_detail = (
            _validate_str(
                entry['detail'],
                f'{where}.detail',
                max_bytes=MAX_DETAIL_BYTES,
                normalize_newlines=True,
                check_control=True,
            )
            if 'detail' in entry
            else None
        )
        runtime_key = _validate_key_token(entry['key'], f'{where}.key') if 'key' in entry else None
        steam_name = _validate_str(entry['steam_name'], f'{where}.steam_name') if 'steam_name' in entry else None
        exclude = _require_bool(entry, 'exclude', where, default=False)
        ov_icon = _resolve_path(_validate_str(entry['icon'], f'{where}.icon'), root) if 'icon' in entry else None

        overrides[ov_key] = TrophyOverride(
            grade=grade,
            hidden=hidden,
            name=name,
            detail=ov_detail,
            key=runtime_key,
            steam_name=steam_name,
            exclude=exclude,
            icon=ov_icon,
        )

    return TrophyConfig(
        np_comm_id=comm_id,
        policy=policy,
        version=version,
        parental_level=parental_level,
        title=title,
        detail=detail,
        language=language,
        languages=tuple(extra_languages),
        lock_file=lock_file,
        icon=icon,
        icon_source=icon_source,
        icon_crop=icon_crop,
        platinum=platinum,
        overrides=overrides,
    )


def load_config(port_obj=None) -> TrophyConfig:
    """Load and validate `[trophies]` from `port.toml` without touching network or icons."""
    p = port_obj or ports.current()
    return parse_config(
        p.section('trophies'),
        root=p.root,
        default_title=p.game.name,
        default_title_id=_default_title_id(p),
    )


def np_comm_id(port_obj=None) -> str:
    """Return the validated NP communication ID for `port_obj` without fetching Steam data."""
    return load_config(port_obj).np_comm_id


# ---------------------------------------------------------------- ID lock (`trophies.lock`)


def _write_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + '.part')
    part.write_bytes(data)
    part.replace(path)


def read_lock(path: Path) -> list[tuple[int, str]]:
    """Read a committed plain-text TSV ID lock file (`<id>\\t<steam_id>`). Returns `[]` if absent."""
    if not path.is_file():
        return []
    try:
        raw_text = path.read_text(encoding='utf-8')
    except UnicodeDecodeError as error:
        raise TrophyError(f'{path}: lock file is not valid UTF-8: {error}') from error
    entries: list[tuple[int, str]] = []
    seen_ids: set[int] = set()
    seen_keys: set[str] = set()
    lines = raw_text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if '\t' not in raw_line:
            raise TrophyError(
                f'{path}:{lineno}: invalid lock line (missing tab separator; expected "<id>\\t<key>"): {raw_line!r}'
            )
        parts = raw_line.split('\t')
        if len(parts) != 2:
            raise TrophyError(
                f'{path}:{lineno}: invalid lock line (expected 2 tab-separated columns "<id>\\t<key>", '
                f'got {len(parts)}): {raw_line!r}'
            )
        raw_id, key = parts
        if not re.fullmatch(r'-?\d+', raw_id):
            raise TrophyError(
                f'{path}:{lineno}: invalid integer trophy id {raw_id!r} (expected integer 0..{MAX_TROPHIES - 1})'
            )
        tid = int(raw_id)
        if not (0 <= tid < MAX_TROPHIES):
            raise TrophyError(f'{path}:{lineno}: trophy id {tid} out of range 0..{MAX_TROPHIES - 1}')
        if not key.strip():
            raise TrophyError(f'{path}:{lineno}: missing trophy key after tab in {raw_line!r}')
        _validate_key_token(key, f'{path}:{lineno}')
        if tid in seen_ids:
            raise TrophyError(f'{path}:{lineno}: duplicate trophy id {tid}')
        if key in seen_keys:
            raise TrophyError(f'{path}:{lineno}: duplicate locked key {key!r}')
        seen_ids.add(tid)
        seen_keys.add(key)
        entries.append((tid, key))
    entries.sort(key=lambda pair: pair[0])
    return entries


def format_lock(entries: Sequence[tuple[int, str]]) -> str:
    """Format a deterministic, plain-text TSV ID lock table."""
    lines = [
        '# PS Vita trophy ID lock (do not renumber shipped IDs).',
        '# Columns: <id>\\t<steam_id>',
        *(f'{tid}\t{key}' for tid, key in sorted(entries, key=lambda pair: pair[0])),
    ]
    return '\n'.join(lines) + '\n'


def write_lock(path: Path, entries: Sequence[tuple[int, str]]) -> bool:
    """Write `trophies.lock` atomically if changed. Returns True when the file was created or updated."""
    data = format_lock(entries).encode('utf-8')
    if path.is_file() and path.read_bytes() == data:
        return False
    _write_atomic(path, data)
    return True


# ---------------------------------------------------------------- deterministic rarity-based grade fitting


def _infeasible_suggestion(
    n: int,
    policy: str,
    pts: int,
    *,
    has_overrides: bool,
    min_possible: int,
    max_possible: int,
    total_golds: int = 0,
) -> str:
    low, high = POLICY_POINTS[policy]
    if policy == 'large' and total_golds < 1 and low <= pts <= high:
        return (
            f'{n} achievements total {pts} points (within Sony\'s "large" budget of {low}-{high} pts), '
            'but policy "large" requires at least one Gold trophy linked to the platinum. '
            'Suggestion: set at least one override in [trophies.overrides] to grade = "G" '
            '(or leave an achievement un-overridden) '
            '(PS Vita firmware does not enforce this, but psp2pubcmd file_verify will flag it).'
        )
    suggestions: list[str] = []
    if policy == 'large':
        if max_possible < low:
            if 4 <= n <= 21:
                suggestions.append('set policy = "small" (285-315 pts)')
            elif 1 <= n <= 3:
                suggestions.append('set policy = "freemium" (15-315 pts)')
            suggestions.append('or adjust [trophies.overrides] grades')
        elif min_possible > high:
            suggestions.append(
                'exclude achievements with `[trophies.overrides.<key>] exclude = true` (at most 65 for "large")'
            )
            suggestions.append('or use explicit grade overrides')
    elif policy == 'small':
        if max_possible < low:
            suggestions.append('set policy = "freemium" (15-315 pts)')
            suggestions.append('or use explicit grade overrides')
        elif min_possible > high:
            if 11 <= n <= 65:
                suggestions.append('set policy = "large" (950-1050 pts + platinum)')
            suggestions.append('exclude achievements down to <= 21 (for "small"/"freemium")')
            suggestions.append('or use explicit grade overrides')
    elif policy == 'freemium' and min_possible > high:
        if 11 <= n <= 65:
            suggestions.append('set policy = "large" (950-1050 pts + platinum)')
        suggestions.append('exclude achievements down to <= 21')
        suggestions.append('or use explicit grade overrides')

    if has_overrides and not suggestions:
        suggestions.append('adjust the fixed grade overrides in [trophies.overrides]')
    elif has_overrides:
        suggestions.append('or relax fixed grade overrides in [trophies.overrides]')

    hint = '; '.join(suggestions) if suggestions else 'adjust policy or grade overrides'
    return (
        f'{n} achievements cannot meet Sony\'s "{policy}" point budget ({low}-{high} pts; '
        f'closest valid assignment is {pts} pts). Suggestion: {hint} '
        '(PS Vita firmware does not enforce points, but psp2pubcmd file_verify will flag it).'
    )


def fit_grades(
    items: Sequence[tuple[str, float | None, str | None]],
    policy: str,
) -> GradeFit:
    """Assign deterministic PS Vita grades ('G', 'S', 'B') from Steam global unlock percentages.

    Each element of `items` is `(key, global_unlock_percent_or_None, override_grade_or_None)`.

    Algorithm:
      1. Fixed overrides keep their grade and contribute `fixed_points` and `fixed_golds`.
      2. For the remaining `M` achievements, enumerate all `(g, s, b)` triples with `g + s + b == M` and
         `g + fixed_golds >= (1 if policy == "large" else 0)` whose total points land inside `POLICY_POINTS[policy]`.
      3. Among feasible triples, choose the one minimizing the pure-integer objective:
           `(ratio_err, abs(total_pts - target_pts), -total_g, -total_s)`
         where `ratio_err = (100*G - 15*N)^2 + (100*S - 30*N)^2 + (100*B - 55*N)^2` steers the set toward
         PlayStation's ~15% Gold / 30% Silver / 55% Bronze distribution while keeping points inside budget.
      4. Sort un-overridden achievements by `(percent_asc, key_asc, index_asc)` (rarest first; missing percentages
         sort at 100.0 after known rare achievements) and assign the first `g` to Gold, next `s` to Silver, and
         remaining `b` to Bronze.
      5. If no triple fits inside the policy budget, choose the closest valid `(g, s, b)` and return
         `feasible=False` with a diagnostic message suggesting `"small"`, `"freemium"`, exclusions, or overrides.
    """
    if policy not in POLICY_POINTS:
        raise TrophyError(f'Unknown trophy policy {policy!r}')
    n = len(items)
    if n == 0:
        raise TrophyError('Cannot fit grades for an empty achievement list')

    low, high = POLICY_POINTS[policy]
    fixed: dict[int, str] = {}
    free_indices: list[int] = []
    for idx, (_key, _pct, ov_grade) in enumerate(items):
        if ov_grade is not None:
            fixed[idx] = ov_grade
        else:
            free_indices.append(idx)

    fixed_g = sum(1 for g in fixed.values() if g == 'G')
    fixed_s = sum(1 for g in fixed.values() if g == 'S')
    fixed_b = sum(1 for g in fixed.values() if g == 'B')
    fixed_points = 90 * fixed_g + 30 * fixed_s + 15 * fixed_b
    m = len(free_indices)
    min_g = max(0, (1 if policy == 'large' else 0) - fixed_g)
    target_pts = (low + high) // 2 if policy != 'freemium' else min(300, max(15, 30 * n))
    rg_i, rs_i, rb_i = IDEAL_GRADE_RATIOS

    best_feasible: tuple[tuple[int, int, int, int], int, int, int, int] | None = None
    best_infeasible: tuple[tuple[int, int, int], int, int, int, int] | None = None

    g_start = min(min_g, m)
    min_possible = fixed_points + 90 * g_start + 15 * (m - g_start)
    max_possible = fixed_points + 90 * m

    for g in range(g_start, m + 1):
        for s in range(m - g + 1):
            b = m - g - s
            pts = fixed_points + 90 * g + 30 * s + 15 * b
            tg, ts, tb = fixed_g + g, fixed_s + s, fixed_b + b
            if low <= pts <= high and (policy != 'large' or tg >= 1):
                ratio_err = (100 * tg - rg_i * n) ** 2 + (100 * ts - rs_i * n) ** 2 + (100 * tb - rb_i * n) ** 2
                score = (ratio_err, abs(pts - target_pts), -tg, -ts)
                if best_feasible is None or score < best_feasible[0]:
                    best_feasible = (score, g, s, b, pts)
            else:
                dist = (low - pts) if pts < low else (pts - high if pts > high else 0)
                # Penalize missing required Gold for large policy so any gold-containing triple wins.
                no_gold_penalty = 10_000 if (policy == 'large' and tg < 1) else 0
                infeas_score = (dist + no_gold_penalty, -tg, -ts)
                if best_infeasible is None or infeas_score < best_infeasible[0]:
                    best_infeasible = (infeas_score, g, s, b, pts)

    if best_feasible is not None:
        _, g_free, s_free, b_free, total_pts = best_feasible
        feasible = True
        message = None
    else:
        assert best_infeasible is not None
        _, g_free, s_free, b_free, total_pts = best_infeasible
        feasible = False
        message = _infeasible_suggestion(
            n,
            policy,
            total_pts,
            has_overrides=bool(fixed),
            min_possible=min_possible,
            max_possible=max_possible,
            total_golds=fixed_g + g_free,
        )

    # Sort free items rarest-first (lowest global unlock percentage -> Gold, then Silver, then Bronze).
    # Missing or non-finite percentages sort deterministically at 100.0.
    ranked = sorted(
        free_indices,
        key=lambda idx: (
            items[idx][1] if (items[idx][1] is not None and math.isfinite(items[idx][1])) else 100.0,
            items[idx][0],
            idx,
        ),
    )
    assigned = dict(fixed)
    for rank, idx in enumerate(ranked):
        if rank < g_free:
            assigned[idx] = 'G'
        elif rank < g_free + s_free:
            assigned[idx] = 'S'
        else:
            assigned[idx] = 'B'

    grades = tuple(assigned[i] for i in range(n))
    counts = (fixed_g + g_free, fixed_s + s_free, fixed_b + b_free)
    return GradeFit(grades=grades, points=total_pts, feasible=feasible, counts=counts, message=message)


# ---------------------------------------------------------------- Steam fetch + resolution


def cache_dir(port_obj=None) -> Path:
    p = port_obj or ports.current()
    return p.work / 'trophies' / 'cache'


def fetch(
    port_obj=None,
    *,
    force: bool = False,
    allow_offline: bool = False,
    http_get: trophy_steam.HttpFetcher | None = None,
    api_key: str | None = None,
) -> trophy_steam.SteamCache | None:
    """Populate (or reuse) `<port>/work/trophies/cache/` from Steam for `[game] steam_app_id`.

    When `allow_offline=True` and Steam cannot be reached with no cache present, logs a clear fallback notice and
    returns `None` instead of raising.
    """
    p = port_obj or ports.current()
    cfg = load_config(p)
    cdir = cache_dir(p)
    if not force:
        cached = trophy_steam.load_cache(
            cdir,
            steam_app_id=p.game.steam_app_id,
            language=cfg.language,
            extra_languages=cfg.languages,
            allow_partial=False,
        )
        if cached is not None:
            return cached
    started = time.monotonic()
    with progress.step('Fetching Steam achievements') as step:
        try:
            cache = trophy_steam.fetch(
                cdir,
                steam_app_id=p.game.steam_app_id,
                language=cfg.language,
                extra_languages=cfg.languages,
                force=force,
                api_key=api_key,
                http_get=http_get,
                step=step,
            )
        except trophy_steam.SteamFetchError as error:
            if allow_offline:
                partial = trophy_steam.load_cache(
                    cdir,
                    steam_app_id=p.game.steam_app_id,
                    language=cfg.language,
                    extra_languages=cfg.languages,
                    allow_partial=True,
                )
                if partial is not None:
                    common.log(f'Trophies: Steam unreachable ({error}); using partial Steam cache in {cdir}')
                    return partial
                common.log(
                    f'Trophies: Steam unreachable ({error}) and no cache in {cdir}; '
                    'falling back to placeholder icons and port.toml/lock text'
                )
                return None
            raise TrophyError(str(error)) from error
    progress.finished(
        'Fetching Steam achievements',
        time.monotonic() - started,
        f'{len(cache.achievements)} achievements',
    )
    return cache


def _match_override(
    ach: trophy_steam.SteamAchievement,
    overrides: dict[str, TrophyOverride],
    steam_name_index: dict[str, str],
    locked_keys: set[str],
) -> tuple[str, str | None, TrophyOverride | None, bool]:
    """Resolve `(lock_key, ov_key, override_or_None, matched_via_steam_name)` for a Steam achievement."""
    ov_key: str | None = None
    ov: TrophyOverride | None = None
    via_steam_name = False
    if ach.api_name and ach.api_name in overrides:
        ov_key = ach.api_name
        ov = overrides[ach.api_name]
    elif ach.name in steam_name_index:
        ov_key = steam_name_index[ach.name]
        ov = overrides[ov_key]
        via_steam_name = True
    elif ach.name in overrides:
        ov_key = ach.name
        ov = overrides[ach.name]

    if ach.api_name and ach.api_name in locked_keys:
        lock_key = ach.api_name
    elif ov_key is not None and ov_key in locked_keys:
        lock_key = ov_key
    elif ov is not None and ov.key and ov.key in locked_keys:
        lock_key = ov.key
    elif ach.api_name:
        lock_key = ach.api_name
    elif ov_key is not None:
        lock_key = ov_key
    else:
        lock_key = ach.identifier
    return lock_key, ov_key, ov, via_steam_name


def resolve(
    port_obj=None,
    *,
    steam_cache: trophy_steam.SteamCache | None = None,
    update_lock: bool = False,
    allow_cache_read: bool = True,
) -> tuple[TrophySet, list[tuple[int, str]], bool]:
    """Resolve `port.toml [trophies]` + `trophies.lock` + Steam cache into a validated `TrophySet`.

    Returns `(trophy_set, lock_entries, lock_changed)`.
    """
    p = port_obj or ports.current()
    cfg = load_config(p)
    if steam_cache is None and allow_cache_read:
        steam_cache = trophy_steam.load_cache(
            cache_dir(p),
            steam_app_id=p.game.steam_app_id,
            language=cfg.language,
            extra_languages=cfg.languages,
            allow_partial=True,
        )

    existing_lock = read_lock(cfg.lock_file)
    start_id = 1 if cfg.policy == 'large' else 0
    for tid, key in existing_lock:
        if tid == 0 and cfg.policy == 'large':
            raise TrophyError(
                f'{cfg.lock_file}: id 0 ({key!r}) is reserved for [trophies.platinum] under policy "large"'
            )

    extra_warnings: list[str] = []
    steam_name_index: dict[str, str] = {}
    for ov_key, ov in cfg.overrides.items():
        if ov.steam_name:
            if ov.steam_name in steam_name_index:
                extra_warnings.append(
                    f'[trophies.overrides.{ov_key}].steam_name: duplicate steam_name {ov.steam_name!r} '
                    f'(already claimed by [trophies.overrides.{steam_name_index[ov.steam_name]}])'
                )
            else:
                steam_name_index[ov.steam_name] = ov_key

    if cfg.icon is not None and not cfg.icon.is_file():
        extra_warnings.append(f'[trophies].icon not found: {cfg.icon}')
    if cfg.platinum is not None and cfg.platinum.icon is not None and not cfg.platinum.icon.is_file():
        extra_warnings.append(f'[trophies.platinum].icon not found: {cfg.platinum.icon}')

    locked_keys = {k for _, k in existing_lock}
    for _tid, locked_key in existing_lock:
        direct_ov = cfg.overrides.get(locked_key)
        if direct_ov is not None and direct_ov.exclude:
            raise TrophyError(
                f'[trophies.overrides.{locked_key}].exclude: cannot exclude already-locked trophy '
                f'{locked_key!r} in {cfg.lock_file} without renumbering shipped IDs'
            )
        for ov_key, candidate_ov in cfg.overrides.items():
            if candidate_ov.exclude and candidate_ov.key == locked_key:
                raise TrophyError(
                    f'[trophies.overrides.{ov_key}].exclude: cannot exclude already-locked trophy '
                    f'{locked_key!r} in {cfg.lock_file} without renumbering shipped IDs'
                )

    # Map lock_key -> SteamAchievement (in Steam schema order).
    steam_by_key: dict[str, trophy_steam.SteamAchievement] = {}
    matched_overrides: dict[str, tuple[str | None, TrophyOverride | None, bool]] = {}
    explicit_mapped_by_key: dict[str, bool] = {}
    steam_order: list[str] = []
    if steam_cache is not None:
        for ach in steam_cache.achievements:
            lock_key, ov_key, ov, via_steam_name = _match_override(ach, cfg.overrides, steam_name_index, locked_keys)
            if ov is not None and ov.exclude:
                if lock_key in locked_keys:
                    raise TrophyError(
                        f'[trophies.overrides.{ov_key or lock_key}].exclude: cannot exclude already-locked trophy '
                        f'{lock_key!r} in {cfg.lock_file} without renumbering shipped IDs'
                    )
                continue
            if lock_key in steam_by_key:
                if ach.api_name is None or steam_by_key[lock_key].api_name is None:
                    raise TrophyError(
                        f'[trophies]: duplicate achievement display name {lock_key!r} in legacy Steam HTML '
                        '(legacy HTML has no API names; fetch with Steam SSR data or set STEAM_WEB_API_KEY '
                        'to disambiguate)'
                    )
                raise TrophyError(
                    f'[trophies]: duplicate achievement key {lock_key!r} from Steam '
                    '(check [trophies.overrides] for conflicting steam_name/key mappings)'
                )
            steam_by_key[lock_key] = ach
            matched_overrides[lock_key] = (ov_key, ov, via_steam_name)
            explicit_mapped_by_key[lock_key] = via_steam_name or (ov is not None and bool(ov.key))
            steam_order.append(lock_key)

    locked_map = {k: tid for tid, k in existing_lock}
    if steam_cache is not None and existing_lock and not any(a.api_name for a in steam_cache.achievements):
        missing_locked = [k for _, k in existing_lock if k not in steam_by_key]
        unmapped_new = [k for k in steam_order if k not in locked_map and not explicit_mapped_by_key[k]]
        locked_matched_direct = any(k in steam_by_key and not explicit_mapped_by_key[k] for _, k in existing_lock)
        lock_looks_api_keyed = bool(missing_locked) or not locked_matched_direct
        if lock_looks_api_keyed and (
            unmapped_new or (missing_locked and not all(explicit_mapped_by_key[k] for k in steam_order))
        ):
            sample_locked = ', '.join(repr(k) for k in missing_locked[:3]) or ', '.join(
                repr(k) for _, k in existing_lock[:3]
            )
            sample_unmapped = ', '.join(repr(k) for k in unmapped_new[:3])
            detail = f' (unmapped display names: {sample_unmapped})' if sample_unmapped else ''
            raise TrophyError(
                f'[trophies]: {cfg.lock_file.name} appears keyed by Steam API names (e.g. {sample_locked}), '
                'but fetched Steam data came from legacy HTML without API names'
                f'{detail}. Refusing to double the lock; fetch with Steam SSR data or STEAM_WEB_API_KEY, '
                'or map every achievement via [trophies.overrides.<key>] steam_name / key.'
            )

    lock_entries = list(existing_lock)
    next_id = (max(tid for tid, _ in lock_entries) + 1) if lock_entries else start_id

    if steam_cache is not None:
        for lock_key in steam_order:
            if lock_key not in locked_map:
                locked_map[lock_key] = next_id
                lock_entries.append((next_id, lock_key))
                next_id += 1
    elif not lock_entries:
        # Offline with no cache and no lock file: fall back to non-excluded [trophies.overrides] keys.
        for ov_key, ov in cfg.overrides.items():
            if ov.exclude:
                continue
            locked_map[ov_key] = next_id
            lock_entries.append((next_id, ov_key))
            next_id += 1

    if not lock_entries:
        raise TrophyError(
            '[trophies]: no achievements found (Steam cache is absent and trophies.lock has no entries; '
            'run `python -m vitakit.trophies fetch` once while online)'
        )

    lock_entries.sort(key=lambda pair: pair[0])
    total = len(lock_entries) + (1 if cfg.platinum is not None else 0)
    if total > MAX_TROPHIES:
        raise TrophyError(
            f'[trophies]: {total} trophies exceeds the PS Vita limit of {MAX_TROPHIES} '
            '(exclude achievements with `[trophies.overrides.<key>] exclude = true`)'
        )

    expected_ids = set(range(total))
    seen_ids = {tid for tid, _ in lock_entries}
    if cfg.platinum is not None:
        seen_ids.add(0)
    if seen_ids != expected_ids:
        missing = sorted(expected_ids - seen_ids)
        extra = sorted(seen_ids - expected_ids)
        parts = []
        if missing:
            parts.append(f'missing id(s) {missing}')
        if extra:
            parts.append(f'out-of-range id(s) {extra}')
        raise TrophyError(f'[trophies]: trophy IDs must be contiguous 0..{total - 1} ({"; ".join(parts)})')

    for tid, lock_key in lock_entries:
        _validate_key_token(lock_key, f'trophy #{tid} lock key')

    lock_changed = lock_entries != existing_lock

    # Fit grades across all unlockable items.
    fit_inputs: list[tuple[str, float | None, str | None]] = []
    for _tid, lock_key in lock_entries:
        matched = matched_overrides.get(lock_key)
        ov = matched[1] if matched is not None else cfg.overrides.get(lock_key)
        ach = steam_by_key.get(lock_key)
        fit_inputs.append((lock_key, ach.percent if ach else None, ov.grade if ov else None))
    grade_fit = fit_grades(fit_inputs, cfg.policy)

    if steam_cache is not None and not steam_cache.complete:
        missing_icons = sum(1 for a in steam_cache.achievements if a.icon_url and not a.icon_file)
        missing_langs = [lang for lang in cfg.languages if lang not in steam_cache.extra_languages]
        details: list[str] = []
        if missing_icons:
            details.append(f'{missing_icons} missing icon(s)')
        if missing_langs:
            details.append(f'missing language(s): {", ".join(missing_langs)}')
        detail_str = f' ({"; ".join(details)})' if details else ''
        extra_warnings.append(
            f'Using partial Steam cache in {steam_cache.cache_dir}{detail_str}; '
            'run online (`python -m vitakit.trophies fetch`) to complete it.'
        )
    if not grade_fit.feasible and grade_fit.message:
        extra_warnings.append(grade_fit.message)

    seen_runtime_keys: set[str] = set()
    display_name_runtime_keys: list[str] = []
    items: list[TrophyItem] = []
    for (tid, lock_key), grade in zip(lock_entries, grade_fit.grades, strict=True):
        matched = matched_overrides.get(lock_key)
        ov_key = matched[0] if matched is not None else None
        ov = matched[1] if matched is not None else cfg.overrides.get(lock_key)
        via_steam_name = matched[2] if matched is not None else False
        ach = steam_by_key.get(lock_key)
        runtime_key = (
            (ov.key if ov and ov.key else None)
            or (ov_key if via_steam_name and ov_key else None)
            or (ach.api_name if ach and ach.api_name else None)
            or lock_key
        )
        _validate_key_token(runtime_key, f'trophy #{tid}')
        if runtime_key in seen_runtime_keys:
            raise TrophyError(f'[trophies]: duplicate runtime achievement key {runtime_key!r}')
        seen_runtime_keys.add(runtime_key)
        if ach is not None and not ach.api_name and not (ov and ov.key) and not via_steam_name:
            display_name_runtime_keys.append(runtime_key)
        if steam_cache is not None and ach is None:
            extra_warnings.append(
                f'Locked trophy #{tid} ({lock_key!r}) in {cfg.lock_file.name} was not found in Steam data; '
                'keeping its locked ID with fallback text and placeholder icon.'
            )

        hidden = ov.hidden if (ov and ov.hidden is not None) else (ach.hidden if ach else False)
        if ov and ov.name is not None:
            name = ov.name
        elif ach is not None:
            name = _sanitize_steam_text(ach.name, max_bytes=MAX_NAME_BYTES, single_line=True, fallback=runtime_key)
        else:
            name = _sanitize_steam_text(
                runtime_key, max_bytes=MAX_NAME_BYTES, single_line=True, fallback=f'Trophy {tid}'
            )

        if ov and ov.detail is not None:
            detail = ov.detail
        elif ach is not None:
            fallback_desc = 'Hidden achievement.' if hidden else f'Unlock {name}.'
            detail = _sanitize_steam_text(
                ach.description, max_bytes=MAX_DETAIL_BYTES, single_line=False, fallback=fallback_desc
            )
        else:
            detail = _sanitize_steam_text(
                f'Unlock {name}.', max_bytes=MAX_DETAIL_BYTES, single_line=False, fallback=name
            )

        if ov and ov.icon is not None:
            if ov.icon.is_file():
                icon_path = ov.icon
            else:
                extra_warnings.append(f'[trophies.overrides.{ov_key or lock_key}].icon not found: {ov.icon}')
                icon_path = steam_cache.icon_path(ach) if (steam_cache and ach) else None
        else:
            icon_path = steam_cache.icon_path(ach) if (steam_cache and ach) else None
        items.append(
            TrophyItem(
                id=tid,
                key=runtime_key,
                grade=grade,
                hidden=hidden,
                name=name,
                detail=detail,
                icon=icon_path,
                steam_id=lock_key,
            )
        )

    if display_name_runtime_keys:
        sample = ', '.join(repr(k) for k in display_name_runtime_keys[:3])
        suffix = f', ... ({len(display_name_runtime_keys)} total)' if len(display_name_runtime_keys) > 3 else ''
        extra_warnings.append(
            'Steam legacy HTML has no API names; using display names as runtime keys in trophies.tsv '
            f'({sample}{suffix}). In-game API-name unlock calls will not match unless mapped via '
            '[trophies.overrides.<key>] steam_name / key or fetched with Steam SSR data / STEAM_WEB_API_KEY.'
        )

    platinum_item = (
        TrophyItem(
            id=0,
            key=None,
            grade='P',
            hidden=False,
            name=cfg.platinum.name,
            detail=cfg.platinum.detail,
            icon=cfg.platinum.icon,
            steam_id=None,
        )
        if cfg.platinum is not None
        else None
    )

    localized: dict[str, tuple[str, str, tuple[tuple[int, str, str], ...]]] = {}
    if steam_cache is not None and cfg.languages:
        for extra_lang in cfg.languages:
            code = trophy_steam.STEAM_TO_SONY_LANG[extra_lang]
            lang_map = steam_cache.translations.get(extra_lang) or {}
            if not lang_map:
                continue
            loc_entries: list[tuple[int, str, str]] = []
            if platinum_item is not None:
                loc_entries.append((0, platinum_item.name, platinum_item.detail))
            for item in items:
                ach = steam_by_key.get(item.steam_id) if item.steam_id else None
                candidates = (
                    ach.api_name if ach else None,
                    ach.identifier if ach else None,
                    ach.name if ach else None,
                    item.steam_id,
                    item.key,
                )
                lookup_keys = list(dict.fromkeys(k for k in candidates if k))
                translated = next((lang_map[k] for k in lookup_keys if k in lang_map), None)
                if translated is not None:
                    loc_name = _sanitize_steam_text(
                        translated[0], max_bytes=MAX_NAME_BYTES, single_line=True, fallback=item.name
                    )
                    loc_detail = _sanitize_steam_text(
                        translated[1], max_bytes=MAX_DETAIL_BYTES, single_line=False, fallback=item.detail
                    )
                else:
                    loc_name, loc_detail = item.name, item.detail
                loc_entries.append((item.id, loc_name, loc_detail))
            localized[code] = (cfg.title, cfg.detail, tuple(loc_entries))

    trophy_set = TrophySet(
        np_comm_id=cfg.np_comm_id,
        policy=cfg.policy,
        version=cfg.version,
        parental_level=cfg.parental_level,
        title=cfg.title,
        detail=cfg.detail,
        icon=cfg.icon,
        platinum=platinum_item,
        items=tuple(items),
        localized=localized,
        extra_warnings=tuple(extra_warnings),
    )
    if update_lock and (lock_changed or not cfg.lock_file.is_file()):
        write_lock(cfg.lock_file, lock_entries)
    return trophy_set, lock_entries, lock_changed


def load(port_obj=None) -> TrophySet:
    """Resolve `[trophies]` from `port.toml`, `trophies.lock`, and any cached Steam data (no network I/O)."""
    trophy_set, _lock, _changed = resolve(port_obj, update_lock=False)
    return trophy_set


# ---------------------------------------------------------------- SFM XML + TRP v2 binary packer


def escape_xml(text: str) -> str:
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    return text.replace('\n', '&#x0a;')


def _pid_of(trophy_set: TrophySet, item: TrophyItem) -> str:
    if trophy_set.platinum is None or item.grade == 'P':
        return '-1'
    return '000'


def tropconf_xml(trophy_set: TrophySet) -> str:
    """Render TROPCONF.SFM XML with the unsigned signature placeholder."""
    lines = [
        f'<trophyconf version="1.1" platform="psp2" policy="{trophy_set.policy}">',
        f' <npcommid>{trophy_set.np_comm_id}</npcommid>',
        f' <trophyset-version>{trophy_set.version}</trophyset-version>',
        f' <parental-level license-area="default">{trophy_set.parental_level}</parental-level>',
    ]
    for item in trophy_set.all_trophies:
        hidden = 'yes' if item.hidden else 'no'
        pid = _pid_of(trophy_set, item)
        lines.append(f' <trophy id="{item.id:03d}" hidden="{hidden}" ttype="{item.grade}" pid="{pid}"/>')
    lines.append('</trophyconf>\n')
    return UNSIGNED_SIGNATURE + '\n'.join(lines)


def trop_xml(
    trophy_set: TrophySet,
    *,
    title: str | None = None,
    detail: str | None = None,
    text_by_id: dict[int, tuple[str, str]] | None = None,
) -> str:
    """Render TROP.SFM (or localized TROP_XX.SFM) XML with the unsigned signature placeholder."""
    lines = [
        f'<trophyconf version="1.1" platform="psp2" policy="{trophy_set.policy}">',
        f' <npcommid>{trophy_set.np_comm_id}</npcommid>',
        f' <trophyset-version>{trophy_set.version}</trophyset-version>',
        f' <parental-level license-area="default">{trophy_set.parental_level}</parental-level>',
        f' <title-name>{escape_xml(title if title is not None else trophy_set.title)}</title-name>',
        f' <title-detail>{escape_xml(detail if detail is not None else trophy_set.detail)}</title-detail>',
    ]
    for item in trophy_set.all_trophies:
        hidden = 'yes' if item.hidden else 'no'
        pid = _pid_of(trophy_set, item)
        t_name, t_detail = text_by_id[item.id] if (text_by_id and item.id in text_by_id) else (item.name, item.detail)
        lines.append(f' <trophy id="{item.id:03d}" hidden="{hidden}" ttype="{item.grade}" pid="{pid}">')
        lines.append(f'  <name>{escape_xml(t_name)}</name>')
        lines.append(f'  <detail>{escape_xml(t_detail)}</detail>')
        lines.append(' </trophy>')
    lines.append('</trophyconf>\n')
    return UNSIGNED_SIGNATURE + '\n'.join(lines)


def convert_icon(path: Path, size: tuple[int, int]) -> bytes:
    """Read an image, convert to RGBA, resize to `size` with Lanczos if needed, and encode as PNG."""
    if not path.is_file():
        raise TrophyError(f'Trophy icon not found: {path}')
    try:
        return trophy_icons.encode_png(trophy_icons.convert_icon_image(path, size))
    except OSError as error:
        raise TrophyError(f'Could not read trophy icon {path}: {error}') from error


def pack_trp(entries: list[tuple[str, bytes]], *, dev_flag: int = 0) -> bytes:
    """Pack (name, bytes) entries into an unencrypted PS Vita v2 TROPHY.TRP container."""
    count = len(entries)
    offset = TRP_HEADER_SIZE + count * TRP_ENTRY_SIZE
    table = bytearray()
    payload = bytearray()
    for name, data in entries:
        raw_name = name.encode('ascii')
        if len(raw_name) >= 32:
            raise TrophyError(f'TRP entry name {name!r} exceeds 31 ASCII bytes')
        table += struct.pack(TRP_ENTRY_FMT, raw_name.ljust(32, b'\0'), offset, len(data), 0, bytes(12))
        payload += data
        pad = (-len(data)) % TRP_ALIGN
        payload += bytes(pad)
        offset += len(data) + pad
    total = offset
    zero_header = struct.pack(
        TRP_HEADER_FMT, TRP_MAGIC, TRP_VERSION, total, count, TRP_ENTRY_SIZE, dev_flag, bytes(20), bytes(16)
    )
    sha1 = hashlib.sha1(zero_header + table + payload).digest()
    header = struct.pack(
        TRP_HEADER_FMT, TRP_MAGIC, TRP_VERSION, total, count, TRP_ENTRY_SIZE, dev_flag, sha1, bytes(16)
    )
    return bytes(header + table + payload)


def unpack_trp(data: bytes) -> TrpArchive:
    """Parse and validate a PS Vita v2 TROPHY.TRP binary."""
    if len(data) < TRP_HEADER_SIZE:
        raise TrophyError(f'TRP file too short ({len(data)} bytes)')
    magic, version, file_size, count, entry_size, dev_flag, sha1, pad = struct.unpack(
        TRP_HEADER_FMT, data[:TRP_HEADER_SIZE]
    )
    if magic != TRP_MAGIC:
        raise TrophyError(f'Bad TRP magic {magic:#010x} (expected {TRP_MAGIC:#010x})')
    if version != TRP_VERSION:
        raise TrophyError(f'Unsupported TRP version {version} (expected {TRP_VERSION})')
    if entry_size != TRP_ENTRY_SIZE:
        raise TrophyError(f'Unsupported TRP entry size {entry_size} (expected {TRP_ENTRY_SIZE})')
    if file_size != len(data):
        raise TrophyError(f'TRP header size {file_size} does not match file size {len(data)}')
    if pad != bytes(16):
        raise TrophyError('TRP header padding bytes are non-zero')

    table_end = TRP_HEADER_SIZE + count * entry_size
    if table_end > len(data):
        raise TrophyError(f'TRP entry table ({count} entries) extends past end of file')

    expected_sha1 = hashlib.sha1(data[:28] + bytes(20) + data[48:]).digest()
    sha1_ok = sha1 == expected_sha1

    entries: list[TrpEntry] = []
    for i in range(count):
        at = TRP_HEADER_SIZE + i * entry_size
        raw_name, offset, size, flag, epad = struct.unpack(TRP_ENTRY_FMT, data[at : at + entry_size])
        if epad != bytes(12):
            raise TrophyError(f'TRP entry {i} padding bytes are non-zero')
        name = raw_name.split(b'\0', 1)[0].decode('ascii')
        if offset < table_end or offset + size > len(data):
            raise TrophyError(f'TRP entry {name!r} range [{offset:#x}, {offset + size:#x}) is out of bounds')
        if offset % TRP_ALIGN != 0:
            raise TrophyError(f'TRP entry {name!r} offset {offset:#x} is not 16-byte aligned')
        entries.append(TrpEntry(name=name, offset=offset, size=size, flag=flag, data=data[offset : offset + size]))

    return TrpArchive(
        version=version,
        file_size=file_size,
        dev_flag=dev_flag,
        sha1=sha1,
        sha1_ok=sha1_ok,
        entries=tuple(entries),
    )


def _icon_bytes_for_item(item: TrophyItem) -> bytes:
    if item.icon is not None:
        return convert_icon(item.icon, TROPHY_ICON_SIZE)
    return trophy_icons.encode_png(trophy_icons.draw_trophy_placeholder(item.grade, item.name, item.id))


def _icon0_bytes(trophy_set: TrophySet) -> bytes:
    if trophy_set.icon is not None:
        return convert_icon(trophy_set.icon, ICON0_SIZE)
    return trophy_icons.encode_png(trophy_icons.draw_icon0_placeholder(trophy_set.title))


def build_trp_bytes(trophy_set: TrophySet) -> bytes:
    """Build TROPHY.TRP bytes from a validated TrophySet (converting or drawing icons with Pillow)."""
    entries: list[tuple[str, bytes]] = [
        ('TROPCONF.SFM', tropconf_xml(trophy_set).encode('utf-8')),
        ('TROP.SFM', trop_xml(trophy_set).encode('utf-8')),
    ]
    for code in sorted(trophy_set.localized):
        loc_title, loc_detail, loc_items = trophy_set.localized[code]
        text_map = {tid: (name, detail) for tid, name, detail in loc_items}
        xml_text = trop_xml(trophy_set, title=loc_title, detail=loc_detail, text_by_id=text_map)
        entries.append((f'TROP_{code}.SFM', xml_text.encode('utf-8')))
    entries.append(('ICON0.PNG', _icon0_bytes(trophy_set)))
    entries.extend((f'TROP{item.id:03d}.PNG', _icon_bytes_for_item(item)) for item in trophy_set.all_trophies)
    return pack_trp(entries)


def key_map_text(trophy_set: TrophySet) -> str:
    """Runtime TSV map: line 1 is np_comm_id, then `<id>\\t<key>` for each unlockable trophy."""
    lines = [f'np_comm_id\t{trophy_set.np_comm_id}', *(f'{item.id}\t{item.key}' for item in trophy_set.items)]
    return '\n'.join(lines) + '\n'


def _write_if_changed(path: Path, data: bytes):
    if path.is_file() and path.read_bytes() == data:
        return
    _write_atomic(path, data)


def build(trophy_set: TrophySet, out: Path) -> tuple[Path, Path]:
    """Write TROPHY.TRP and trophies.tsv into `out`, returning `(trp_path, map_path)`."""
    out = Path(out)
    trp_path = out / 'TROPHY.TRP'
    map_path = out / 'trophies.tsv'
    _write_if_changed(trp_path, build_trp_bytes(trophy_set))
    _write_if_changed(map_path, key_map_text(trophy_set).encode('utf-8'))
    return trp_path, map_path


def _with_resolved_icon_paths(trophy_set: TrophySet, resolved_dir: Path) -> TrophySet:
    """Return a copy of `trophy_set` whose icon paths point to `resolved_dir/ICON0.PNG` and `TROPnnn.PNG`."""

    def _point(item: TrophyItem) -> TrophyItem:
        return TrophyItem(
            id=item.id,
            key=item.key,
            grade=item.grade,
            hidden=item.hidden,
            name=item.name,
            detail=item.detail,
            icon=resolved_dir / f'TROP{item.id:03d}.PNG',
            steam_id=item.steam_id,
        )

    return TrophySet(
        np_comm_id=trophy_set.np_comm_id,
        policy=trophy_set.policy,
        version=trophy_set.version,
        parental_level=trophy_set.parental_level,
        title=trophy_set.title,
        detail=trophy_set.detail,
        icon=resolved_dir / 'ICON0.PNG',
        platinum=_point(trophy_set.platinum) if trophy_set.platinum is not None else None,
        items=tuple(_point(item) for item in trophy_set.items),
        localized=trophy_set.localized,
        extra_warnings=trophy_set.extra_warnings,
    )


def _resolve_icons_to_work(
    port_obj,
    cfg: TrophyConfig,
    trophy_set: TrophySet,
    resolved_dir: Path,
    *,
    allow_fetch_livearea: bool,
    pre_icon0_src: Path | None = None,
    icon0_src_checked: bool = False,
    step: progress.Step | None = None,
) -> tuple[TrophySet, Path | None]:
    """Write resolved ICON0.PNG and TROPnnn.PNG into `work/trophies/resolved/` and return updated TrophySet."""
    resolved_dir.mkdir(parents=True, exist_ok=True)

    if step is not None:
        step.note('ICON0.PNG')
    icon0_img, icon0_src = trophy_icons.compose_icon0(
        port_obj,
        title=trophy_set.title,
        explicit_icon=cfg.icon,
        icon_source=cfg.icon_source,
        icon_crop=cfg.icon_crop,
        allow_fetch_livearea=allow_fetch_livearea,
        pre_resolved_source=pre_icon0_src,
        source_already_checked=icon0_src_checked,
    )
    icon0_out = resolved_dir / 'ICON0.PNG'
    _write_if_changed(icon0_out, trophy_icons.encode_png(icon0_img))
    if step is not None:
        step.advance()

    def _resolve_item(item: TrophyItem) -> TrophyItem:
        png_name = f'TROP{item.id:03d}.PNG'
        if step is not None:
            step.note(png_name)
        out_path = resolved_dir / png_name
        if item.icon is not None and item.icon.is_file():
            try:
                data = convert_icon(item.icon, TROPHY_ICON_SIZE)
            except TrophyError as error:
                common.log(f'Trophies: warning: {error}; drawing placeholder for #{item.id:03d}')
                data = trophy_icons.encode_png(trophy_icons.draw_trophy_placeholder(item.grade, item.name, item.id))
        else:
            data = trophy_icons.encode_png(trophy_icons.draw_trophy_placeholder(item.grade, item.name, item.id))
        _write_if_changed(out_path, data)
        if step is not None:
            step.advance()
        return TrophyItem(
            id=item.id,
            key=item.key,
            grade=item.grade,
            hidden=item.hidden,
            name=item.name,
            detail=item.detail,
            icon=out_path,
            steam_id=item.steam_id,
        )

    resolved_plat = _resolve_item(trophy_set.platinum) if trophy_set.platinum is not None else None
    resolved_items = tuple(_resolve_item(item) for item in trophy_set.items)
    resolved_set = TrophySet(
        np_comm_id=trophy_set.np_comm_id,
        policy=trophy_set.policy,
        version=trophy_set.version,
        parental_level=trophy_set.parental_level,
        title=trophy_set.title,
        detail=trophy_set.detail,
        icon=icon0_out,
        platinum=resolved_plat,
        items=resolved_items,
        localized=trophy_set.localized,
        extra_warnings=trophy_set.extra_warnings,
    )
    return resolved_set, icon0_src


def _build_stamp(
    port_obj,
    cfg: TrophyConfig,
    lock_entries: Sequence[tuple[int, str]],
    steam_cache: trophy_steam.SteamCache | None,
    icon0_src: Path | None,
    trophy_set: TrophySet,
) -> str:
    digest = hashlib.sha256()
    for mod_path in (Path(__file__), Path(trophy_steam.__file__), Path(trophy_icons.__file__)):
        digest.update(mod_path.read_bytes())
    digest.update(json.dumps(port_obj.section('trophies'), sort_keys=True, default=str).encode('utf-8'))
    digest.update(f'{port_obj.game.name}\0{port_obj.game.steam_app_id}\0{cfg.np_comm_id}\0'.encode())
    digest.update(format_lock(lock_entries).encode('utf-8'))
    digest.update((steam_cache.cache_sha256 if steam_cache else 'offline').encode('utf-8'))
    for extra_path in (icon0_src, cfg.icon, cfg.platinum.icon if cfg.platinum else None):
        if extra_path is not None and extra_path.is_file():
            digest.update(extra_path.read_bytes())
    for ov in cfg.overrides.values():
        if ov.icon is not None and ov.icon.is_file():
            digest.update(ov.icon.read_bytes())
    # Include resolved PNG digests so manual edits in work/trophies/resolved trigger a rebuild.
    for path in (trophy_set.icon, *(t.icon for t in trophy_set.all_trophies)):
        if path is not None and path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def build_port(
    port_obj=None,
    out: Path | None = None,
    *,
    fetch_steam: bool = True,
    force: bool = False,
    http_get: trophy_steam.HttpFetcher | None = None,
    api_key: str | None = None,
) -> tuple[TrophySet, Path, Path]:
    """Fetch Steam data (with offline fallback), resolve grades/IDs/icons into work/, and build TROPHY.TRP + TSV."""
    p = port_obj or ports.current()
    cfg = load_config(p)
    steam_cache = (
        fetch(p, force=force, allow_offline=True, http_get=http_get, api_key=api_key)
        if fetch_steam
        else trophy_steam.load_cache(
            cache_dir(p),
            steam_app_id=p.game.steam_app_id,
            language=cfg.language,
            extra_languages=cfg.languages,
            allow_partial=True,
        )
    )
    if steam_cache is None and not fetch_steam:
        common.log('Trophies: offline mode with no Steam cache; using placeholder icons and port.toml/lock text')

    trophy_set, lock_entries, lock_changed = resolve(
        p,
        steam_cache=steam_cache,
        update_lock=steam_cache is not None,
        allow_cache_read=False,
    )
    if lock_changed and steam_cache is not None:
        common.log(f'Trophies: updated {cfg.lock_file} ({len(lock_entries)} locked IDs)')

    for warning in trophy_set.warnings:
        common.log(f'WARNING: {warning}')

    target = Path(out) if out is not None else p.work / 'trophies'
    resolved_dir = target / 'resolved'
    trp_path = target / 'TROPHY.TRP'
    map_path = target / 'trophies.tsv'
    stamp_path = target / 'stamp.txt'

    icon0_src = trophy_icons.find_icon0_source(
        p,
        explicit_icon=cfg.icon,
        icon_source=cfg.icon_source,
        allow_fetch_livearea=fetch_steam,
    )
    candidate_set = _with_resolved_icon_paths(trophy_set, resolved_dir)
    if (
        not force
        and stamp_path.is_file()
        and trp_path.is_file()
        and map_path.is_file()
        and all(
            icon_path is not None and icon_path.is_file()
            for icon_path in (candidate_set.icon, *(t.icon for t in candidate_set.all_trophies))
        )
    ):
        existing_stamp = _build_stamp(p, cfg, lock_entries, steam_cache, icon0_src, candidate_set)
        if stamp_path.read_text(encoding='utf-8', errors='replace').strip() == existing_stamp:
            return candidate_set, trp_path, map_path

    with progress.step('Building the trophy pack', total=1 + len(trophy_set.all_trophies), timed=True) as step:
        resolved_set, icon0_src = _resolve_icons_to_work(
            p,
            cfg,
            trophy_set,
            resolved_dir,
            allow_fetch_livearea=fetch_steam,
            pre_icon0_src=icon0_src,
            icon0_src_checked=True,
            step=step,
        )
        step.note('TROPHY.TRP')
        current_stamp = _build_stamp(p, cfg, lock_entries, steam_cache, icon0_src, resolved_set)
        trp_path, map_path = build(resolved_set, target)
        _write_if_changed(stamp_path, (current_stamp + '\n').encode('utf-8'))
    return resolved_set, trp_path, map_path


def install(build_dir: Path, port_obj=None) -> tuple[Path, Path] | None:
    """Fetch+build and copy TROPHY.TRP and trophies.tsv into a PS Vita build folder; no-op when [trophies] absent."""
    p = port_obj or ports.current()
    if not configured(p):
        return None
    trophy_set, trp_src, map_src = build_port(p)
    build_dir = Path(build_dir)
    trp_dst = build_dir / trp_relpath(trophy_set.np_comm_id)
    map_dst = build_dir / KEY_MAP_REL
    _write_if_changed(trp_dst, trp_src.read_bytes())
    _write_if_changed(map_dst, map_src.read_bytes())
    common.log(
        f'Trophies: {trp_dst.relative_to(build_dir).as_posix()} '
        f'({len(trophy_set.all_trophies)} trophies, {trophy_set.points} pts)'
    )
    return trp_dst, map_dst


# ---------------------------------------------------------------- verification & dump


def find_psp2pubcmd() -> Path | None:
    """Locate Sony's optional Publishing Tools psp2pubcmd.exe, or None if not installed."""
    if explicit := os.environ.get('PSP2PUBCMD'):
        path = Path(explicit)
        if path.is_file():
            return path
    for candidate in _PUBCMD_CANDIDATES:
        if candidate.is_file():
            return candidate
    if found := shutil.which('psp2pubcmd'):
        return Path(found)
    return None


def verify_with_pubcmd(trp_path: Path, pubcmd: Path | None = None) -> PubcmdResult:
    """Run `psp2pubcmd file_verify --iformat psp2_trp` on a TRP file."""
    tool = pubcmd or find_psp2pubcmd()
    if tool is None:
        raise FileNotFoundError('psp2pubcmd.exe not found')
    result = subprocess.run(
        [str(tool), 'file_verify', '--iformat', 'psp2_trp', str(trp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    stdout = result.stdout + result.stderr
    errors: list[str] = []
    unexpected: list[str] = []
    warnings: list[str] = []
    for line in stdout.splitlines():
        if line.startswith('[Error]'):
            errors.append(line)
            if not line.rstrip().endswith('Not signed.'):
                unexpected.append(line)
        elif line.startswith('[Warn]'):
            warnings.append(line)
    if result.returncode != 0 and not errors:
        msg = f'psp2pubcmd exited with status {result.returncode} without reporting an [Error] line'
        errors.append(msg)
        unexpected.append(msg)
    return PubcmdResult(
        returncode=result.returncode,
        errors=tuple(errors),
        unexpected_errors=tuple(unexpected),
        warnings=tuple(warnings),
        stdout=stdout,
    )


def verify_trp(trp_path: Path, *, use_pubcmd: bool = True) -> tuple[list[str], list[str], PubcmdResult | None]:
    """Verify a TROPHY.TRP binary structurally (SHA-1, XML, PNGs) and optionally with psp2pubcmd.
    Returns `(errors, warnings, pubcmd_result)`."""
    errors: list[str] = []
    warnings: list[str] = []
    archive = unpack_trp(Path(trp_path).read_bytes())
    if not archive.sha1_ok:
        errors.append('Header SHA-1 checksum mismatch')

    conf_entry = archive.get('TROPCONF.SFM')
    trop_entry = archive.get('TROP.SFM')
    icon0_entry = archive.get('ICON0.PNG')
    if conf_entry is None:
        errors.append('Missing TROPCONF.SFM')
    if trop_entry is None:
        errors.append('Missing TROP.SFM')
    if icon0_entry is None:
        errors.append('Missing ICON0.PNG')
    else:
        with Image.open(io.BytesIO(icon0_entry.data)) as img:
            if img.size != ICON0_SIZE:
                errors.append(f'ICON0.PNG is {img.size[0]}x{img.size[1]}, expected {ICON0_SIZE[0]}x{ICON0_SIZE[1]}')

    if conf_entry is not None:
        try:
            root = ET.fromstring(conf_entry.data.decode('utf-8'))
        except (UnicodeDecodeError, ET.ParseError) as error:
            errors.append(f'TROPCONF.SFM XML parse error: {error}')
        else:
            trophies_elems = root.findall('trophy')
            if not (1 <= len(trophies_elems) <= MAX_TROPHIES):
                errors.append(f'TROPCONF.SFM has {len(trophies_elems)} trophies (expected 1..{MAX_TROPHIES})')
            points = 0
            for expected_id, elem in enumerate(trophies_elems):
                tid = int(elem.attrib['id'])
                if tid != expected_id:
                    errors.append(f'TROPCONF.SFM trophy id {tid:03d} out of sequence (expected {expected_id:03d})')
                grade = elem.attrib.get('ttype', '')
                points += GRADE_POINTS.get(grade, 0)
                png_name = f'TROP{tid:03d}.PNG'
                png_entry = archive.get(png_name)
                if png_entry is None:
                    errors.append(f'Missing {png_name}')
                else:
                    with Image.open(io.BytesIO(png_entry.data)) as img:
                        if img.size != TROPHY_ICON_SIZE:
                            errors.append(
                                f'{png_name} is {img.size[0]}x{img.size[1]}, expected '
                                f'{TROPHY_ICON_SIZE[0]}x{TROPHY_ICON_SIZE[1]}'
                            )
            policy = root.attrib.get('policy', 'large')
            if policy in POLICY_POINTS:
                low, high = POLICY_POINTS[policy]
                if not (low <= points <= high):
                    warnings.append(f'Points {points} outside Sony "{policy}" policy range ({low}-{high})')
            if policy == 'large' and not any(
                elem.attrib.get('ttype') == 'G' and elem.attrib.get('pid') == '000' for elem in trophies_elems
            ):
                warnings.append(
                    'Policy "large" has no Gold trophy linked to the platinum (psp2pubcmd requires at least one)'
                )

    for entry in archive.entries:
        if entry.name == 'TROP.SFM' or (entry.name.startswith('TROP_') and entry.name.endswith('.SFM')):
            try:
                ET.fromstring(entry.data.decode('utf-8'))
            except (UnicodeDecodeError, ET.ParseError) as error:
                errors.append(f'{entry.name} XML parse error: {error}')

    pub_result = None
    if use_pubcmd and (pubcmd := find_psp2pubcmd()):
        pub_result = verify_with_pubcmd(Path(trp_path), pubcmd)
        errors.extend(pub_result.unexpected_errors)
        warnings.extend(pub_result.warnings)

    return errors, warnings, pub_result


def dump_trp(trp_path: Path, extract_dir: Path | None = None) -> str:
    """Format a human-readable dump of a TROPHY.TRP file, optionally extracting its entries."""
    archive = unpack_trp(Path(trp_path).read_bytes())
    lines = [
        f'{trp_path}: v{archive.version}, {archive.file_size} bytes, {len(archive.entries)} entries, '
        f'dev_flag={archive.dev_flag}, sha1={archive.sha1.hex()} ({"ok" if archive.sha1_ok else "BAD"})',
    ]
    for entry in archive.entries:
        detail = ''
        if entry.name.endswith('.PNG'):
            with Image.open(io.BytesIO(entry.data)) as img:
                detail = f'  PNG {img.size[0]}x{img.size[1]} {img.mode}'
        lines.append(f'  {entry.name:16s}  offset=0x{entry.offset:06x}  size={entry.size:7d}{detail}')
    if extract_dir is not None:
        extract_dir = Path(extract_dir)
        extract_dir.mkdir(parents=True, exist_ok=True)
        for entry in archive.entries:
            (extract_dir / entry.name).write_bytes(entry.data)
        lines.append(f'Extracted {len(archive.entries)} entries to {extract_dir}')
    trop_entry = archive.get('TROP.SFM')
    if trop_entry is not None:
        root = ET.fromstring(trop_entry.data.decode('utf-8'))
        np_id = (root.findtext('npcommid') or '').strip()
        ver = (root.findtext('trophyset-version') or '').strip()
        title = (root.findtext('title-name') or '').strip()
        policy = root.attrib.get('policy', '(default)')
        lines.append(f'Set: {np_id} v{ver} policy={policy} title={title!r}')
        for elem in root.findall('trophy'):
            tid = elem.attrib.get('id', '?')
            grade = elem.attrib.get('ttype', '?')
            hidden = ' hidden' if elem.attrib.get('hidden') == 'yes' else ''
            name = (elem.findtext('name') or '').strip()
            lines.append(f'  #{tid} [{grade}]{hidden} {name}')
    return '\n'.join(lines)


# ---------------------------------------------------------------- CLI


def _load_port_arg(port_dir: Path | None):
    return ports.load(port_dir) if port_dir else ports.current()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='python -m vitakit.trophies', description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='command', required=True)

    p_fetch = sub.add_parser('fetch', help='fetch Steam achievement metadata and icons into work/trophies/cache')
    p_fetch.add_argument('--port', type=Path, default=None, help='port root containing port.toml')
    p_fetch.add_argument('--force', action='store_true', help='re-download even if the cache is valid')

    p_build = sub.add_parser('build', help='fetch (if needed) and build TROPHY.TRP and trophies.tsv')
    p_build.add_argument('--out', type=Path, default=None, help='output folder (default: <port>/work/trophies)')
    p_build.add_argument('--port', type=Path, default=None, help='port root containing port.toml')
    p_build.add_argument('--offline', action='store_true', help='do not contact Steam; use cache or placeholders')
    p_build.add_argument('--force', action='store_true', help='re-fetch and rebuild even when stamps match')

    p_verify = sub.add_parser('verify', help='verify a TROPHY.TRP file or the port.toml [trophies] definition')
    p_verify.add_argument('trp', type=Path, nargs='?', default=None, help='TROPHY.TRP file to verify')
    p_verify.add_argument('--port', type=Path, default=None, help='port root containing port.toml')
    p_verify.add_argument('--no-pubcmd', action='store_true', help='skip Sony psp2pubcmd even if installed')

    p_dump = sub.add_parser('dump', help='inspect (and optionally extract) a TROPHY.TRP file')
    p_dump.add_argument('trp', type=Path, help='TROPHY.TRP file to dump')
    p_dump.add_argument('--extract', type=Path, default=None, help='extract entries into this folder')

    args = parser.parse_args(argv)
    try:
        if args.command == 'fetch':
            p = _load_port_arg(args.port)
            steam_cache = fetch(p, force=args.force, allow_offline=False)
            assert steam_cache is not None
            trophy_set, lock_entries, lock_changed = resolve(
                p, steam_cache=steam_cache, update_lock=True, allow_cache_read=False
            )
            cfg = load_config(p)
            status = ' (lock updated)' if lock_changed else ''
            print(
                f'Fetched {len(steam_cache.achievements)} Steam achievements for app {steam_cache.steam_app_id} '
                f'into {steam_cache.cache_dir} (sha256={steam_cache.cache_sha256[:12]}){status}; '
                f'{len(lock_entries)} locked IDs in {cfg.lock_file.name}, {trophy_set.points} pts'
            )
            for w in trophy_set.warnings:
                print(f'WARNING: {w}')
            return 0
        if args.command == 'build':
            p = _load_port_arg(args.port)
            trophy_set, trp_path, map_path = build_port(p, out=args.out, fetch_steam=not args.offline, force=args.force)
            print(f'Built {trp_path} ({len(trophy_set.all_trophies)} trophies, {trophy_set.points} pts) and {map_path}')
            return 0
        if args.command == 'verify':
            if args.trp is not None:
                errors, warnings, pub = verify_trp(args.trp, use_pubcmd=not args.no_pubcmd)
                for w in warnings:
                    print(f'WARNING: {w}')
                for e in errors:
                    print(f'ERROR: {e}', file=sys.stderr)
                if pub is not None and not errors:
                    print(f'Verified {args.trp} (structure + psp2pubcmd: only "Not signed.")')
                elif not errors:
                    print(f'Verified {args.trp} (structure ok; psp2pubcmd not run)')
                return 1 if errors else 0
            p = _load_port_arg(args.port)
            trophy_set, _lock, lock_changed = resolve(p, update_lock=False)
            if lock_changed:
                print(
                    'WARNING: trophies.lock is missing newly cached Steam achievements '
                    '(run `python -m vitakit.trophies fetch` to update the lock)'
                )
            for w in trophy_set.warnings:
                print(f'WARNING: {w}')
            print(
                f'Valid [trophies]: {trophy_set.np_comm_id} ({trophy_set.policy}, '
                f'{len(trophy_set.all_trophies)} trophies, {trophy_set.points} pts)'
            )
            return 0
        if args.command == 'dump':
            print(dump_trp(args.trp, extract_dir=args.extract))
            return 0
    except (TrophyError, trophy_steam.SteamFetchError, ports.PortNotFound, OSError, ET.ParseError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
