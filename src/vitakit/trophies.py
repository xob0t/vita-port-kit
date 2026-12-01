"""PS Vita trophy pack (TROPHY.TRP v2) packer, validator, key-map emitter and CLI.

    python -m vitakit.trophies build [--out DIR] [--port DIR]
    python -m vitakit.trophies verify [TROPHY.TRP] [--port DIR]
    python -m vitakit.trophies dump TROPHY.TRP [--extract DIR]

A port configures its trophy set in port.toml under [trophies] (docs/trophies.md). Both the editor-free builder
(vitakit.builder) and the editor pipeline (vitakit.downgrade.pipeline) build TROPHY.TRP into
sce_sys/trophy/<np_comm_id>/TROPHY.TRP and emit the runtime key->id map to Media/Plugins/trophies.tsv.

Packing does not need Sony's Publishing Tools; when psp2pubcmd.exe is installed, `verify` runs it as an optional
second check (allowing only the expected "Not signed." error on unsigned homebrew packs).
"""

import argparse
import hashlib
import io
import os
import re
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from vitakit import common
from vitakit import port as ports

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
ICON0_SIZE = (320, 176)
TROPHY_ICON_SIZE = (240, 240)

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
POLICY_POINTS = {'large': (950, 1050), 'small': (285, 315)}

KEY_MAP_REL = Path('Media') / 'Plugins' / 'trophies.tsv'

_TOP_KEYS = {'np_comm_id', 'policy', 'version', 'parental_level', 'title', 'detail', 'icon', 'platinum', 'items'}
_PLATINUM_KEYS = {'name', 'detail', 'icon', 'hidden'}
_ITEM_KEYS = {'id', 'key', 'grade', 'hidden', 'name', 'detail', 'icon'}

_PUBCMD_CANDIDATES = (
    Path(r'C:\Program Files (x86)\SCE\PSP2\Tools\Publishing Tools\bin\psp2pubcmd.exe'),
    Path(r'C:\Program Files\SCE\PSP2\Tools\Publishing Tools\bin\psp2pubcmd.exe'),
)


class TrophyError(ValueError):
    pass


@dataclass(frozen=True)
class TrophyItem:
    id: int
    key: str | None  # None for platinum (unlocked automatically by firmware)
    grade: str  # 'P', 'G', 'S', or 'B'
    hidden: bool
    name: str
    detail: str
    icon: Path


@dataclass(frozen=True)
class TrophySet:
    np_comm_id: str
    policy: str  # 'large' or 'small'
    version: str  # 'XX.YY'
    parental_level: int
    title: str
    detail: str
    icon: Path
    platinum: TrophyItem | None
    items: tuple[TrophyItem, ...]

    @property
    def all_trophies(self) -> tuple[TrophyItem, ...]:
        return (self.platinum, *self.items) if self.platinum is not None else self.items

    @property
    def points(self) -> int:
        return sum(GRADE_POINTS[t.grade] for t in self.all_trophies)

    @property
    def warnings(self) -> list[str]:
        warnings: list[str] = []
        low, high = POLICY_POINTS[self.policy]
        pts = self.points
        if not (low <= pts <= high):
            warnings.append(
                f'Trophy set {self.np_comm_id} totals {pts} points; Sony\'s "{self.policy}" policy expects '
                f'{low}-{high} (the firmware does not enforce points, but psp2pubcmd file_verify will flag it).'
            )
        if self.policy == 'large' and not any(t.grade == 'G' for t in self.items):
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


def _check_keys(table: dict, allowed: set[str], where: str):
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise TrophyError(f'{where}: unknown key(s) {", ".join(unknown)} (known: {", ".join(sorted(allowed))})')


