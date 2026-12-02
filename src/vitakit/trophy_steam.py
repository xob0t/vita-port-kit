"""Steam achievement metadata and icon fetcher/cache for PS Vita trophy builds.

Fetches achievement definitions, global unlock percentages and unlocked icons from public, keyless Steam endpoints
into `<port>/work/trophies/cache/`, records SHA-256 hashes of every downloaded payload in `manifest.json` +
`stamp.txt`, and reuses the cache offline once populated.

Endpoints used:
  1. Steam Community stats page:
       https://steamcommunity.com/stats/<appid>/achievements?l=<lang>
     with `Cookie: Steam_Language=<lang>` so Valve's SSR payload returns the requested language.
     - Modern SSR format (`<script type="application/json" id="valve-ssr-data">`) exposes `api_name`,
       localized `name` and `description` (including for hidden achievements), `hidden`, `icon_achieved`
       filename, and `globalpercentages` keyed by `internal_key`.
     - Legacy HTML format (`<div class="achieveRow">`) is supported as a parser fallback; it exposes
       display `name`, `description`, unlock `percent`, and icon URL, but no `api_name` or explicit `hidden`
       flag (the caller maps achievements by display name in that case).
  2. Keyless global unlock percentages API:
       https://api.steampowered.com/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/?gameid=<appid>
     Returns `api_name -> percent` JSON without an API key; merged to supply or confirm percentages.
  3. Optional Web API schema (ONLY when `STEAM_WEB_API_KEY` is set in the environment):
       https://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/?key=<KEY>&appid=<appid>&l=<lang>
     Returns `api_name`, `displayName`, `description`, `hidden` (0/1), and full icon URL. The API key is
     never written to logs, cache manifests or stamps.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import html.parser
import http.client
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from vitakit import common
from vitakit.downgrade import progress

CACHE_SCHEMA_VERSION = 1
DEFAULT_LANGUAGE = 'english'

COMMUNITY_STATS_URL = 'https://steamcommunity.com/stats/{appid}/achievements?l={lang}'
GLOBAL_PCT_URL = 'https://api.steampowered.com/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/?gameid={appid}'
SCHEMA_FOR_GAME_URL = (
    'https://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/?key={key}&appid={appid}&l={lang}'
)
ICON_CDN_BASES = (
    'https://shared.fastly.steamstatic.com/community_assets/images/apps/{appid}/{filename}',
    'https://cdn.akamai.steamstatic.com/steamcommunity/public/images/apps/{appid}/{filename}',
)

# Steam `l=` language name -> PS Vita Sony TROP_XX.SFM two-digit language code.
STEAM_TO_SONY_LANG: dict[str, str] = {
    'japanese': '00',
    'english': '01',
    'french': '02',
    'spanish': '03',
    'german': '04',
    'italian': '05',
    'dutch': '06',
    'portuguese': '07',
    'russian': '08',
    'korean': '09',
    'tchinese': '10',
    'schinese': '11',
    'finnish': '12',
    'swedish': '13',
    'danish': '14',
    'norwegian': '15',
    'polish': '16',
    'brazilian': '17',
    'turkish': '19',
    'latam': '20',
}

_SSR_SCRIPT_RE = re.compile(
    r'<script\b[^>]*\bid=["\']valve-ssr-data["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_PCT_RE = re.compile(r'(\d+(?:\.\d+)?)\s*%')
_TAG_RE = re.compile(r'<[^>]+>')


class SteamFetchError(RuntimeError):
    """Raised when Steam achievement metadata or icons cannot be fetched or parsed."""


@dataclass(frozen=True)
class SteamAchievement:
    api_name: str | None  # None only when parsed from legacy community HTML without a Web API key
    name: str
    description: str
    hidden: bool
    percent: float | None
    icon_url: str
    icon_file: str | None = None  # relative path inside cache_dir (e.g. "icons/abc.jpg")
    icon_sha256: str | None = None

    @property
    def identifier(self) -> str:
        """Stable key used when api_name is present, else display name."""
        return self.api_name if self.api_name else self.name


@dataclass(frozen=True)
class SteamCache:
    steam_app_id: str
    language: str
    extra_languages: tuple[str, ...]
    cache_dir: Path
    achievements: tuple[SteamAchievement, ...]
    translations: dict[str, dict[str, tuple[str, str]]]  # lang -> {api_name_or_name: (name, description)}
    sources: dict[str, dict[str, str]]  # raw filename -> {"url": sanitized_url, "sha256": hex}
    cache_sha256: str
    complete: bool = True

    def icon_path(self, achievement: SteamAchievement) -> Path | None:
        if not achievement.icon_file:
            return None
        path = self.cache_dir / achievement.icon_file
        return path if path.is_file() else None


HttpFetcher = Callable[[str, dict[str, str]], bytes]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + '.part')
    part.write_bytes(data)
    part.replace(path)


_KEY_QUERY_RE = re.compile(r'(?i)([?&]key=)[^&#\s\'"]*')


def _extract_url_keys(url: str) -> tuple[str, ...]:
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return ()
    return tuple(v for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k.lower() == 'key' and v)


def _has_key_param(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.query and any(k.lower() == 'key' for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)):
        return True
    return bool(_KEY_QUERY_RE.search(url))


def _redact_text(text: str, secrets: Sequence[str] = ()) -> str:
    out = _KEY_QUERY_RE.sub(r'\1<STEAM_WEB_API_KEY>', text)
    variants: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        variants.add(secret)
        variants.add(urllib.parse.quote(secret, safe=''))
        variants.add(urllib.parse.quote(secret))
        variants.add(urllib.parse.quote_plus(secret))
    for variant in sorted(variants, key=len, reverse=True):
        out = out.replace(variant, '<STEAM_WEB_API_KEY>')
    return out


def default_http_get(url: str, headers: dict[str, str]) -> bytes:
    """Download `url` with `User-Agent` and optional extra headers."""
    req_headers = {'User-Agent': common.USER_AGENT, **headers}
    has_key = _has_key_param(url)
    secrets = _extract_url_keys(url)
    redacted_error_msg: str | None = None
    try:
        request = urllib.request.Request(url, headers=req_headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError) as error:
        err_msg = _redact_text(str(error), secrets)
        msg = f'GET {_redact_url(url)} failed: {err_msg}'
        if has_key:
            redacted_error_msg = msg
        else:
            raise SteamFetchError(msg) from error
    raise SteamFetchError(redacted_error_msg) from None


def _redact_url(url: str) -> str:
    """Strip any Steam Web API `key=` query parameter before logging or persisting."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return _KEY_QUERY_RE.sub(r'\1<STEAM_WEB_API_KEY>', url)
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    redacted = [(k, '<STEAM_WEB_API_KEY>' if k.lower() == 'key' else v) for k, v in pairs]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(redacted)))