def _require_str(
    table: dict,
    key: str,
    where: str,
    *,
    max_bytes: int | None = None,
    max_lines: int | None = None,
    normalize_newlines: bool = False,
    check_control: bool = False,
    allow_empty: bool = False,
) -> str:
    if key not in table:
        raise TrophyError(f'{where}: missing required key "{key}"')
    value = table[key]
    if not isinstance(value, str):
        raise TrophyError(f'{where}.{key}: expected string, got {type(value).__name__}')
    if normalize_newlines:
        value = value.replace('\r\n', '\n').replace('\r', '\n')
    if not allow_empty and not value.strip():
        raise TrophyError(f'{where}.{key}: must not be empty')
    if check_control:
        for ch in value:
            code = ord(ch)
            if code < 0x20 and ch != '\n':
                raise TrophyError(f'{where}.{key}: must not contain control character 0x{code:02X}')
    if max_lines is not None:
        lines = value.count('\n') + 1
        if lines > max_lines:
            noun = 'line' if max_lines == 1 else 'lines'
            raise TrophyError(f'{where}.{key}: has {lines} lines, exceeds limit of {max_lines} {noun}')
    if max_bytes is not None:
        raw = value.encode('utf-8')
        if len(raw) > max_bytes:
            raise TrophyError(
                f'{where}.{key}: {len(raw)} UTF-8 bytes, exceeds limit of {max_bytes} bytes ({max_bytes + 1} with NUL)'
            )
    return value


def _require_bool(table: dict, key: str, where: str, default: bool = False) -> bool:
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, bool):
        raise TrophyError(f'{where}.{key}: expected boolean, got {type(value).__name__}')
    return value


def _resolve_icon(raw: str, root: Path) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (root / path)


def validate_np_comm_id(np_comm_id: str, where: str = '[trophies].np_comm_id') -> str:
    if not isinstance(np_comm_id, str) or not NP_COMM_ID_RE.fullmatch(np_comm_id):
        raise TrophyError(f'{where}: {np_comm_id!r} must be 12 characters matching ^[A-Z0-9]{{9}}_\\d\\d$')
    if any(np_comm_id.startswith(prefix) for prefix in RETAIL_PREFIXES):
        raise TrophyError(
            f'{where}: refusing {np_comm_id!r} — IDs starting with {", ".join(RETAIL_PREFIXES)} belong to retail '
            'PlayStation titles; use your homebrew title ID (e.g. "<TITLE_ID>_00")'
        )
    if np_comm_id.endswith(('_08', '_09')):
        raise TrophyError(
            f'{where}: refusing {np_comm_id!r} — Unity 2018.2 editor builds write the two-digit suffix verbatim as a '
            'C++ integer literal, making 08 and 09 invalid octal; use _00.._07 or _10.._99'
        )
    return np_comm_id


def from_table(
    table: dict,
    *,
    root: Path,
    default_title: str = '',
    default_title_id: str | None = None,
) -> TrophySet:
    """Validate and construct a TrophySet from a parsed [trophies] TOML table."""
    if not isinstance(table, dict) or not table:
        raise TrophyError('port.toml: [trophies] table is missing or empty')
    _check_keys(table, _TOP_KEYS, '[trophies]')

    np_comm_id = table.get('np_comm_id')
    if np_comm_id is None:
        if not default_title_id:
            raise TrophyError(
                '[trophies]: np_comm_id is not set and neither [vita] title_id nor [builder] content_id is set'
            )
        np_comm_id = f'{default_title_id}_00'
    validate_np_comm_id(np_comm_id)

    version = table.get('version', '01.00')
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise TrophyError(f'[trophies].version: {version!r} must match XX.YY (e.g. "01.00")')

    parental_level = table.get('parental_level', 0)
    if isinstance(parental_level, bool) or not isinstance(parental_level, int) or not (0 <= parental_level <= 11):
        raise TrophyError(f'[trophies].parental_level: expected integer 0..11, got {parental_level!r}')

    if 'title' in table:
        title = _require_str(
            table,
            'title',
            '[trophies]',
            max_bytes=MAX_NAME_BYTES,
            max_lines=MAX_TITLE_LINES,
            normalize_newlines=True,
            check_control=True,
        )
    elif default_title:
        title = _require_str(
            {'title': default_title},
            'title',
            '[trophies]',
            max_bytes=MAX_NAME_BYTES,
            max_lines=MAX_TITLE_LINES,
            normalize_newlines=True,
            check_control=True,
        )
    else:
        raise TrophyError('[trophies]: missing required key "title"')
    detail = _require_str(
        table,
        'detail',
        '[trophies]',
        max_bytes=MAX_DETAIL_BYTES,
        normalize_newlines=True,
        check_control=True,
    )
    icon = _resolve_icon(_require_str(table, 'icon', '[trophies]'), root)

    platinum = None
    if 'platinum' in table:
        plat = table['platinum']
        if not isinstance(plat, dict):
            raise TrophyError('[trophies.platinum]: expected table')
        _check_keys(plat, _PLATINUM_KEYS, '[trophies.platinum]')
        plat_hidden = _require_bool(plat, 'hidden', '[trophies.platinum]', default=False)
        if plat_hidden:
            raise TrophyError('[trophies.platinum].hidden: platinum trophy cannot be hidden on PS Vita')
        platinum = TrophyItem(
            id=0,
            key=None,
            grade='P',
            hidden=False,
            name=_require_str(
                plat,
                'name',
                '[trophies.platinum]',
                max_bytes=MAX_NAME_BYTES,
                max_lines=MAX_NAME_LINES,
                normalize_newlines=True,
                check_control=True,
            ),
            detail=_require_str(
                plat,
                'detail',
                '[trophies.platinum]',
                max_bytes=MAX_DETAIL_BYTES,
                normalize_newlines=True,
                check_control=True,
            ),
            icon=_resolve_icon(_require_str(plat, 'icon', '[trophies.platinum]'), root),
        )

    policy = table.get('policy', 'large' if platinum is not None else 'small')
    if policy not in POLICY_POINTS:
        raise TrophyError(f'[trophies].policy: {policy!r} must be "large" or "small"')
    if policy == 'large' and platinum is None:
        raise TrophyError('[trophies]: policy "large" requires [trophies.platinum] (use policy = "small" without one)')
    if policy == 'small' and platinum is not None:
        raise TrophyError('[trophies]: policy "small" cannot include [trophies.platinum] (use policy = "large")')

    raw_items = table.get('items')
    if not isinstance(raw_items, list) or not raw_items:
        raise TrophyError('[trophies]: [[trophies.items]] must be a non-empty list of trophies')

    items: list[TrophyItem] = []
    seen_ids: set[int] = set()
    seen_keys: set[str] = set()
    if platinum is not None:
        seen_ids.add(0)

    for index, entry in enumerate(raw_items):
        where = f'[[trophies.items]][{index}]'
        if not isinstance(entry, dict):
            raise TrophyError(f'{where}: expected table')
        _check_keys(entry, _ITEM_KEYS, where)
        if 'id' not in entry:
            raise TrophyError(f'{where}: missing required key "id"')
        tid = entry['id']
        if isinstance(tid, bool) or not isinstance(tid, int) or not (0 <= tid < MAX_TROPHIES):
            raise TrophyError(f'{where}.id: expected integer 0..{MAX_TROPHIES - 1}, got {tid!r}')
        if tid == 0 and platinum is not None:
            raise TrophyError(f'{where}.id: 0 is reserved for [trophies.platinum]; start items at id = 1')
        if tid in seen_ids:
            raise TrophyError(f'{where}.id: duplicate trophy id {tid}')
        seen_ids.add(tid)

        key = _require_str(entry, 'key', where)
        if any(ch in key for ch in ('\t', '\r', '\n')):
            raise TrophyError(f'{where}.key: {key!r} must not contain tabs or newlines')
        for ch in key:
            if ord(ch) < 0x20:
                raise TrophyError(f'{where}.key: must not contain control character 0x{ord(ch):02X}')
        if key in seen_keys:
            raise TrophyError(f'{where}.key: duplicate achievement key {key!r}')
        seen_keys.add(key)

        raw_grade = _require_str(entry, 'grade', where)
        if raw_grade.lower() in ('p', 'platinum'):
            raise TrophyError(f'{where}.grade: define the platinum trophy under [trophies.platinum], not in items')
        grade = GRADE_MAP.get(raw_grade.lower())
        if grade is None:
            raise TrophyError(f'{where}.grade: {raw_grade!r} must be B, S, or G (bronze, silver, gold)')

        items.append(
            TrophyItem(
                id=tid,
                key=key,
                grade=grade,
                hidden=_require_bool(entry, 'hidden', where, default=False),
                name=_require_str(
                    entry,
                    'name',
                    where,
                    max_bytes=MAX_NAME_BYTES,
                    max_lines=MAX_NAME_LINES,
                    normalize_newlines=True,
                    check_control=True,
                ),
                detail=_require_str(
                    entry,
                    'detail',
                    where,
                    max_bytes=MAX_DETAIL_BYTES,
                    normalize_newlines=True,
                    check_control=True,
                ),
                icon=_resolve_icon(_require_str(entry, 'icon', where), root),
            )
        )

    total = len(items) + (1 if platinum is not None else 0)
    if total > MAX_TROPHIES:
        raise TrophyError(f'[trophies]: {total} trophies exceeds the PS Vita limit of {MAX_TROPHIES}')

    expected_ids = set(range(total))
    if seen_ids != expected_ids:
        missing = sorted(expected_ids - seen_ids)
        extra = sorted(seen_ids - expected_ids)
        parts = []
        if missing:
            parts.append(f'missing id(s) {missing}')
        if extra:
            parts.append(f'out-of-range id(s) {extra}')
        raise TrophyError(f'[trophies]: trophy IDs must be contiguous 0..{total - 1} ({"; ".join(parts)})')

    items.sort(key=lambda t: t.id)
    return TrophySet(
        np_comm_id=np_comm_id,
        policy=policy,
        version=version,
        parental_level=parental_level,
        title=title,
        detail=detail,
        icon=icon,
        platinum=platinum,
        items=tuple(items),
    )