def _strip_tags(fragment: str) -> str:
    return ' '.join(html_lib.unescape(_TAG_RE.sub('', fragment)).split())


def _parse_percent(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(pct) or not (0.0 <= pct <= 100.0):
        return None
    return pct


def _icon_url_from_field(appid: str, value: str) -> str:
    value = value.strip()
    if not value:
        return ''
    if value.startswith(('http://', 'https://')):
        return value
    return ICON_CDN_BASES[0].format(appid=appid, filename=value)


def _fallback_icon_urls(appid: str, icon_url: str) -> list[str]:
    if not icon_url:
        return []
    urls = [icon_url]
    # If the primary Steam CDN URL is one of our known bases, add the alternate CDN as a fallback.
    filename = icon_url.rsplit('/', 1)[-1]
    if filename and not filename.startswith('http'):
        for template in ICON_CDN_BASES:
            candidate = template.format(appid=appid, filename=filename)
            if candidate not in urls:
                urls.append(candidate)
    return urls


def parse_community_ssr(html_text: str, appid: str) -> list[SteamAchievement] | None:
    """Parse achievements from Steam Community's React SSR `valve-ssr-data` payload.
    Returns `None` if the page does not contain a `valve-ssr-data` script."""
    match = _SSR_SCRIPT_RE.search(html_text)
    if not match:
        return None
    try:
        ssr = json.loads(match.group(1))
    except json.JSONDecodeError as error:
        raise SteamFetchError(f'Invalid valve-ssr-data JSON on Steam Community page: {error}') from error
    if not isinstance(ssr, dict):
        raise SteamFetchError('Invalid valve-ssr-data JSON: expected object')

    render_ctx = ssr.get('renderContext')
    if render_ctx is None:
        return None
    if not isinstance(render_ctx, dict):
        raise SteamFetchError('Invalid valve-ssr-data renderContext: expected object')

    raw_query_data = render_ctx.get('queryData')
    if raw_query_data is None:
        return None
    if isinstance(raw_query_data, str):
        try:
            query_data = json.loads(raw_query_data)
        except json.JSONDecodeError as error:
            raise SteamFetchError(f'Invalid renderContext.queryData JSON: {error}') from error
        if not isinstance(query_data, dict):
            raise SteamFetchError('Invalid renderContext.queryData JSON: expected object')
    elif isinstance(raw_query_data, dict):
        query_data = raw_query_data
    else:
        raise SteamFetchError('Invalid renderContext.queryData: expected object or JSON string')

    queries = query_data.get('queries')
    if queries is None:
        return None
    if not isinstance(queries, list):
        raise SteamFetchError('Invalid renderContext.queryData.queries: expected list')

    schema_data = None
    pct_by_internal: dict[str, float] = {}
    for entry in queries:
        if not isinstance(entry, dict):
            continue
        qkey = entry.get('queryKey')
        if not isinstance(qkey, list) or not qkey or qkey[0] != 'achievements':
            continue
        state = entry.get('state')
        if not isinstance(state, dict):
            raise SteamFetchError('Invalid achievements query state in valve-ssr-data: expected object')
        data = state.get('data')
        if data is None:
            continue
        if not isinstance(data, dict):
            raise SteamFetchError('Invalid achievements query data in valve-ssr-data: expected object')
        if qkey[-1] == 'schema_v2':
            schema_data = data
        elif qkey[-1] == 'globalpercentages':
            raw_pcts = data.get('percentages')
            if raw_pcts is None:
                continue
            if not isinstance(raw_pcts, dict):
                raise SteamFetchError('Invalid globalpercentages.percentages in valve-ssr-data: expected object')
            for k, v in raw_pcts.items():
                parsed_pct = _parse_percent(v)
                if parsed_pct is not None:
                    pct_by_internal[str(k)] = parsed_pct

    if schema_data is None:
        return None

    groups = schema_data.get('groups')
    if groups is None:
        return []
    if not isinstance(groups, list):
        raise SteamFetchError('Invalid achievements schema_v2.groups in valve-ssr-data: expected list')

    achievements: list[SteamAchievement] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        if group.get('archived') or group.get('developeronly') or group.get('ispublic') is False:
            continue
        raw_items = group.get('achievements')
        if raw_items is None:
            continue
        if not isinstance(raw_items, list):
            raise SteamFetchError('Invalid achievements group.achievements in valve-ssr-data: expected list')
        for item in raw_items:
            if not isinstance(item, dict) or item.get('archived'):
                continue
            api_name = str(item.get('api_name') or '').strip()
            name = str(item.get('name') or '').strip()
            if not api_name and not name:
                continue
            desc = str(item.get('description') or '').strip()
            hidden = bool(item.get('hidden', False))
            internal_key = item.get('internal_key')
            pct = pct_by_internal.get(str(internal_key)) if internal_key is not None else None
            icon_field = str(item.get('icon_achieved') or '')
            achievements.append(
                SteamAchievement(
                    api_name=api_name or None,
                    name=name or api_name,
                    description=desc,
                    hidden=hidden,
                    percent=pct,
                    icon_url=_icon_url_from_field(appid, icon_field),
                )
            )
    return achievements


class _LegacyAchieveParser(html.parser.HTMLParser):
    """Streaming HTMLParser for Steam Community's legacy `<div class="achieveRow">` markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.achievements: list[SteamAchievement] = []
        self._div_depth = 0
        self._row_depth: int | None = None
        self._img_holder_depth: int | None = None
        self._pct_tag: str | None = None
        self._pct_nest = 0
        self._in_h3 = False
        self._in_h5 = False
        self._got_h3 = False
        self._got_h5 = False
        self._name_parts: list[str] = []
        self._desc_parts: list[str] = []
        self._pct_parts: list[str] = []
        self._icon_url = ''
        self._icon_from_holder = False

    def _start_row(self, depth: int) -> None:
        if self._row_depth is not None:
            self._finish_row()
        self._row_depth = depth
        self._img_holder_depth = None
        self._pct_tag = None
        self._pct_nest = 0
        self._in_h3 = False
        self._in_h5 = False
        self._got_h3 = False
        self._got_h5 = False
        self._name_parts = []
        self._desc_parts = []
        self._pct_parts = []
        self._icon_url = ''
        self._icon_from_holder = False

    def _finish_row(self) -> None:
        if self._row_depth is None:
            return
        name = ' '.join(''.join(self._name_parts).split())
        if name:
            desc = ' '.join(''.join(self._desc_parts).split())
            pct_text = ' '.join(''.join(self._pct_parts).split())
            pct_match = _PCT_RE.search(pct_text)
            pct = _parse_percent(pct_match.group(1)) if pct_match else None
            self.achievements.append(
                SteamAchievement(
                    api_name=None,
                    name=name,
                    description=desc,
                    hidden=False,
                    percent=pct,
                    icon_url=self._icon_url.strip(),
                )
            )
        self._row_depth = None
        self._img_holder_depth = None
        self._pct_tag = None
        self._pct_nest = 0
        self._in_h3 = False
        self._in_h5 = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or '') for k, v in attrs}
        classes = {tok.lower() for tok in attr_map.get('class', '').split()}

        if tag == 'div':
            self._div_depth += 1
            if 'achieverow' in classes:
                self._start_row(self._div_depth)
                return

        if self._row_depth is None:
            return

        if tag == 'div' and 'achieveimgholder' in classes and self._img_holder_depth is None:
            self._img_holder_depth = self._div_depth

        if self._pct_tag is not None:
            if tag == self._pct_tag:
                self._pct_nest += 1
        elif 'achievepercent' in classes:
            self._pct_tag = tag
            self._pct_nest = 1

        if tag == 'h3' and not self._got_h3:
            self._in_h3 = True
        elif tag == 'h5' and not self._got_h5:
            self._in_h5 = True
        elif tag == 'img':
            src = attr_map.get('src', '').strip()
            if src:
                if self._img_holder_depth is not None and not self._icon_from_holder:
                    self._icon_url = src
                    self._icon_from_holder = True
                elif not self._icon_url:
                    self._icon_url = src

    def handle_endtag(self, tag: str) -> None:
        if self._row_depth is not None:
            if tag == 'h3' and self._in_h3:
                self._in_h3 = False
                self._got_h3 = True
            elif tag == 'h5' and self._in_h5:
                self._in_h5 = False
                self._got_h5 = True
            if self._pct_tag is not None and tag == self._pct_tag:
                self._pct_nest -= 1
                if self._pct_nest <= 0:
                    self._pct_tag = None
                    self._pct_nest = 0

        if tag == 'div':
            if self._img_holder_depth is not None and self._div_depth == self._img_holder_depth:
                self._img_holder_depth = None
            if self._row_depth is not None and self._div_depth == self._row_depth:
                self._finish_row()
            self._div_depth = max(0, self._div_depth - 1)

    def handle_data(self, data: str) -> None:
        if self._row_depth is None:
            return
        if self._in_h3:
            self._name_parts.append(data)
        if self._in_h5:
            self._desc_parts.append(data)
        if self._pct_tag is not None:
            self._pct_parts.append(data)

    def close(self) -> None:
        super().close()
        self._finish_row()


def parse_community_html_legacy(html_text: str) -> list[SteamAchievement]:
    """Fallback parser for Steam Community's legacy `<div class="achieveRow">` HTML markup.
    Does not expose `api_name` or explicit `hidden` flags."""
    parser = _LegacyAchieveParser()
    parser.feed(html_text)
    parser.close()
    return parser.achievements


def parse_community_page(html_text: str, appid: str) -> list[SteamAchievement]:
    """Parse achievements from Steam Community's stats page (modern SSR first, then legacy HTML)."""
    ssr_items = parse_community_ssr(html_text, appid)
    if ssr_items:
        return ssr_items
    legacy_items = parse_community_html_legacy(html_text)
    if legacy_items:
        return legacy_items
    raise SteamFetchError(f'Could not find achievements in Steam Community stats page for app {appid}')


def parse_global_percentages(raw_bytes: bytes) -> dict[str, float]:
    """Parse `ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2` JSON -> `{api_name: percent}`."""
    try:
        payload = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SteamFetchError(f'Invalid global percentages JSON: {error}') from error
    if not isinstance(payload, dict):
        raise SteamFetchError('Invalid global percentages JSON: expected object')
    container = payload.get('achievementpercentages')
    if container is None:
        return {}
    if not isinstance(container, dict):
        raise SteamFetchError('Invalid global percentages JSON: achievementpercentages must be an object')
    items = container.get('achievements')
    if items is None:
        return {}
    if not isinstance(items, list):
        raise SteamFetchError('Invalid global percentages JSON: achievements must be a list')
    out: dict[str, float] = {}
    for entry in items:
        if not isinstance(entry, dict) or 'name' not in entry or 'percent' not in entry:
            continue
        parsed_pct = _parse_percent(entry['percent'])
        if parsed_pct is not None:
            out[str(entry['name'])] = parsed_pct
    return out


def _parse_hidden_flag(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in ('0', 'false', ''):
            return False
        if cleaned in ('1', 'true'):
            return True
    raise SteamFetchError(f'Invalid GetSchemaForGame hidden flag: {value!r}')


def parse_schema_for_game(raw_bytes: bytes) -> list[SteamAchievement]:
    """Parse `ISteamUserStats/GetSchemaForGame/v2` JSON -> list of SteamAchievement."""
    try:
        payload = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SteamFetchError(f'Invalid GetSchemaForGame JSON: {error}') from error
    if not isinstance(payload, dict):
        raise SteamFetchError('Invalid GetSchemaForGame JSON: expected object')
    game = payload.get('game')
    if not isinstance(game, dict):
        raise SteamFetchError('Invalid GetSchemaForGame JSON: game must be an object')
    stats = game.get('availableGameStats')
    if not isinstance(stats, dict):
        raise SteamFetchError('Invalid GetSchemaForGame JSON: availableGameStats must be an object')
    raw_items = stats.get('achievements')
    if not isinstance(raw_items, list):
        raise SteamFetchError('GetSchemaForGame response has no availableGameStats.achievements')
    out: list[SteamAchievement] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        api_name = str(entry.get('name') or '').strip()
        if not api_name:
            continue
        display_name = str(entry.get('displayName') or api_name).strip()
        description = str(entry.get('description') or '').strip()
        hidden = _parse_hidden_flag(entry.get('hidden', 0))
        icon_url = str(entry.get('icon') or '').strip()
        out.append(
            SteamAchievement(
                api_name=api_name,
                name=display_name,
                description=description,
                hidden=hidden,
                percent=None,
                icon_url=icon_url,
            )
        )
    if not out:
        raise SteamFetchError('GetSchemaForGame returned an empty achievement list')
    return out


def _safe_icon_filename(achievement: SteamAchievement, index: int) -> str:
    tail = achievement.icon_url.rsplit('/', 1)[-1].split('?', 1)[0]
    ext = Path(tail).suffix.lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        ext = '.jpg'
    stem = re.sub(r'[^A-Za-z0-9._-]+', '_', achievement.identifier).strip('._') or f'ach_{index:03d}'
    url_hash = _sha256(achievement.icon_url.encode('utf-8'))[:10]
    return f'{index:03d}_{stem[:40]}_{url_hash}{ext}'


def _compute_cache_sha256(
    steam_app_id: str,
    language: str,
    extra_languages: tuple[str, ...],
    sources: dict[str, dict[str, str]],
    achievements: list[dict],
    translations: dict[str, dict[str, list[str]]],
    *,
    complete: bool = True,
) -> str:
    payload = {
        'schema_version': CACHE_SCHEMA_VERSION,
        'steam_app_id': steam_app_id,
        'language': language,
        'extra_languages': list(extra_languages),
        'complete': complete,
        'sources': sources,
        'achievements': achievements,
        'translations': translations,
    }
    return _sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8'))


def load_cache(
    cache_dir: Path,
    *,
    steam_app_id: str,
    language: str = DEFAULT_LANGUAGE,
    extra_languages: tuple[str, ...] = (),
    allow_partial: bool = False,
) -> SteamCache | None:
    """Load and verify a previously fetched Steam cache from `cache_dir`, or return `None` if missing/stale.

    When `allow_partial` is False (default), returns `None` if any icon or requested extra language is missing
    so online runs retry them. When `allow_partial` is True (e.g. `--offline`), returns a verified partial cache
    with `complete=False`.
    """
    manifest_path = cache_dir / 'manifest.json'
    stamp_path = cache_dir / 'stamp.txt'
    if not manifest_path.is_file() or not stamp_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(data, dict)
        or data.get('schema_version') != CACHE_SCHEMA_VERSION
        or str(data.get('steam_app_id')) != str(steam_app_id)
        or data.get('language') != language
    ):
        return None

    raw_extra = data.get('extra_languages')
    if not isinstance(raw_extra, list) or not all(isinstance(lang, str) for lang in raw_extra):
        return None
    fetched_extra = tuple(raw_extra)
    recorded_complete = data.get('complete', True)
    if not isinstance(recorded_complete, bool):
        return None

    raw_achievements = data.get('achievements')
    sources = data.get('sources') or {}
    raw_translations = data.get('translations') or {}
    recorded_sha = data.get('cache_sha256')
    if (
        not isinstance(raw_achievements, list)
        or not raw_achievements
        or not isinstance(sources, dict)
        or not isinstance(raw_translations, dict)
        or not isinstance(recorded_sha, str)
    ):
        return None

    expected_sha = _compute_cache_sha256(
        str(steam_app_id),
        language,
        fetched_extra,
        sources,
        raw_achievements,
        raw_translations,
        complete=recorded_complete,
    )
    try:
        stamp_text = stamp_path.read_text(encoding='utf-8').strip()
    except (OSError, UnicodeDecodeError):
        return None
    if expected_sha != recorded_sha or stamp_text != recorded_sha:
        return None

    achievements: list[SteamAchievement] = []
    missing_icons = 0
    for entry in raw_achievements:
        if not isinstance(entry, dict):
            return None
        api_name = entry.get('api_name')
        if api_name is not None and not isinstance(api_name, str):
            return None
        icon_file = entry.get('icon_file')
        if icon_file is not None and not isinstance(icon_file, str):
            return None
        icon_sha = entry.get('icon_sha256')
        if icon_sha is not None and not isinstance(icon_sha, str):
            return None
        icon_url = entry.get('icon_url') or ''
        if not isinstance(icon_url, str):
            return None
        raw_pct = entry.get('percent')
        if raw_pct is None:
            pct = None
        else:
            pct = _parse_percent(raw_pct)
            if pct is None:
                return None
        if icon_file:
            icon_path = cache_dir / icon_file
            if not icon_path.is_file():
                return None
            try:
                if icon_sha and _sha256(icon_path.read_bytes()) != icon_sha:
                    return None
            except OSError:
                return None
        elif icon_url:
            missing_icons += 1
        achievements.append(
            SteamAchievement(
                api_name=api_name,
                name=str(entry.get('name') or ''),
                description=str(entry.get('description') or ''),
                hidden=bool(entry.get('hidden', False)),
                percent=pct,
                icon_url=icon_url,
                icon_file=icon_file,
                icon_sha256=icon_sha,
            )
        )

    translations: dict[str, dict[str, tuple[str, str]]] = {}
    for lang, mapping in raw_translations.items():
        if not isinstance(lang, str) or not isinstance(mapping, dict):
            return None
        parsed_map: dict[str, tuple[str, str]] = {}
        for k, v in mapping.items():
            if not isinstance(v, list) or len(v) != 2:
                return None
            parsed_map[str(k)] = (str(v[0]), str(v[1]))
        translations[lang] = parsed_map

    is_complete = recorded_complete and missing_icons == 0 and fetched_extra == tuple(extra_languages)
    if not is_complete and not allow_partial:
        return None

    return SteamCache(
        steam_app_id=str(steam_app_id),
        language=language,
        extra_languages=fetched_extra,
        cache_dir=cache_dir,
        achievements=tuple(achievements),
        translations=translations,
        sources=sources,
        cache_sha256=recorded_sha,
        complete=is_complete,
    )


def _fetch_language_schema(
    appid: str,
    lang: str,
    *,
    api_key: str | None,
    http_get: HttpFetcher,
) -> tuple[list[SteamAchievement], list[tuple[str, bytes]], dict[str, dict[str, str]]]:
    """Fetch achievement list for one language, preferring GetSchemaForGame when `api_key` is set.
    Returns `(achievements, raw_files_to_write, sources_entries)` without mutating disk yet."""
    raw_files: list[tuple[str, bytes]] = []
    sources: dict[str, dict[str, str]] = {}
    if api_key:
        schema_url = SCHEMA_FOR_GAME_URL.format(
            key=urllib.parse.quote(api_key, safe=''),
            appid=urllib.parse.quote(appid, safe=''),
            lang=urllib.parse.quote(lang, safe=''),
        )
        raw = http_get(schema_url, {})
        raw_name = f'raw/schema_{lang}.json'
        raw_files.append((f'schema_{lang}.json', raw))
        sources[raw_name] = {'url': _redact_url(schema_url), 'sha256': _sha256(raw)}
        items = parse_schema_for_game(raw)
        # GetSchemaForGame strips descriptions on hidden achievements; try community SSR to fill them if needed.
        if any(a.hidden and not a.description for a in items):
            try:
                comm_url = COMMUNITY_STATS_URL.format(appid=appid, lang=urllib.parse.quote(lang))
                comm_raw = http_get(comm_url, {'Cookie': f'Steam_Language={lang}'})
                comm_name = f'raw/community_{lang}.html'
                raw_files.append((f'community_{lang}.html', comm_raw))
                sources[comm_name] = {'url': comm_url, 'sha256': _sha256(comm_raw)}
                comm_items = parse_community_page(comm_raw.decode('utf-8', errors='replace'), appid)
                desc_by_api = {c.api_name: c.description for c in comm_items if c.api_name and c.description}
                desc_by_name = {c.name: c.description for c in comm_items if c.description}
                items = [
                    SteamAchievement(
                        api_name=a.api_name,
                        name=a.name,
                        description=a.description
                        or desc_by_api.get(a.api_name or '', '')
                        or desc_by_name.get(a.name, ''),
                        hidden=a.hidden,
                        percent=a.percent,
                        icon_url=a.icon_url,
                    )
                    for a in items
                ]
            except SteamFetchError:
                pass
        return items, raw_files, sources

    comm_url = COMMUNITY_STATS_URL.format(appid=appid, lang=urllib.parse.quote(lang))
    raw = http_get(comm_url, {'Cookie': f'Steam_Language={lang}'})
    raw_name = f'raw/community_{lang}.html'
    raw_files.append((f'community_{lang}.html', raw))
    sources[raw_name] = {'url': comm_url, 'sha256': _sha256(raw)}
    return parse_community_page(raw.decode('utf-8', errors='replace'), appid), raw_files, sources


def fetch(
    cache_dir: Path,
    *,
    steam_app_id: str,
    language: str = DEFAULT_LANGUAGE,
    extra_languages: tuple[str, ...] = (),
    force: bool = False,
    api_key: str | None = None,
    http_get: HttpFetcher | None = None,
    step: progress.Step | None = None,
) -> SteamCache:
    """Populate (or reuse) the Steam achievement cache in `cache_dir` for `steam_app_id`.

    When `force` is False and the cache already matches `(steam_app_id, language, extra_languages)` with intact
    SHA-256 hashes, returns the cached data without touching the network.
    """
    appid = str(steam_app_id).strip()
    if not appid:
        raise SteamFetchError('[game] steam_app_id is required to fetch Steam achievements')

    complete_cache = load_cache(
        cache_dir,
        steam_app_id=appid,
        language=language,
        extra_languages=extra_languages,
        allow_partial=False,
    )
    if not force and complete_cache is not None:
        return complete_cache

    if step is None:
        with progress.step('Fetching Steam achievements', timed=True) as own_step:
            return _fetch_uncached(
                cache_dir,
                appid=appid,
                language=language,
                extra_languages=extra_languages,
                force=force,
                api_key=api_key,
                http_get=http_get,
                complete_cache=complete_cache,
                step=own_step,
            )
    return _fetch_uncached(
        cache_dir,
        appid=appid,
        language=language,
        extra_languages=extra_languages,
        force=force,
        api_key=api_key,
        http_get=http_get,
        complete_cache=complete_cache,
        step=step,
    )


def _fetch_uncached(
    cache_dir: Path,
    *,
    appid: str,
    language: str,
    extra_languages: tuple[str, ...],
    force: bool,
    api_key: str | None,
    http_get: HttpFetcher | None,
    complete_cache: SteamCache | None,
    step: progress.Step,
) -> SteamCache:
    prev_cache = complete_cache or load_cache(
        cache_dir,
        steam_app_id=appid,
        language=language,
        extra_languages=extra_languages,
        allow_partial=True,
    )

    raw_getter = http_get or default_http_get
    key = api_key if api_key is not None else (os.environ.get('STEAM_WEB_API_KEY') or '').strip() or None
    if key:

        def getter(url: str, headers: dict[str, str]) -> bytes:
            redacted_err: str | None = None
            try:
                return raw_getter(url, headers)
            except SteamFetchError as error:
                redacted_err = _redact_text(str(error), (key,))
            raise SteamFetchError(redacted_err) from None
    else:
        getter = raw_getter

    raw_dir = cache_dir / 'raw'
    icons_dir = cache_dir / 'icons'

    # Reuse an existing partial API-keyed cache when not forced, retrying only missing icons and languages.
    reuse_partial = not force and prev_cache is not None and any(a.api_name for a in prev_cache.achievements)
    if reuse_partial:
        assert prev_cache is not None
        raw_dir.mkdir(parents=True, exist_ok=True)
        icons_dir.mkdir(parents=True, exist_ok=True)
        sources = dict(prev_cache.sources)
        missing_icon_count = sum(1 for a in prev_cache.achievements if a.icon_url and not a.icon_file)
        missing_lang_count = sum(
            1
            for extra_lang in extra_languages
            if extra_lang not in prev_cache.extra_languages or prev_cache.translations.get(extra_lang) is None
        )
        total = missing_icon_count + missing_lang_count
        if total > 0:
            step.update(0, total=total)
        merged: list[SteamAchievement] = []
        for index, ach in enumerate(prev_cache.achievements):
            icon_file = ach.icon_file
            icon_sha = ach.icon_sha256
            if ach.icon_url and not icon_file:
                step.note(ach.identifier)
                icon_bytes = None
                last_error: Exception | None = None
                for candidate_url in _fallback_icon_urls(appid, ach.icon_url):
                    try:
                        icon_bytes = getter(candidate_url, {})
                        break
                    except SteamFetchError as error:
                        last_error = error
                if icon_bytes is None:
                    common.log(f'Trophies: warning: icon download failed for {ach.identifier!r} ({last_error})')
                else:
                    filename = _safe_icon_filename(ach, index)
                    _write_atomic(icons_dir / filename, icon_bytes)
                    icon_file = f'icons/{filename}'
                    icon_sha = _sha256(icon_bytes)
                step.advance()
            merged.append(
                SteamAchievement(
                    api_name=ach.api_name,
                    name=ach.name,
                    description=ach.description,
                    hidden=ach.hidden,
                    percent=ach.percent,
                    icon_url=ach.icon_url,
                    icon_file=icon_file,
                    icon_sha256=icon_sha,
                )
            )
    else:
        common.log(f'Trophies: fetching Steam achievements for app {appid} ({language})')
        step.note(f'app {appid} ({language})')
        items, primary_raws, sources = _fetch_language_schema(appid, language, api_key=key, http_get=getter)

        # Prefer keeping a previous good cache (with API names) over a degraded legacy-HTML refetch (no API names).
        if (
            prev_cache is not None
            and any(a.api_name for a in prev_cache.achievements)
            and not any(a.api_name for a in items)
        ):
            common.log(
                f'Trophies: warning: Steam returned legacy HTML without API names for app {appid}; '
                f'keeping previous good cache in {cache_dir}'
            )
            return prev_cache

        raw_dir.mkdir(parents=True, exist_ok=True)
        icons_dir.mkdir(parents=True, exist_ok=True)
        for filename, payload in primary_raws:
            _write_atomic(raw_dir / filename, payload)

        # Keyless global percentages API: supplies percentages when GetSchemaForGame is used and confirms/supplements
        # SSR percentages. Non-fatal if community SSR already populated percentages.
        pct_url = GLOBAL_PCT_URL.format(appid=appid)
        pct_map: dict[str, float] = {}
        step.note('global percentages')
        try:
            pct_raw = getter(pct_url, {})
            _write_atomic(raw_dir / 'global_pct.json', pct_raw)
            sources['raw/global_pct.json'] = {'url': pct_url, 'sha256': _sha256(pct_raw)}
            pct_map = parse_global_percentages(pct_raw)
        except SteamFetchError as error:
            if all(a.percent is None for a in items):
                common.log(f'Trophies: warning: could not fetch global achievement percentages ({error})')

        total = sum(1 for a in items if a.icon_url) + len(extra_languages)
        if total > 0:
            step.update(0, total=total)

        merged = []
        for index, ach in enumerate(items):
            percent = pct_map.get(ach.api_name) if (ach.api_name and ach.api_name in pct_map) else ach.percent
            icon_file = None
            icon_sha = None
            if ach.icon_url:
                step.note(ach.identifier)
                icon_bytes = None
                last_error = None
                for candidate_url in _fallback_icon_urls(appid, ach.icon_url):
                    try:
                        icon_bytes = getter(candidate_url, {})
                        break
                    except SteamFetchError as error:
                        last_error = error
                if icon_bytes is None:
                    common.log(f'Trophies: warning: icon download failed for {ach.identifier!r} ({last_error})')
                else:
                    filename = _safe_icon_filename(ach, index)
                    _write_atomic(icons_dir / filename, icon_bytes)
                    icon_file = f'icons/{filename}'
                    icon_sha = _sha256(icon_bytes)
                step.advance()
            merged.append(
                SteamAchievement(
                    api_name=ach.api_name,
                    name=ach.name,
                    description=ach.description,
                    hidden=ach.hidden,
                    percent=percent,
                    icon_url=ach.icon_url,
                    icon_file=icon_file,
                    icon_sha256=icon_sha,
                )
            )

    translations: dict[str, dict[str, tuple[str, str]]] = {}
    raw_translations: dict[str, dict[str, list[str]]] = {}
    fetched_extra_languages: list[str] = []
    for extra_lang in extra_languages:
        if reuse_partial and prev_cache is not None and extra_lang in prev_cache.extra_languages:
            existing_map = prev_cache.translations.get(extra_lang)
            if existing_map is not None:
                translations[extra_lang] = existing_map
                raw_translations[extra_lang] = {k: [v[0], v[1]] for k, v in existing_map.items()}
                fetched_extra_languages.append(extra_lang)
                continue
        step.note(extra_lang)
        try:
            lang_items, lang_raws, lang_sources = _fetch_language_schema(
                appid, extra_lang, api_key=key, http_get=getter
            )
        except SteamFetchError as error:
            common.log(f'Trophies: warning: could not fetch Steam language {extra_lang!r} ({error})')
            step.advance()
            continue
        for filename, payload in lang_raws:
            _write_atomic(raw_dir / filename, payload)
        sources.update(lang_sources)
        lang_map: dict[str, tuple[str, str]] = {}
        for idx, lang_ach in enumerate(lang_items):
            lookup = lang_ach.api_name
            if not lookup and idx < len(merged):
                lookup = merged[idx].identifier
            if lookup:
                lang_map[lookup] = (lang_ach.name, lang_ach.description)
        translations[extra_lang] = lang_map
        raw_translations[extra_lang] = {k: [v[0], v[1]] for k, v in lang_map.items()}
        fetched_extra_languages.append(extra_lang)
        step.advance()

    missing_icons = sum(1 for a in merged if a.icon_url and not a.icon_file)
    fetched_extra_tuple = tuple(fetched_extra_languages)
    is_complete = missing_icons == 0 and fetched_extra_tuple == tuple(extra_languages)

    serialized_achievements = [
        {
            'api_name': a.api_name,
            'name': a.name,
            'description': a.description,
            'hidden': a.hidden,
            'percent': a.percent,
            'icon_url': a.icon_url,
            'icon_file': a.icon_file,
            'icon_sha256': a.icon_sha256,
        }
        for a in merged
    ]
    cache_sha = _compute_cache_sha256(
        appid,
        language,
        fetched_extra_tuple,
        sources,
        serialized_achievements,
        raw_translations,
        complete=is_complete,
    )
    manifest = {
        'schema_version': CACHE_SCHEMA_VERSION,
        'steam_app_id': appid,
        'language': language,
        'extra_languages': fetched_extra_languages,
        'complete': is_complete,
        'sources': sources,
        'achievements': serialized_achievements,
        'translations': raw_translations,
        'cache_sha256': cache_sha,
    }
    _write_atomic(
        cache_dir / 'manifest.json', (json.dumps(manifest, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    )
    _write_atomic(cache_dir / 'stamp.txt', (cache_sha + '\n').encode('utf-8'))
    return SteamCache(
        steam_app_id=appid,
        language=language,
        extra_languages=fetched_extra_tuple,
        cache_dir=cache_dir,
        achievements=tuple(merged),
        translations=translations,
        sources=sources,
        cache_sha256=cache_sha,
        complete=is_complete,
    )