def _default_title_id(port_obj) -> str | None:
    if tid := port_obj.section('vita').get('title_id'):
        return tid
    content_id = port_obj.section('builder').get('content_id') or ''
    if len(content_id) >= 16:
        return content_id[7:16]
    return None


def load(port_obj=None) -> TrophySet:
    """Load and validate [trophies] from port.toml."""
    p = port_obj or ports.current()
    return from_table(
        p.section('trophies'),
        root=p.root,
        default_title=p.game.name,
        default_title_id=_default_title_id(p),
    )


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


def trop_xml(trophy_set: TrophySet) -> str:
    """Render TROP.SFM XML (default language) with the unsigned signature placeholder."""
    lines = [
        f'<trophyconf version="1.1" platform="psp2" policy="{trophy_set.policy}">',
        f' <npcommid>{trophy_set.np_comm_id}</npcommid>',
        f' <trophyset-version>{trophy_set.version}</trophyset-version>',
        f' <parental-level license-area="default">{trophy_set.parental_level}</parental-level>',
        f' <title-name>{escape_xml(trophy_set.title)}</title-name>',
        f' <title-detail>{escape_xml(trophy_set.detail)}</title-detail>',
    ]
    for item in trophy_set.all_trophies:
        hidden = 'yes' if item.hidden else 'no'
        pid = _pid_of(trophy_set, item)
        lines.append(f' <trophy id="{item.id:03d}" hidden="{hidden}" ttype="{item.grade}" pid="{pid}">')
        lines.append(f'  <name>{escape_xml(item.name)}</name>')
        lines.append(f'  <detail>{escape_xml(item.detail)}</detail>')
        lines.append(' </trophy>')
    lines.append('</trophyconf>\n')
    return UNSIGNED_SIGNATURE + '\n'.join(lines)


def convert_icon(path: Path, size: tuple[int, int]) -> bytes:
    """Read an image, convert to RGBA, resize to `size` with Lanczos if needed, and encode as PNG."""
    if not path.is_file():
        raise TrophyError(f'Trophy icon not found: {path}')
    try:
        with Image.open(path) as img:
            rgba = img.convert('RGBA')
            if rgba.size != size:
                rgba = rgba.resize(size, Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgba.save(buf, format='PNG')
            return buf.getvalue()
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


def build_trp_bytes(trophy_set: TrophySet) -> bytes:
    """Build TROPHY.TRP bytes from a validated TrophySet (converting icons with Pillow)."""
    entries: list[tuple[str, bytes]] = [
        ('TROPCONF.SFM', tropconf_xml(trophy_set).encode('utf-8')),
        ('TROP.SFM', trop_xml(trophy_set).encode('utf-8')),
        ('ICON0.PNG', convert_icon(trophy_set.icon, ICON0_SIZE)),
        *((f'TROP{item.id:03d}.PNG', convert_icon(item.icon, TROPHY_ICON_SIZE)) for item in trophy_set.all_trophies),
    ]
    return pack_trp(entries)


def key_map_text(trophy_set: TrophySet) -> str:
    """Runtime TSV map: line 1 is np_comm_id, then `<id>\\t<key>` for each unlockable trophy."""
    lines = [f'np_comm_id\t{trophy_set.np_comm_id}', *(f'{item.id}\t{item.key}' for item in trophy_set.items)]
    return '\n'.join(lines) + '\n'


def _write_if_changed(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_bytes() == data:
        return
    path.write_bytes(data)


def build(trophy_set: TrophySet, out: Path) -> tuple[Path, Path]:
    """Write TROPHY.TRP and trophies.tsv into `out`, returning `(trp_path, map_path)`."""
    out = Path(out)
    trp_path = out / 'TROPHY.TRP'
    map_path = out / 'trophies.tsv'
    _write_if_changed(trp_path, build_trp_bytes(trophy_set))
    _write_if_changed(map_path, key_map_text(trophy_set).encode('utf-8'))
    return trp_path, map_path


def build_port(port_obj=None, out: Path | None = None) -> tuple[TrophySet, Path, Path]:
    """Load [trophies] from `port_obj` (default current port), log any warnings, and build into `out`."""
    p = port_obj or ports.current()
    trophy_set = load(p)
    for warning in trophy_set.warnings:
        common.log(f'WARNING: {warning}')
    target = Path(out) if out is not None else p.work / 'trophies'
    trp_path, map_path = build(trophy_set, target)
    return trophy_set, trp_path, map_path


def install(build_dir: Path, port_obj=None) -> tuple[Path, Path] | None:
    """Build and copy TROPHY.TRP and trophies.tsv into a PS Vita build folder; no-op when [trophies] is absent."""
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
            trophies = root.findall('trophy')
            if not (1 <= len(trophies) <= MAX_TROPHIES):
                errors.append(f'TROPCONF.SFM has {len(trophies)} trophies (expected 1..{MAX_TROPHIES})')
            points = 0
            for expected_id, elem in enumerate(trophies):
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
                elem.attrib.get('ttype') == 'G' and elem.attrib.get('pid') == '000' for elem in trophies
            ):
                warnings.append(
                    'Policy "large" has no Gold trophy linked to the platinum (psp2pubcmd requires at least one)'
                )

    if trop_entry is not None:
        try:
            ET.fromstring(trop_entry.data.decode('utf-8'))
        except (UnicodeDecodeError, ET.ParseError) as error:
            errors.append(f'TROP.SFM XML parse error: {error}')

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


def _load_port_arg(port_dir: Path | None):
    return ports.load(port_dir) if port_dir else ports.current()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='python -m vitakit.trophies', description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='command', required=True)

    p_build = sub.add_parser('build', help='build TROPHY.TRP and trophies.tsv from port.toml [trophies]')
    p_build.add_argument('--out', type=Path, default=None, help='output folder (default: <port>/work/trophies)')
    p_build.add_argument('--port', type=Path, default=None, help='port root containing port.toml')

    p_verify = sub.add_parser('verify', help='verify a TROPHY.TRP file or the port.toml [trophies] definition')
    p_verify.add_argument('trp', type=Path, nargs='?', default=None, help='TROPHY.TRP file to verify')
    p_verify.add_argument('--port', type=Path, default=None, help='port root containing port.toml')
    p_verify.add_argument('--no-pubcmd', action='store_true', help='skip Sony psp2pubcmd even if installed')

    p_dump = sub.add_parser('dump', help='inspect (and optionally extract) a TROPHY.TRP file')
    p_dump.add_argument('trp', type=Path, help='TROPHY.TRP file to dump')
    p_dump.add_argument('--extract', type=Path, default=None, help='extract entries into this folder')

    args = parser.parse_args(argv)
    try:
        if args.command == 'build':
            p = _load_port_arg(args.port)
            trophy_set, trp_path, map_path = build_port(p, out=args.out)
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
            trophy_set = load(p)
            missing_icons = [
                path for path in (trophy_set.icon, *(t.icon for t in trophy_set.all_trophies)) if not path.is_file()
            ]
            if missing_icons:
                for path in missing_icons:
                    print(f'ERROR: missing icon {path}', file=sys.stderr)
                return 1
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
    except (TrophyError, ports.PortNotFound, OSError, ET.ParseError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
