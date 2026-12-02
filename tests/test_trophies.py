"""Tests for PS Vita trophy support: Steam build-time fetch & cache, rarity grade fitting across 1..128,
ID lock stability, icon upscaling / LiveArea ICON0 composition / generic placeholders, port.toml [trophies]
schema, TRP v2 binary packer, CLI, Sony psp2pubcmd oracle, and builder/pipeline wiring."""

import hashlib
import io
import json
import struct
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image

from vitakit import common, port, trophies, trophy_icons, trophy_steam
from vitakit.downgrade import pipeline

PUBCMD = trophies.find_psp2pubcmd()
SDK_SAMPLE_TRP = Path(
    r'C:\vitasdk\sdk\target\samples\sample_code\network\api_np\np_trophy\sce_sys\trophy\NPXS00032_00\TROPHY.TRP'
)


def _jpeg_bytes(size=(64, 64), color=(30, 90, 150)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG', quality=90)
    return buf.getvalue()


def _png_file(path: Path, size=(64, 64), mode='RGB', color=(30, 90, 150)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size, color).save(path, format='PNG')
    return path


def _make_ssr_html(
    appid: str, achievements: list[dict], *, language: str = 'english', include_pcts: bool = True
) -> bytes:
    """Hand-crafted Valve React SSR page in the shape of steamcommunity.com/stats/<appid>/achievements."""
    schema_items = []
    pcts = {}
    for i, item in enumerate(achievements):
        ikey = 100 + i
        schema_items.append(
            {
                'internal_key': ikey,
                'api_name': item['api_name'],
                'name': item['name'],
                'description': item.get('description', ''),
                'hidden': bool(item.get('hidden', False)),
                'archived': bool(item.get('archived', False)),
                'icon_achieved': item['icon_file'],
                'icon_unachieved': 'gray_' + item['icon_file'],
                'groupid': 0,
            }
        )
        if 'percent' in item and item['percent'] is not None:
            pcts[str(ikey)] = item['percent']

    queries = [
        {
            'queryKey': ['achievements', int(appid), 'schema_v2'],
            'state': {
                'data': {
                    'appid': int(appid),
                    'language': language,
                    'groups': [
                        {
                            'id': 0,
                            'name': '',
                            'archived': False,
                            'ispublic': True,
                            'developeronly': False,
                            'order': 0,
                            'achievements': schema_items,
                        }
                    ],
                }
            },
        }
    ]
    if include_pcts:
        queries.append(
            {
                'queryKey': ['achievements', int(appid), 'globalpercentages'],
                'state': {'data': {'percentages': pcts}},
            }
        )
    ssr_payload = {'renderContext': {'queryData': json.dumps({'mutations': [], 'queries': queries})}}
    doc = (
        '<!DOCTYPE html><html><head>'
        f'<script type="application/json" id="valve-ssr-data">{json.dumps(ssr_payload)}</script>'
        '</head><body></body></html>'
    )
    return doc.encode('utf-8')


def _make_legacy_html(appid: str, achievements: list[dict]) -> bytes:
    """Hand-crafted legacy Steam Community achievements HTML (<div class="achieveRow">)."""
    rows = []
    for item in achievements:
        pct = f'{item["percent"]:.1f}%' if item.get('percent') is not None else ''
        icon_url = f'https://cdn.akamai.steamstatic.com/steamcommunity/public/images/apps/{appid}/{item["icon_file"]}'
        rows.append(
            '<div class="achieveRow">'
            f'<div class="achieveImgHolder"><img src="{icon_url}"></div>'
            '<div class="achieveTxtHolder">'
            f'<div class="achievePercent">{pct}</div>'
            f'<div class="achieveTxt"><h3>{item["name"]}</h3><h5>{item.get("description", "")}</h5></div>'
            '</div></div>'
        )
    return ('<html><body>' + ''.join(rows) + '</body></html>').encode('utf-8')


def _make_global_pct_json(achievements: list[dict]) -> bytes:
    return json.dumps(
        {
            'achievementpercentages': {
                'achievements': [
                    {'name': item['api_name'], 'percent': f'{item["percent"]:.1f}'}
                    for item in achievements
                    if item.get('api_name') and item.get('percent') is not None
                ]
            }
        }
    ).encode('utf-8')


def _make_schema_for_game_json(appid: str, achievements: list[dict]) -> bytes:
    return json.dumps(
        {
            'game': {
                'gameName': 'Example',
                'availableGameStats': {
                    'achievements': [
                        {
                            'name': item['api_name'],
                            'displayName': item['name'],
                            'description': '' if item.get('hidden') else item.get('description', ''),
                            'hidden': 1 if item.get('hidden') else 0,
                            'icon': (
                                f'https://shared.fastly.steamstatic.com/community_assets/images/apps/{appid}/'
                                f'{item["icon_file"]}'
                            ),
                        }
                        for item in achievements
                    ]
                },
            }
        }
    ).encode('utf-8')


def _fixture_achievements(count: int = 12) -> list[dict]:
    """Synthetic fixture achievements for made-up app 123456 with descending rarity percentages."""
    return [
        {
            'api_name': f'ACH_{i:02d}',
            'name': f'Milestone & <{i}>' if i == 1 else f'Milestone {i}',
            'description': f'Line 1\nComplete milestone {i}.',
            'hidden': i == count,
            'percent': round(90.0 - i * (80.0 / max(count, 1)), 1),
            'icon_file': f'icon_{i:02d}.jpg',
        }
        for i in range(1, count + 1)
    ]


def _make_mock_http(
    appid: str,
    achievements: list[dict],
    *,
    legacy_html: bool = False,
    translations: dict[str, list[dict]] | None = None,
    fail_primary_cdn: bool = False,
    calls: list[tuple[str, dict[str, str]]] | None = None,
):
    icon_blobs = {
        item['icon_file']: _jpeg_bytes((64, 64), (20 + i * 10, 80, 140)) for i, item in enumerate(achievements)
    }

    def fake_get(url: str, headers: dict[str, str]) -> bytes:
        if calls is not None:
            calls.append((url, dict(headers)))
        if 'GetGlobalAchievementPercentagesForApp' in url:
            return _make_global_pct_json(achievements)
        if 'GetSchemaForGame' in url:
            for lang, lang_items in (translations or {}).items():
                if f'l={lang}' in url:
                    return _make_schema_for_game_json(appid, lang_items)
            return _make_schema_for_game_json(appid, achievements)
        if f'/stats/{appid}/achievements' in url:
            lang = 'english'
            selected = achievements
            for tlang, lang_items in (translations or {}).items():
                if f'l={tlang}' in url or headers.get('Cookie') == f'Steam_Language={tlang}':
                    lang = tlang
                    selected = lang_items
                    break
            if legacy_html:
                return _make_legacy_html(appid, selected)
            return _make_ssr_html(appid, selected, language=lang)
        for filename, blob in icon_blobs.items():
            if url.endswith('/' + filename):
                if fail_primary_cdn and 'shared.fastly.steamstatic.com' in url:
                    raise trophy_steam.SteamFetchError('simulated primary CDN 503')
                return blob
        raise trophy_steam.SteamFetchError(f'Unexpected mock URL: {url}')

    return fake_get


# ---------------------------------------------------------------- schema & config validation


def test_config_defaults_policies_and_validation(tmp_path):
    # Minimal large policy: platinum defaults synthesized automatically, detail defaults automatically.
    cfg = trophies.parse_config(
        {'policy': 'large'},
        root=tmp_path,
        default_title='Example',
        default_title_id='EXMP00001',
    )
    assert cfg.np_comm_id == 'EXMP00001_00'
    assert cfg.policy == 'large'
    assert cfg.version == '01.00'
    assert cfg.parental_level == 0
    assert cfg.language == 'english'
    assert cfg.languages == ()
    assert cfg.lock_file == tmp_path / 'trophies.lock'
    assert cfg.platinum is not None
    assert cfg.platinum.name == 'Example Platinum'
    assert 'Example' in cfg.platinum.detail

    # Small & freemium policies omit platinum.
    for pol in ('small', 'freemium'):
        c = trophies.parse_config({'policy': pol}, root=tmp_path, default_title='Example', default_title_id='EXMP00002')
        assert c.policy == pol
        assert c.platinum is None

    # Refuses platinum on small/freemium and hidden platinum.
    for pol in ('small', 'freemium'):
        with pytest.raises(trophies.TrophyError, match='cannot include'):
            trophies.parse_config(
                {'policy': pol, 'platinum': {'name': 'Plat'}},
                root=tmp_path,
                default_title='Example',
                default_title_id='EXMP00001',
            )
    with pytest.raises(trophies.TrophyError, match='cannot be hidden'):
        trophies.parse_config(
            {'policy': 'large', 'platinum': {'hidden': True}},
            root=tmp_path,
            default_title='Example',
            default_title_id='EXMP00001',
        )

    # Legacy inline [[trophies.items]] rejected with helpful migration hint.
    with pytest.raises(trophies.TrophyError, match='unknown key'):
        trophies.parse_config(
            {'policy': 'small', 'items': []},
            root=tmp_path,
            default_title='Example',
            default_title_id='EXMP00001',
        )


def test_config_refuses_retail_and_bad_np_comm_id(tmp_path):
    with pytest.raises(trophies.TrophyError, match='NPWR'):
        trophies.parse_config({'np_comm_id': 'NPWR12345_00'}, root=tmp_path, default_title='Example')
    for bad in ('EXMP00001', 'EXMP00001_0', 'exmp00001_00', 'EXMP00001_AA', 'SHORT_00'):
        with pytest.raises(trophies.TrophyError, match='12 characters'):
            trophies.parse_config({'np_comm_id': bad}, root=tmp_path, default_title='Example')
    for octal_bad in ('EXMP00001_08', 'EXMP00001_09'):
        with pytest.raises(trophies.TrophyError, match='octal'):
            trophies.parse_config({'np_comm_id': octal_bad}, root=tmp_path, default_title='Example')
    for ok_id in ('EXMP00001_00', 'EXMP00001_07', 'EXMP00001_10', 'EXMP00001_99'):
        cfg = trophies.parse_config({'np_comm_id': ok_id}, root=tmp_path, default_title='Example')
        assert cfg.np_comm_id == ok_id


def test_config_text_limits_control_chars_and_languages(tmp_path):
    for bad_ch in ('\x00', '\x01', '\t', '\x0b', '\x0c', '\x1f'):
        with pytest.raises(trophies.TrophyError, match='control character'):
            trophies.parse_config(
                {'title': f'Bad{bad_ch}Title'}, root=tmp_path, default_title='Example', default_title_id='EXMP00001'
            )
        with pytest.raises(trophies.TrophyError, match='control character'):
            trophies.parse_config(
                {'overrides': {'ACH_1': {'detail': f'Bad{bad_ch}Detail'}}},
                root=tmp_path,
                default_title='Example',
                default_title_id='EXMP00001',
            )

    cfg = trophies.parse_config(
        {'title': 'L1\r\nL2\rL3', 'detail': 'A\r\nB\rC\nD', 'languages': ['french', 'german']},
        root=tmp_path,
        default_title='Example',
        default_title_id='EXMP00001',
    )
    assert cfg.title == 'L1\nL2\nL3'
    assert cfg.detail == 'A\nB\nC\nD'
    assert cfg.languages == ('french', 'german')

    with pytest.raises(trophies.TrophyError, match='exceeds limit of 3 lines'):
        trophies.parse_config({'title': '1\n2\n3\n4'}, root=tmp_path, default_title_id='EXMP00001')
    with pytest.raises(trophies.TrophyError, match='exceeds limit of 1 line'):
        trophies.parse_config(
            {'overrides': {'ACH_1': {'name': 'Two\nLines'}}},
            root=tmp_path,
            default_title='Example',
            default_title_id='EXMP00001',
        )
    with pytest.raises(trophies.TrophyError, match='exceeds limit of 127'):
        trophies.parse_config(
            {'overrides': {'ACH_1': {'name': 'A' * 128}}},
            root=tmp_path,
            default_title='Example',
            default_title_id='EXMP00001',
        )
    with pytest.raises(trophies.TrophyError, match='exceeds limit of 1023'):
        trophies.parse_config(
            {'overrides': {'ACH_1': {'detail': 'B' * 1024}}},
            root=tmp_path,
            default_title='Example',
            default_title_id='EXMP00001',
        )
    with pytest.raises(trophies.TrophyError, match='unsupported language'):
        trophies.parse_config(
            {'languages': ['klingon']}, root=tmp_path, default_title='Example', default_title_id='EXMP00001'
        )
    with pytest.raises(trophies.TrophyError, match=r'\[trophies\.platinum\]'):
        trophies.parse_config(
            {'overrides': {'ACH_1': {'grade': 'P'}}},
            root=tmp_path,
            default_title='Example',
            default_title_id='EXMP00001',
        )


def test_downgrade_build_sets_and_clears_np_trophy_fields():
    from vitakit import assets

    rendered = assets.render(
        assets.path('unity/DowngradeBuild.cs').read_text(encoding='utf-8'),
        assets.Names('Demo', 'Recovered.Demo'),
    )
    assert 'PlayerSettings.PSVita.npCommunicationsID = npCommId;' in rendered
    assert 'PlayerSettings.PSVita.npCommsSig = ZeroHexBytes(160);' in rendered
    assert 'PlayerSettings.PSVita.npCommsPassphrase = ZeroHexBytes(128);' in rendered
    assert 'PlayerSettings.PSVita.npTrophyPackPath = trophyPack ?? "";' in rendered
    for field in ('npCommunicationsID', 'npCommsSig', 'npCommsPassphrase', 'npTrophyPackPath'):
        assert f'PlayerSettings.PSVita.{field} = "";' in rendered


# ---------------------------------------------------------------- grade fitting across counts 1..128


@pytest.mark.parametrize('count', range(1, 128))
def test_grade_fitting_large_policy_counts_1_to_127(count):
    # Note: large policy adds Platinum (id 0), so 1..127 unlockable achievements -> 2..128 total trophies.
    items = [(f'ACH_{i:03d}', round(100.0 * i / (count + 1), 3), None) for i in range(1, count + 1)]
    fit = trophies.fit_grades(items, 'large')
    assert len(fit.grades) == count
    assert sum(trophies.GRADE_POINTS[g] for g in fit.grades) == fit.points
    assert sum(fit.counts) == count

    # Deterministic across repeated calls.
    assert trophies.fit_grades(items, 'large') == fit

    if 11 <= count <= 65:
        assert fit.feasible, f'count={count} should be feasible for large: {fit}'
        assert 950 <= fit.points <= 1050
        assert fit.counts[0] >= 1  # at least one Gold required by Sony
        assert fit.message is None
    else:
        assert not fit.feasible
        assert fit.message is not None
        if count <= 3:
            assert 'freemium' in fit.message
        elif count <= 10:
            assert 'small' in fit.message
        else:
            assert 'exclude' in fit.message

    # Rarity monotonicity: every Gold is rarer than (or equal to) every Silver, which is rarer than every Bronze.
    gold_pcts = [items[i][1] for i, g in enumerate(fit.grades) if g == 'G']
    silver_pcts = [items[i][1] for i, g in enumerate(fit.grades) if g == 'S']
    bronze_pcts = [items[i][1] for i, g in enumerate(fit.grades) if g == 'B']
    if gold_pcts and silver_pcts:
        assert max(gold_pcts) <= min(silver_pcts)
    if silver_pcts and bronze_pcts:
        assert max(silver_pcts) <= min(bronze_pcts)
    if gold_pcts and bronze_pcts:
        assert max(gold_pcts) <= min(bronze_pcts)


@pytest.mark.parametrize('count', range(1, 129))
def test_grade_fitting_small_and_freemium_counts_1_to_128(count):
    items = [(f'ACH_{i:03d}', round(100.0 * i / (count + 1), 3), None) for i in range(1, count + 1)]

    small = trophies.fit_grades(items, 'small')
    assert len(small.grades) == count
    assert sum(trophies.GRADE_POINTS[g] for g in small.grades) == small.points
    if 4 <= count <= 21:
        assert small.feasible
        assert 285 <= small.points <= 315
        assert small.message is None
    else:
        assert not small.feasible
        assert small.message is not None
        if count <= 3:
            assert 'freemium' in small.message
        else:
            assert 'large' in small.message or 'exclude' in small.message

    freemium = trophies.fit_grades(items, 'freemium')
    assert len(freemium.grades) == count
    assert sum(trophies.GRADE_POINTS[g] for g in freemium.grades) == freemium.points
    if 1 <= count <= 21:
        assert freemium.feasible
        assert 15 <= freemium.points <= 315
        assert freemium.message is None
    else:
        assert not freemium.feasible
        assert freemium.message is not None


def test_grade_fitting_respects_overrides():
    items = [
        ('COMMON', 95.0, 'G'),  # forced Gold despite being common
        ('RARE_1', 2.0, None),
        ('RARE_2', 5.0, None),
        ('MID', 40.0, None),
    ]
    fit = trophies.fit_grades(items, 'small')
    assert fit.feasible
    assert fit.grades[0] == 'G'
    assert 285 <= fit.points <= 315
    # With 1 forced Gold + 3 remaining for small (285..315), rarest two become Gold and MID becomes Bronze or Silver.
    assert fit.grades[1] == 'G'
    assert fit.grades[2] == 'G'
    assert fit.grades[3] in ('B', 'S')


# ---------------------------------------------------------------- Steam fetch, cache, legacy HTML, API key, languages


def test_steam_ssr_fetch_cache_reproducibility_and_offline_reuse(tmp_path):
    appid = '123456'
    fixtures = _fixture_achievements(12)
    calls: list[tuple[str, dict[str, str]]] = []
    http_get = _make_mock_http(appid, fixtures, fail_primary_cdn=True, calls=calls)
    cdir = tmp_path / 'cache'

    # First fetch hits Steam Community SSR, global percentages API, and icons (testing CDN fallback).
    cache = trophy_steam.fetch(cdir, steam_app_id=appid, http_get=http_get)
    assert len(cache.achievements) == 12
    assert cache.achievements[0].api_name == 'ACH_01'
    assert cache.achievements[0].name == 'Milestone & <1>'
    assert cache.achievements[11].hidden is True
    assert cache.achievements[11].description == 'Line 1\nComplete milestone 12.'
    assert all(a.icon_sha256 for a in cache.achievements)
    assert (cdir / 'manifest.json').is_file()
    assert (cdir / 'stamp.txt').read_text(encoding='utf-8').strip() == cache.cache_sha256
    assert any(h.get('Cookie') == 'Steam_Language=english' for u, h in calls if '/stats/' in u)

    # Second fetch reuses cache with ZERO network calls.
    def fail_if_called(url, headers):
        raise AssertionError(f'Cache miss! Unexpected network call to {url}')

    cached = trophy_steam.fetch(cdir, steam_app_id=appid, http_get=fail_if_called)
    assert cached == cache

    # Tampering with a cached icon invalidates cache so load_cache returns None.
    first_icon = cdir / cache.achievements[0].icon_file
    first_icon.write_bytes(b'corrupted')
    assert trophy_steam.load_cache(cdir, steam_app_id=appid) is None


def test_steam_legacy_html_and_display_name_mapping(make_port, tmp_path):
    appid = '123450'
    fixtures = [
        {'api_name': None, 'name': 'First Victory', 'description': 'Win once.', 'percent': 80.0, 'icon_file': 'a.jpg'},
        {
            'api_name': None,
            'name': 'Sharpshooter',
            'description': 'Hit 10 targets.',
            'percent': 40.0,
            'icon_file': 'b.jpg',
        },
        {'api_name': None, 'name': 'Speedrunner', 'description': 'Finish fast.', 'percent': 10.0, 'icon_file': 'c.jpg'},
        {
            'api_name': None,
            'name': 'Untouchable',
            'description': 'Take no damage.',
            'percent': 2.0,
            'icon_file': 'd.jpg',
        },
    ]
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\n'
        '[trophies.overrides.GAME_FIRST]\nsteam_name = "First Victory"\n'
        '[trophies.overrides.Sharpshooter]\nkey = "GAME_SHARP"\n',
        root=tmp_path / 'port',
    )
    p = port.load(root)
    http_get = _make_mock_http(appid, fixtures, legacy_html=True)
    ts, trp, tsv = trophies.build_port(p, http_get=http_get)
    assert trp.is_file() and tsv.is_file()
    assert [t.key for t in ts.items] == ['GAME_FIRST', 'GAME_SHARP', 'Speedrunner', 'Untouchable']
    assert [t.name for t in ts.items] == ['First Victory', 'Sharpshooter', 'Speedrunner', 'Untouchable']
    assert 285 <= ts.points <= 315


def test_steam_web_api_key_redacted_and_fills_hidden_descriptions(tmp_path):
    appid = '123456'
    fixtures = _fixture_achievements(4)
    calls: list[tuple[str, dict[str, str]]] = []
    http_get = _make_mock_http(appid, fixtures, calls=calls)
    cdir = tmp_path / 'cache'

    secret = 'SUPER_SECRET_STEAM_KEY_999'
    cache = trophy_steam.fetch(cdir, steam_app_id=appid, api_key=secret, http_get=http_get)
    assert any('GetSchemaForGame' in url and secret in url for url, _ in calls)
    # Secret must never be written to manifest.json or stamp.txt.
    manifest_text = (cdir / 'manifest.json').read_text(encoding='utf-8')
    assert secret not in manifest_text
    assert 'STEAM_WEB_API_KEY' in manifest_text
    # Hidden achievement #4 had empty description in GetSchemaForGame and was filled from community SSR.
    assert cache.achievements[3].hidden is True
    assert cache.achievements[3].description == 'Line 1\nComplete milestone 4.'


def test_steam_extra_languages_emit_trop_xx_sfm(make_port, tmp_path):
    appid = '123450'
    en_items = _fixture_achievements(4)
    fr_items = [
        {**item, 'name': f'Jalon {i + 1}', 'description': f'Terminer le jalon {i + 1}.'}
        for i, item in enumerate(en_items)
    ]
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\nlanguage = "english"\nlanguages = ["french"]\n',
        root=tmp_path / 'port',
    )
    p = port.load(root)
    http_get = _make_mock_http(appid, en_items, translations={'french': fr_items})
    _ts, trp, _tsv = trophies.build_port(p, http_get=http_get)

    archive = trophies.unpack_trp(trp.read_bytes())
    assert archive.sha1_ok
    fr_entry = archive.get('TROP_02.SFM')
    assert fr_entry is not None
    fr_xml = fr_entry.data.decode('utf-8')
    assert 'Jalon 1' in fr_xml
    assert 'Terminer le jalon 4.' in fr_xml

    errors, warnings, pub = trophies.verify_trp(trp, use_pubcmd=PUBCMD is not None)
    assert errors == []
    assert warnings == []
    if pub is not None:
        assert pub.ok


# ---------------------------------------------------------------- ID lock stability & exclusions


def test_id_lock_keeps_shipped_ids_stable_when_steam_adds_or_reorders(make_port, tmp_path):
    appid = '123450'
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "large"\n'
        '[trophies.overrides.DLC_SKIP]\nexclude = true\n',
        root=tmp_path / 'port',
    )
    p = port.load(root)

    # First fetch with 11 achievements (+ 1 excluded DLC achievement).
    v1 = [
        *_fixture_achievements(11),
        {'api_name': 'DLC_SKIP', 'name': 'DLC Only', 'description': 'Skip me', 'percent': 5.0, 'icon_file': 'dlc.jpg'},
    ]
    ts1, _trp1, _tsv1 = trophies.build_port(p, http_get=_make_mock_http(appid, v1))
    assert [(t.id, t.key) for t in ts1.items] == [(i, f'ACH_{i:02d}') for i in range(1, 12)]
    lock_path = root / 'trophies.lock'
    assert lock_path.is_file()
    assert 'DLC_SKIP' not in lock_path.read_text(encoding='utf-8')

    # Steam later reorders existing achievements AND inserts a new achievement at index 0.
    v2 = [
        {
            'api_name': 'NEW_ACH',
            'name': 'Brand New',
            'description': 'Added later.',
            'percent': 12.0,
            'icon_file': 'new.jpg',
        },
        *reversed(v1),
    ]
    ts2, _trp2, _tsv2 = trophies.build_port(p, force=True, http_get=_make_mock_http(appid, v2))
    # Existing 1..11 IDs MUST NOT SHIFT; NEW_ACH gets id 12.
    assert [(t.id, t.key) for t in ts2.items] == [
        *((i, f'ACH_{i:02d}') for i in range(1, 12)),
        (12, 'NEW_ACH'),
    ]

    # Attempting to exclude an already-locked achievement raises TrophyError.
    p_bad = port.load(
        make_port(
            '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
            '[trophies]\npolicy = "large"\n'
            '[trophies.overrides.ACH_02]\nexclude = true\n',
            root=root,
        )
    )
    with pytest.raises(trophies.TrophyError, match='cannot exclude already-locked'):
        trophies.resolve(p_bad)


def test_lock_not_mutated_on_validation_error_and_multiline_legacy_whitespace(make_port, tmp_path):
    # 1. Multi-line legacy HTML headings must collapse internal whitespace before reaching trophies.lock.
    legacy_html = (
        '<html><body>'
        '<div class="achieveRow">'
        '<div class="achieveImgHolder"><img src="https://cdn.example/a.jpg"></div>'
        '<div class="achieveTxtHolder">'
        '<div class="achievePercent">50.0%</div>'
        '<div class="achieveTxt"><h3>First\n  \t Victory</h3><h5>Win\n  once.</h5></div>'
        '</div></div></body></html>'
    )
    parsed = trophy_steam.parse_community_html_legacy(legacy_html)
    assert len(parsed) == 1
    assert parsed[0].name == 'First Victory'
    assert parsed[0].description == 'Win once.'

    # 2. A duplicate runtime key error during resolve() must NOT create or mutate trophies.lock.
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\n'
        '[trophies.overrides.ACH_01]\nkey = "SAME_RUNTIME_KEY"\n'
        '[trophies.overrides.ACH_02]\nkey = "SAME_RUNTIME_KEY"\n',
        root=tmp_path / 'port_dup',
    )
    lock_path = root / 'trophies.lock'
    lock_path.write_text('# lock\n0\tACH_01\n', encoding='utf-8')
    before = lock_path.read_bytes()

    p = port.load(root)
    cache = trophy_steam.SteamCache(
        steam_app_id='123450',
        language='english',
        extra_languages=(),
        cache_dir=tmp_path / 'cache',
        achievements=(
            trophy_steam.SteamAchievement('ACH_01', 'One', 'First', False, 50.0, ''),
            trophy_steam.SteamAchievement('ACH_02', 'Two', 'Second', False, 40.0, ''),
        ),
        translations={},
        sources={},
        cache_sha256='0' * 64,
    )
    with pytest.raises(trophies.TrophyError, match='duplicate runtime achievement key'):
        trophies.resolve(p, steam_cache=cache, update_lock=True)
    assert lock_path.read_bytes() == before

    # 3. An invalid lock key (with newline/tab) must raise before touching trophies.lock.
    root2 = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "small"\n',
        root=tmp_path / 'port_bad_key',
    )
    p2 = port.load(root2)
    bad_cache = trophy_steam.SteamCache(
        steam_app_id='123450',
        language='english',
        extra_languages=(),
        cache_dir=tmp_path / 'cache2',
        achievements=(trophy_steam.SteamAchievement('BAD\nKEY', 'Bad', 'Desc', False, 50.0, ''),),
        translations={},
        sources={},
        cache_sha256='0' * 64,
    )
    with pytest.raises(trophies.TrophyError, match='tabs or newlines'):
        trophies.resolve(p2, steam_cache=bad_cache, update_lock=True)
    assert not (root2 / 'trophies.lock').exists()


def test_read_lock_rejects_bad_lines_clearly(tmp_path):
    # Non-UTF-8 file raises TrophyError, not raw UnicodeDecodeError.
    non_utf8 = tmp_path / 'non_utf8.lock'
    non_utf8.write_bytes(b'\xff\xfe\x00\x01')
    with pytest.raises(trophies.TrophyError, match='UTF-8'):
        trophies.read_lock(non_utf8)

    # Vertical tab (\x0b) must be reported as a control character on line 1, not split into a fake line 2.
    vtab = tmp_path / 'vtab.lock'
    vtab.write_text('0\tACH\x0bONE\n', encoding='utf-8')
    with pytest.raises(trophies.TrophyError, match=r':1:.*control character'):
        trophies.read_lock(vtab)

    # Missing tab separator gives a clear message.
    no_tab = tmp_path / 'no_tab.lock'
    no_tab.write_text('0 ACH_01\n', encoding='utf-8')
    with pytest.raises(trophies.TrophyError, match='tab'):
        trophies.read_lock(no_tab)

    # Extra tab column gives a clear message.
    extra_col = tmp_path / 'extra_col.lock'
    extra_col.write_text('0\tACH_01\textra\n', encoding='utf-8')
    with pytest.raises(trophies.TrophyError, match='2 tab-separated columns'):
        trophies.read_lock(extra_col)

    # Whitespace-padded ID is rejected cleanly.
    padded_id = tmp_path / 'padded_id.lock'
    padded_id.write_text(' 0 \tACH_01\n', encoding='utf-8')
    with pytest.raises(trophies.TrophyError, match='invalid integer trophy id'):
        trophies.read_lock(padded_id)


def test_legacy_html_refuses_to_double_api_lock_and_warns_on_display_name_keys(make_port, tmp_path):
    appid = '123450'
    fixtures = _fixture_achievements(4)
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "small"\n',
        root=tmp_path / 'port_api_lock',
    )
    p = port.load(root)
    # Populate lock with API names via SSR.
    ssr_cache = trophy_steam.fetch(
        root / 'work' / 'trophies' / 'cache', steam_app_id=appid, http_get=_make_mock_http(appid, fixtures)
    )
    trophies.resolve(p, steam_cache=ssr_cache, update_lock=True)
    lock_before = (root / 'trophies.lock').read_bytes()

    # Now build a legacy HTML cache (no api_name) for the same achievements.
    legacy_cache = trophy_steam.fetch(
        tmp_path / 'legacy_cache',
        steam_app_id=appid,
        http_get=_make_mock_http(appid, fixtures, legacy_html=True),
    )
    assert all(a.api_name is None for a in legacy_cache.achievements)

    # Without explicit steam_name/key overrides, resolve() must refuse instead of doubling the lock.
    with pytest.raises(trophies.TrophyError, match='legacy'):
        trophies.resolve(p, steam_cache=legacy_cache, update_lock=True)
    assert (root / 'trophies.lock').read_bytes() == lock_before

    # Partial mapping (only 2 of 4 mapped) must also refuse.
    legacy_names = [a.name for a in legacy_cache.achievements]
    p_partial = port.load(
        make_port(
            '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
            '[trophies]\npolicy = "small"\n'
            f'[trophies.overrides.ACH_01]\nsteam_name = "{legacy_names[0]}"\n'
            f'[trophies.overrides."{legacy_names[1]}"]\nkey = "ACH_02"\n',
            root=root,
        )
    )
    with pytest.raises(trophies.TrophyError, match='legacy'):
        trophies.resolve(p_partial, steam_cache=legacy_cache, update_lock=True)
    assert (root / 'trophies.lock').read_bytes() == lock_before

    # Complete explicit mapping via steam_name/key succeeds without doubling or display-name warnings.
    p_mapped = port.load(
        make_port(
            '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
            '[trophies]\npolicy = "small"\n'
            f'[trophies.overrides.ACH_01]\nsteam_name = "{legacy_names[0]}"\n'
            f'[trophies.overrides."{legacy_names[1]}"]\nkey = "ACH_02"\n'
            f'[trophies.overrides.ACH_03]\nsteam_name = "{legacy_names[2]}"\n'
            f'[trophies.overrides."{legacy_names[3]}"]\nkey = "ACH_04"\n',
            root=root,
        )
    )
    ts_mapped, lock_entries, lock_changed = trophies.resolve(p_mapped, steam_cache=legacy_cache, update_lock=True)
    assert not lock_changed
    assert len(lock_entries) == 4
    assert [t.key for t in ts_mapped.items] == ['ACH_01', 'ACH_02', 'ACH_03', 'ACH_04']
    assert not any('display name' in w.lower() for w in ts_mapped.warnings)

    # Fresh legacy port with unmapped display names warns loudly about display names becoming runtime keys.
    root_fresh = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "small"\n',
        root=tmp_path / 'port_fresh_legacy',
    )
    ts_fresh, _l, _c = trophies.resolve(port.load(root_fresh), steam_cache=legacy_cache, update_lock=True)
    assert any('display name' in w.lower() and 'runtime' in w.lower() for w in ts_fresh.warnings)


def test_fetch_keeps_previous_good_cache_over_degraded_legacy_refetch(tmp_path, capsys):
    appid = '123456'
    fixtures = _fixture_achievements(4)
    cdir = tmp_path / 'cache'

    good = trophy_steam.fetch(cdir, steam_app_id=appid, http_get=_make_mock_http(appid, fixtures))
    assert all(a.api_name is not None for a in good.achievements)
    manifest_before = (cdir / 'manifest.json').read_bytes()
    stamp_before = (cdir / 'stamp.txt').read_bytes()

    # Forced refetch now receives degraded legacy HTML (no api_name): keep previous good cache!
    kept = trophy_steam.fetch(
        cdir,
        steam_app_id=appid,
        force=True,
        http_get=_make_mock_http(appid, fixtures, legacy_html=True),
    )
    assert kept == good
    assert (cdir / 'manifest.json').read_bytes() == manifest_before
    assert (cdir / 'stamp.txt').read_bytes() == stamp_before
    assert 'keeping previous' in capsys.readouterr().out.lower()


def test_partial_icon_and_language_cache_retries_online_and_warns_offline(make_port, tmp_path, capsys):
    appid = '123450'
    en_items = _fixture_achievements(4)
    fr_items = [{**item, 'name': f'FR {i + 1}', 'description': f'Desc FR {i + 1}'} for i, item in enumerate(en_items)]
    de_items = [{**item, 'name': f'DE {i + 1}', 'description': f'Desc DE {i + 1}'} for i, item in enumerate(en_items)]
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\nlanguage = "english"\nlanguages = ["french", "german"]\n',
        root=tmp_path / 'port_partial',
    )
    p = port.load(root)
    cdir = trophies.cache_dir(p)
    base_http = _make_mock_http(appid, en_items, translations={'french': fr_items, 'german': de_items})

    # First fetch: fail icon_02.jpg on both CDNs and fail german translation.
    def flaky_http(url: str, headers: dict[str, str]) -> bytes:
        if url.endswith('/icon_02.jpg') or 'l=german' in url:
            raise trophy_steam.SteamFetchError('simulated transient failure')
        return base_http(url, headers)

    partial = trophy_steam.fetch(
        cdir,
        steam_app_id=appid,
        language='english',
        extra_languages=('french', 'german'),
        http_get=flaky_http,
    )
    assert not partial.complete
    assert partial.extra_languages == ('french',)
    manifest = json.loads((cdir / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['complete'] is False
    assert manifest['extra_languages'] == ['french']

    # Strict load_cache rejects partial cache; allow_partial accepts it.
    assert (
        trophy_steam.load_cache(cdir, steam_app_id=appid, language='english', extra_languages=('french', 'german'))
        is None
    )
    loaded_partial = trophy_steam.load_cache(
        cdir,
        steam_app_id=appid,
        language='english',
        extra_languages=('french', 'german'),
        allow_partial=True,
    )
    assert loaded_partial is not None
    assert not loaded_partial.complete

    # --offline build reads the partial cache with a warning.
    capsys.readouterr()
    ts_off, trp_off, _tsv_off = trophies.build_port(p, fetch_steam=False)
    off_out = capsys.readouterr().out
    assert 'partial' in off_out.lower()
    assert trp_off.is_file()
    archive_off = trophies.unpack_trp(trp_off.read_bytes())
    assert archive_off.get('TROP_02.SFM') is not None
    assert archive_off.get('TROP_04.SFM') is None
    assert any('partial' in w.lower() for w in ts_off.warnings)

    # Next online fetch retries missing icon_02.jpg and german, producing a complete cache.
    retry_calls: list[tuple[str, dict[str, str]]] = []
    full_http = _make_mock_http(
        appid, en_items, translations={'french': fr_items, 'german': de_items}, calls=retry_calls
    )
    completed = trophy_steam.fetch(
        cdir,
        steam_app_id=appid,
        language='english',
        extra_languages=('french', 'german'),
        http_get=full_http,
    )
    assert completed.complete
    assert completed.extra_languages == ('french', 'german')
    assert all(a.icon_file and a.icon_sha256 for a in completed.achievements)
    assert any(u.endswith('/icon_02.jpg') for u, _ in retry_calls)
    assert any('l=german' in u for u, _ in retry_calls)

    # Once complete, another online fetch makes zero network calls.
    def fail_if_called(url, headers):
        raise AssertionError(f'Unexpected network call: {url}')

    reused = trophy_steam.fetch(
        cdir,
        steam_app_id=appid,
        language='english',
        extra_languages=('french', 'german'),
        http_get=fail_if_called,
    )
    assert reused == completed


def test_steam_name_override_preserves_locked_api_key_runtime_key_and_translations(make_port, tmp_path):
    appid = '123450'
    en_items = _fixture_achievements(4)
    fr_items = [
        {**item, 'name': f'Jalon {i + 1}', 'description': f'Desc FR {i + 1}'} for i, item in enumerate(en_items)
    ]
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\nlanguage = "english"\nlanguages = ["french"]\n'
        '[trophies.overrides.GAME_FIRST]\nsteam_name = "Milestone & <1>"\ngrade = "G"\n'
        '[trophies.overrides."Milestone 2"]\ngrade = "G"\n'
        '[trophies.overrides.GAME_THREE]\nsteam_name = "Milestone 3"\nkey = "EXPLICIT_THREE"\n',
        root=tmp_path / 'port_steam_name',
    )
    # Pre-existing API-keyed lock.
    (root / 'trophies.lock').write_text(
        '0\tACH_01\n1\tACH_02\n2\tACH_03\n3\tACH_04\n',
        encoding='utf-8',
    )
    p = port.load(root)
    cache = trophy_steam.fetch(
        trophies.cache_dir(p),
        steam_app_id=appid,
        language='english',
        extra_languages=('french',),
        http_get=_make_mock_http(appid, en_items, translations={'french': fr_items}),
    )
    ts, lock_entries, lock_changed = trophies.resolve(p, steam_cache=cache, update_lock=True)
    # Existing API-keyed lock entries must be preserved without doubling.
    assert not lock_changed
    assert lock_entries == [(0, 'ACH_01'), (1, 'ACH_02'), (2, 'ACH_03'), (3, 'ACH_04')]
    # Overrides matched via steam_name or display name must still apply their grade.
    assert ts.items[0].grade == 'G'
    assert ts.items[1].grade == 'G'
    # Runtime key precedence: explicit key > steam_name table key > Steam api_name > lock key.
    assert [t.key for t in ts.items] == ['GAME_FIRST', 'ACH_02', 'EXPLICIT_THREE', 'ACH_04']
    # Translations must be found via ach.api_name / ach.identifier / ach.name despite renamed keys.
    assert '02' in ts.localized
    loc_names = [name for _tid, name, _desc in ts.localized['02'][2]]
    assert loc_names == ['Jalon 1', 'Jalon 2', 'Jalon 3', 'Jalon 4']

    # Legacy HTML with steam_name override must also resolve translations keyed by display name.
    legacy_en = [
        {
            'api_name': None,
            'name': f'Stage {i}',
            'description': f'Clear {i}',
            'percent': 25.0 * i,
            'icon_file': f'i{i}.jpg',
        }
        for i in range(1, 5)
    ]
    legacy_fr = [
        {**item, 'name': f'Etape {i}', 'description': f'Finir {i}'} for i, item in enumerate(legacy_en, start=1)
    ]
    root_leg = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\nlanguage = "english"\nlanguages = ["french"]\n'
        '[trophies.overrides.GAME_STAGE_1]\nsteam_name = "Stage 1"\n',
        root=tmp_path / 'port_legacy_tr',
    )
    p_leg = port.load(root_leg)
    leg_cache = trophy_steam.fetch(
        trophies.cache_dir(p_leg),
        steam_app_id=appid,
        language='english',
        extra_languages=('french',),
        http_get=_make_mock_http(appid, legacy_en, legacy_html=True, translations={'french': legacy_fr}),
    )
    ts_leg, _l, _c = trophies.resolve(p_leg, steam_cache=leg_cache, update_lock=True)
    assert ts_leg.items[0].key == 'GAME_STAGE_1'
    assert ts_leg.localized['02'][2][0][1] == 'Etape 1'


def test_exclude_on_locked_id_rejected_offline_without_cache_or_when_missing_from_steam(make_port, tmp_path):
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\n'
        '[trophies.overrides.ACH_01]\nexclude = true\n',
        root=tmp_path / 'port_excl_offline',
    )
    (root / 'trophies.lock').write_text('0\tACH_01\n1\tACH_02\n', encoding='utf-8')
    p = port.load(root)

    # 1. Offline with no cache at all.
    with pytest.raises(trophies.TrophyError, match='cannot exclude already-locked'):
        trophies.resolve(p, steam_cache=None, allow_cache_read=False)

    # 2. Cache present, but ACH_01 disappeared from Steam.
    cache_without_ach01 = trophy_steam.SteamCache(
        steam_app_id='123450',
        language='english',
        extra_languages=(),
        cache_dir=tmp_path / 'cache',
        achievements=(trophy_steam.SteamAchievement('ACH_02', 'Two', 'Desc', False, 50.0, ''),),
        translations={},
        sources={},
        cache_sha256='0' * 64,
    )
    with pytest.raises(trophies.TrophyError, match='cannot exclude already-locked'):
        trophies.resolve(p, steam_cache=cache_without_ach01, allow_cache_read=False)

    # 3. Override targeting locked id via key = "ACH_01" + exclude = true when offline.
    root2 = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\n'
        '[trophies.overrides.DISPLAY_ONE]\nkey = "ACH_01"\nexclude = true\n',
        root=tmp_path / 'port_excl_key',
    )
    (root2 / 'trophies.lock').write_text('0\tACH_01\n1\tACH_02\n', encoding='utf-8')
    with pytest.raises(trophies.TrophyError, match='cannot exclude already-locked'):
        trophies.resolve(port.load(root2), steam_cache=None, allow_cache_read=False)


def test_steam_web_api_key_quoting_http_exceptions_and_full_redaction(tmp_path, monkeypatch, capsys):
    import http.client
    import urllib.error
    import urllib.parse

    appid = '123456'
    secret = 'sec&ret key=123'
    secret_variants = {
        secret,
        urllib.parse.quote(secret, safe=''),
        urllib.parse.quote(secret),
        urllib.parse.quote_plus(secret),
    }

    def assert_no_secret(text: str):
        for variant in secret_variants:
            assert variant not in text, f'Leaked API key variant {variant!r} in: {text!r}'

    # 1. Key containing & and spaces is URL-quoted and never appears in logs, manifest, or any cache file.
    fixtures = _fixture_achievements(4)
    calls: list[tuple[str, dict[str, str]]] = []
    base_http = _make_mock_http(appid, fixtures, calls=calls)

    def flaky_extra_http(url: str, headers: dict[str, str]) -> bytes:
        if 'l=french' in url:
            raise trophy_steam.SteamFetchError(f'failed fetching {url} with {secret}')
        return base_http(url, headers)

    cdir = tmp_path / 'cache'
    trophy_steam.fetch(
        cdir,
        steam_app_id=appid,
        extra_languages=('french',),
        api_key=secret,
        http_get=flaky_extra_http,
    )
    schema_urls = [u for u, _ in calls if 'GetSchemaForGame' in u]
    assert schema_urls
    parsed_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(schema_urls[0]).query)
    assert parsed_qs.get('key') == [secret]
    assert parsed_qs.get('appid') == [appid]

    # Check logs and every single file in cache_dir.
    assert_no_secret(capsys.readouterr().out)
    for file_path in cdir.rglob('*'):
        if file_path.is_file():
            content = file_path.read_bytes().decode('utf-8', errors='replace')
            assert_no_secret(content)

    # 2. default_http_get catches HTTPException subclasses, never chains HTTPError when key= present, and redacts.
    quoted_key = urllib.parse.quote(secret, safe='')
    secret_url = trophy_steam.SCHEMA_FOR_GAME_URL.format(key=quoted_key, appid=appid, lang='english')
    error_cases = [
        urllib.error.HTTPError(secret_url, 403, f'Forbidden ({secret})', {}, None),
        http.client.IncompleteRead(b'partial'),
        http.client.BadStatusLine(f'BAD {secret}'),
        http.client.InvalidURL(f"bad url '{secret_url}'"),
    ]
    for err in error_cases:
        monkeypatch.setattr(
            trophy_steam.urllib.request, 'urlopen', lambda *_a, _e=err, **_kw: (_ for _ in ()).throw(_e)
        )
        with pytest.raises(trophy_steam.SteamFetchError) as exc_info:
            trophy_steam.default_http_get(secret_url, {})
        exc = exc_info.value
        assert exc.__cause__ is None
        assert exc.__context__ is None
        assert_no_secret(str(exc))
        assert_no_secret(repr(exc))

    # 3. Custom http_get error mentioning key is also redacted by fetch().
    def leaking_http(url: str, headers: dict[str, str]) -> bytes:
        raise trophy_steam.SteamFetchError(f'network error for {url} ({secret})')

    with pytest.raises(trophy_steam.SteamFetchError) as exc_info:
        trophy_steam.fetch(tmp_path / 'cache2', steam_app_id=appid, api_key=secret, http_get=leaking_http)
    assert exc_info.value.__cause__ is None
    assert_no_secret(str(exc_info.value))


def test_icon0_livearea_auto_fetch_binds_port_and_retries_empty_store(make_port, tmp_path, monkeypatch):
    import sys

    red_jpg = _jpeg_bytes((616, 353), (200, 30, 20))
    digest = hashlib.sha256(red_jpg).hexdigest()

    # 1. [livearea] module = "..." run when cwd/VITAKIT_PORT_ROOT has no port.toml AND store/ already exists empty.
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[livearea]\nmodule = "test_icon0_livearea_mod"\n'
        '[trophies]\npolicy = "small"\n',
        root=tmp_path / 'other_port',
    )
    mod_dir = root / 'tools' / 'downgrade'
    mod_dir.mkdir(parents=True)
    (mod_dir / 'test_icon0_livearea_mod.py').write_text(
        f'SOURCES = {{"capsule.jpg": ("https://cdn.example/capsule.jpg", "{digest}")}}\n',
        encoding='utf-8',
    )
    empty_store = root / 'work' / 'livearea' / 'store'
    empty_store.mkdir(parents=True)

    p = port.load(root)
    elsewhere = tmp_path / 'elsewhere_no_port'
    elsewhere.mkdir()
    monkeypatch.setenv('VITAKIT_PORT_ROOT', str(elsewhere))
    monkeypatch.setattr(port, '_port', None)
    monkeypatch.delitem(sys.modules, 'test_icon0_livearea_mod', raising=False)

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return red_jpg

    fetched_urls: list[str] = []

    def fake_urlopen(req, timeout=30):
        fetched_urls.append(req.full_url)
        return _FakeResp()

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    try:
        img, src = trophy_icons.compose_icon0(p, title='Example', allow_fetch_livearea=True)
    finally:
        sys.modules.pop('test_icon0_livearea_mod', None)

    assert src == empty_store / 'capsule.jpg'
    assert fetched_urls == ['https://cdn.example/capsule.jpg']
    assert img.size == (320, 176)
    r, g, b, _a = img.getpixel((160, 88))
    assert r > 150 and g < 70 and b < 50

    # 2. [livearea.sources] table mode also retries when store/ exists but is empty.
    root2 = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        f'[livearea.sources]\n"capsule.jpg" = ["capsule_616x353.jpg", "{digest}"]\n'
        '[trophies]\npolicy = "small"\n',
        root=tmp_path / 'table_port',
    )
    empty_store2 = root2 / 'work' / 'livearea' / 'store'
    empty_store2.mkdir(parents=True)
    fetched_urls.clear()
    _img2, src2 = trophy_icons.compose_icon0(port.load(root2), title='Example', allow_fetch_livearea=True)
    assert src2 == empty_store2 / 'capsule.jpg'
    assert len(fetched_urls) == 1


def test_json_shape_guards_empty_achievements_corrupt_cache_and_icon_crop(tmp_path):
    # 1. Malformed JSON shapes must raise SteamFetchError, never AttributeError/TypeError.
    def _wrap_ssr(payload: object) -> str:
        return f'<script type="application/json" id="valve-ssr-data">{json.dumps(payload)}</script>'

    bad_ssr_payloads = [
        [],
        'not-an-object',
        {'renderContext': []},
        {'renderContext': {'queryData': '[]'}},
        {'renderContext': {'queryData': 123}},
        {'renderContext': {'queryData': {'queries': 'not-a-list'}}},
        {'renderContext': {'queryData': {'queries': [{'queryKey': ['achievements', 1, 'schema_v2'], 'state': 'bad'}]}}},
        {
            'renderContext': {
                'queryData': {
                    'queries': [
                        {'queryKey': ['achievements', 1, 'schema_v2'], 'state': {'data': {'groups': 'not-a-list'}}}
                    ]
                }
            }
        },
        {
            'renderContext': {
                'queryData': {
                    'queries': [
                        {
                            'queryKey': ['achievements', 1, 'schema_v2'],
                            'state': {'data': {'groups': [{'achievements': 'not-a-list'}]}},
                        }
                    ]
                }
            }
        },
    ]
    for payload in bad_ssr_payloads:
        with pytest.raises(trophy_steam.SteamFetchError):
            trophy_steam.parse_community_ssr(_wrap_ssr(payload), '123456')

    for bad_pct in (
        b'[]',
        b'null',
        b'{"achievementpercentages": []}',
        b'{"achievementpercentages": {"achievements": 5}}',
    ):
        with pytest.raises(trophy_steam.SteamFetchError):
            trophy_steam.parse_global_percentages(bad_pct)

    for bad_schema in (
        b'[]',
        b'{"game": []}',
        b'{"game": {"availableGameStats": []}}',
        b'{"game": {"availableGameStats": {"achievements": []}}}',
        b'{"game": {"availableGameStats": {"achievements": [{"name": "A", "hidden": "bogus"}]}}}',
    ):
        with pytest.raises(trophy_steam.SteamFetchError):
            trophy_steam.parse_schema_for_game(bad_schema)

    # 2. Empty achievement list from SSR is an error, not a valid cache.
    empty_ssr = _make_ssr_html('123456', [])
    with pytest.raises(trophy_steam.SteamFetchError):
        trophy_steam.parse_community_page(empty_ssr.decode('utf-8'), '123456')

    empty_cdir = tmp_path / 'empty_cache'
    with pytest.raises(trophy_steam.SteamFetchError):
        trophy_steam.fetch(
            empty_cdir,
            steam_app_id='123456',
            http_get=lambda _u, _h: empty_ssr,
        )
    assert not (empty_cdir / 'manifest.json').exists()

    # Even a signed manifest on disk with empty achievements must be rejected by load_cache.
    empty_cdir.mkdir(parents=True, exist_ok=True)
    empty_sha = trophy_steam._compute_cache_sha256('123456', 'english', (), {}, [], {}, complete=True)
    (empty_cdir / 'manifest.json').write_text(
        json.dumps(
            {
                'schema_version': trophy_steam.CACHE_SCHEMA_VERSION,
                'steam_app_id': '123456',
                'language': 'english',
                'extra_languages': [],
                'complete': True,
                'sources': {},
                'achievements': [],
                'translations': {},
                'cache_sha256': empty_sha,
            }
        ),
        encoding='utf-8',
    )
    (empty_cdir / 'stamp.txt').write_text(empty_sha + '\n', encoding='utf-8')
    assert trophy_steam.load_cache(empty_cdir, steam_app_id='123456', allow_partial=True) is None

    # 3. Non-UTF-8 or corrupt manifest/stamp returns None from load_cache.
    corrupt_dir = tmp_path / 'corrupt_cache'
    corrupt_dir.mkdir()
    (corrupt_dir / 'manifest.json').write_bytes(b'\xff\xfe\x00')
    (corrupt_dir / 'stamp.txt').write_text('abc\n', encoding='utf-8')
    assert trophy_steam.load_cache(corrupt_dir, steam_app_id='123456', allow_partial=True) is None

    # Valid manifest but non-UTF-8 stamp.
    valid_ach = [
        {
            'api_name': 'A1',
            'name': 'One',
            'description': 'Desc',
            'hidden': False,
            'percent': 50.0,
            'icon_url': '',
            'icon_file': None,
            'icon_sha256': None,
        }
    ]
    valid_sha = trophy_steam._compute_cache_sha256('123456', 'english', (), {}, valid_ach, {}, complete=True)
    (corrupt_dir / 'manifest.json').write_text(
        json.dumps(
            {
                'schema_version': trophy_steam.CACHE_SCHEMA_VERSION,
                'steam_app_id': '123456',
                'language': 'english',
                'extra_languages': [],
                'complete': True,
                'sources': {},
                'achievements': valid_ach,
                'translations': {},
                'cache_sha256': valid_sha,
            }
        ),
        encoding='utf-8',
    )
    (corrupt_dir / 'stamp.txt').write_bytes(b'\xff\xfe\x00')
    assert trophy_steam.load_cache(corrupt_dir, steam_app_id='123456', allow_partial=True) is None

    # Corrupt field types inside a hash-matching manifest return None instead of crashing.
    bad_ach = [{'api_name': 'A1', 'name': 'One', 'percent': 'not-a-float', 'icon_file': 123}]
    bad_tr = {'french': {'A1': 999}}
    bad_sha = trophy_steam._compute_cache_sha256('123456', 'english', (), {}, bad_ach, bad_tr, complete=True)
    (corrupt_dir / 'manifest.json').write_text(
        json.dumps(
            {
                'schema_version': trophy_steam.CACHE_SCHEMA_VERSION,
                'steam_app_id': '123456',
                'language': 'english',
                'extra_languages': [],
                'complete': True,
                'sources': {},
                'achievements': bad_ach,
                'translations': bad_tr,
                'cache_sha256': bad_sha,
            }
        ),
        encoding='utf-8',
    )
    (corrupt_dir / 'stamp.txt').write_text(bad_sha + '\n', encoding='utf-8')
    assert trophy_steam.load_cache(corrupt_dir, steam_app_id='123456', allow_partial=True) is None

    # 4. icon_crop validation enforces 0 <= left < right and 0 <= top < bottom.
    for bad_crop in (
        [-1, 0, 10, 10],
        [0, -1, 10, 10],
        [10, 0, 10, 10],
        [20, 0, 10, 10],
        [0, 10, 10, 10],
        [0, 20, 10, 10],
    ):
        with pytest.raises(trophies.TrophyError, match='icon_crop'):
            trophies.parse_config(
                {'policy': 'small', 'icon_crop': bad_crop},
                root=tmp_path,
                default_title='Example',
                default_title_id='EXMP00001',
            )
    ok_cfg = trophies.parse_config(
        {'policy': 'small', 'icon_crop': [10, 20, 300, 200]},
        root=tmp_path,
        default_title='Example',
        default_title_id='EXMP00001',
    )
    assert ok_cfg.icon_crop == (10, 20, 300, 200)


def test_legacy_html_parser_achieve_percent_nesting_and_duplicate_name_error(make_port, tmp_path):
    # Varying div nesting + percentages in title/description/style must read percent from achievePercent only
    # and never swallow subsequent rows.
    html = (
        '<html><body>'
        '<div class="achieveRow">'
        '  <div class="achieveImgHolder"><img src="https://cdn.example/1.jpg"></div>'
        '  <div class="achieveTxtHolder">'
        '    <div class="achieveFill"><div class="achieveBar" style="width: 75%"></div></div>'
        '    <div class="achieveTxt"><h3>100% Complete</h3><h5>Reach 50% health.</h5></div>'
        '    <div class="achievePercent">12.5%</div>'
        '  </div>'
        '</div>'
        '<div class="achieveRow">'
        '  <img src="https://cdn.example/2.jpg">'
        '  <h3>No Percent Row</h3><h5>Win 99% of battles.</h5>'
        '</div>'
        '<div class="achieveRow extraClass">'
        '  <div class="achieveImgHolder"><img src="https://cdn.example/3.jpg"></div>'
        '  <div class="achieveTxtHolder">'
        '    <div class="achievePercent">3.4%</div>'
        '    <div class="achieveTxt"><h3>One &amp; &lt;Two&gt;</h3><h5>Line 1\n  Line 2</h5></div>'
        '  </div>'
        '</div>'
        '</body></html>'
    )
    items = trophy_steam.parse_community_html_legacy(html)
    assert len(items) == 3
    assert (items[0].name, items[0].description, items[0].percent, items[0].icon_url) == (
        '100% Complete',
        'Reach 50% health.',
        12.5,
        'https://cdn.example/1.jpg',
    )
    assert (items[1].name, items[1].description, items[1].percent, items[1].icon_url) == (
        'No Percent Row',
        'Win 99% of battles.',
        None,
        'https://cdn.example/2.jpg',
    )
    assert (items[2].name, items[2].description, items[2].percent, items[2].icon_url) == (
        'One & <Two>',
        'Line 1 Line 2',
        3.4,
        'https://cdn.example/3.jpg',
    )

    # Duplicate display names in legacy HTML must tell the user it needs SSR data or STEAM_WEB_API_KEY.
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "small"\n',
        root=tmp_path / 'port_dup_legacy',
    )
    dup_cache = trophy_steam.SteamCache(
        steam_app_id='123450',
        language='english',
        extra_languages=(),
        cache_dir=tmp_path / 'dup_cache',
        achievements=(
            trophy_steam.SteamAchievement(None, 'Secret', 'First secret', False, 10.0, ''),
            trophy_steam.SteamAchievement(None, 'Secret', 'Second secret', False, 5.0, ''),
        ),
        translations={},
        sources={},
        cache_sha256='0' * 64,
    )
    with pytest.raises(trophies.TrophyError, match=r'SSR.*STEAM_WEB_API_KEY'):
        trophies.resolve(port.load(root), steam_cache=dup_cache, update_lock=False)


def test_non_finite_and_out_of_range_percentages_filtered_and_deterministic(tmp_path):
    # 1. parse_global_percentages filters non-finite and out-of-range values.
    raw_pct = json.dumps(
        {
            'achievementpercentages': {
                'achievements': [
                    {'name': 'OK_LOW', 'percent': '0.0'},
                    {'name': 'OK_MID', 'percent': '42.5'},
                    {'name': 'OK_HIGH', 'percent': '100'},
                    {'name': 'BAD_NAN', 'percent': 'NaN'},
                    {'name': 'BAD_INF', 'percent': 'Infinity'},
                    {'name': 'BAD_NINF', 'percent': '-Infinity'},
                    {'name': 'BAD_NEG', 'percent': '-1.0'},
                    {'name': 'BAD_OVER', 'percent': '100.5'},
                ]
            }
        }
    ).encode('utf-8')
    assert trophy_steam.parse_global_percentages(raw_pct) == {'OK_LOW': 0.0, 'OK_MID': 42.5, 'OK_HIGH': 100.0}

    # 2. parse_community_ssr filters non-finite and out-of-range percentages.
    ssr_html = _make_ssr_html(
        '123456',
        [
            {'api_name': 'A1', 'name': 'One', 'description': 'd', 'percent': 'NaN', 'icon_file': '1.jpg'},
            {'api_name': 'A2', 'name': 'Two', 'description': 'd', 'percent': '-5.0', 'icon_file': '2.jpg'},
            {'api_name': 'A3', 'name': 'Three', 'description': 'd', 'percent': '120.0', 'icon_file': '3.jpg'},
            {'api_name': 'A4', 'name': 'Four', 'description': 'd', 'percent': 12.5, 'icon_file': '4.jpg'},
        ],
    ).decode('utf-8')
    ssr_items = trophy_steam.parse_community_ssr(ssr_html, '123456')
    assert ssr_items is not None
    assert [a.percent for a in ssr_items] == [None, None, None, 12.5]

    # 3. parse_community_html_legacy ignores out-of-range percentages (> 100%).
    leg_html = (
        '<div class="achieveRow"><div class="achievePercent">150.0%</div><h3>Over</h3><h5>d</h5></div>'
        '<div class="achieveRow"><div class="achievePercent">15.5%</div><h3>Valid</h3><h5>d</h5></div>'
    )
    leg_items = trophy_steam.parse_community_html_legacy(leg_html)
    assert [a.percent for a in leg_items] == [None, 15.5]

    # 3b. load_cache rejects a manifest containing out-of-range or non-finite percent.
    bad_dir = tmp_path / 'bad_pct_cache'
    bad_dir.mkdir()
    bad_ach = [
        {
            'api_name': 'A1',
            'name': 'One',
            'description': 'd',
            'hidden': False,
            'percent': 150.0,
            'icon_url': '',
            'icon_file': None,
            'icon_sha256': None,
        }
    ]
    bad_sha = trophy_steam._compute_cache_sha256('123456', 'english', (), {}, bad_ach, {}, complete=True)
    (bad_dir / 'manifest.json').write_text(
        json.dumps(
            {
                'schema_version': trophy_steam.CACHE_SCHEMA_VERSION,
                'steam_app_id': '123456',
                'language': 'english',
                'extra_languages': [],
                'complete': True,
                'sources': {},
                'achievements': bad_ach,
                'translations': {},
                'cache_sha256': bad_sha,
            }
        ),
        encoding='utf-8',
    )
    (bad_dir / 'stamp.txt').write_text(bad_sha + '\n', encoding='utf-8')
    assert trophy_steam.load_cache(bad_dir, steam_app_id='123456', allow_partial=True) is None

    # 4. fit_grades treats NaN, +inf, -inf as 100.0 so -inf never steals Gold and order never matters.
    base_items = [
        ('RARE_1', 5.0, None),
        ('RARE_2', 10.0, None),
        ('NONFIN_NAN', float('nan'), None),
        ('NONFIN_NINF', float('-inf'), None),
        ('NONFIN_INF', float('inf'), None),
    ]
    ref_items = [
        ('RARE_1', 5.0, None),
        ('RARE_2', 10.0, None),
        ('NONFIN_NAN', 100.0, None),
        ('NONFIN_NINF', 100.0, None),
        ('NONFIN_INF', 100.0, None),
    ]
    fit_base = trophies.fit_grades(base_items, 'small')
    fit_ref = trophies.fit_grades(ref_items, 'small')
    assert fit_base == fit_ref
    # Reverse input order and confirm the grade assigned to each key is identical.
    fit_rev = trophies.fit_grades(list(reversed(base_items)), 'small')
    grade_by_key_fwd = {k: g for (k, _, _), g in zip(base_items, fit_base.grades, strict=True)}
    grade_by_key_rev = {k: g for (k, _, _), g in zip(reversed(base_items), fit_rev.grades, strict=True)}
    assert grade_by_key_fwd == grade_by_key_rev
    # RARE_1 and RARE_2 must be at least as high as any non-finite entry.
    rank = {'B': 0, 'S': 1, 'G': 2}
    assert rank[grade_by_key_fwd['RARE_1']] >= rank[grade_by_key_fwd['NONFIN_NINF']]
    assert rank[grade_by_key_fwd['RARE_2']] >= rank[grade_by_key_fwd['NONFIN_NAN']]


def test_fit_grades_large_in_budget_but_no_gold_specific_diagnostic(make_port, tmp_path):
    # 33 Silver overrides = 990 pts (inside 950-1050), but 0 Gold trophies.
    items = [(f'ACH_{i:02d}', float(i), 'S') for i in range(1, 34)]
    fit = trophies.fit_grades(items, 'large')
    assert not fit.feasible
    assert fit.points == 990
    assert fit.counts == (0, 33, 0)
    assert fit.message is not None
    assert 'gold' in fit.message.lower()
    assert 'cannot meet' not in fit.message.lower()

    # TrophySet.warnings should not duplicate the Gold warning.
    overrides_toml = ''.join(f'ACH_{i:02d} = {{ grade = "S" }}\n' for i in range(1, 34))
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "large"\n[trophies.overrides]\n' + overrides_toml,
        root=tmp_path / 'port_no_gold',
    )
    cache = trophy_steam.SteamCache(
        steam_app_id='123450',
        language='english',
        extra_languages=(),
        cache_dir=tmp_path / 'cache',
        achievements=tuple(
            trophy_steam.SteamAchievement(f'ACH_{i:02d}', f'T{i}', f'D{i}', False, float(i), '') for i in range(1, 34)
        ),
        translations={},
        sources={},
        cache_sha256='0' * 64,
    )
    ts, _lock, _changed = trophies.resolve(port.load(root), steam_cache=cache)
    gold_warnings = [w for w in ts.warnings if 'gold' in w.lower()]
    assert len(gold_warnings) == 1


def test_build_stamp_skips_icon_reencode_and_atomic_write_if_changed(make_port, tmp_path, monkeypatch):
    appid = '123450'
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "small"\n',
        root=tmp_path / 'port_stamp',
    )
    p = port.load(root)
    http_get = _make_mock_http(appid, _fixture_achievements(4))
    ts1, trp1, map1 = trophies.build_port(p, http_get=http_get)
    assert trp1.is_file() and map1.is_file()

    # Second build with unchanged inputs must NOT re-encode resolved/ PNGs.
    monkeypatch.setattr(
        trophy_icons,
        'encode_png',
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('encode_png called on up-to-date build')),
    )
    monkeypatch.setattr(
        trophy_icons,
        'convert_icon_image',
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('convert_icon_image called on up-to-date build')),
    )
    ts2, trp2, map2 = trophies.build_port(p, http_get=http_get)
    assert (trp2, map2) == (trp1, map1)
    assert len(ts2.all_trophies) == len(ts1.all_trophies)

    # _write_if_changed uses atomic .part + replace.
    replaced: list[tuple[Path, Path]] = []
    orig_replace = Path.replace

    def spy_replace(self, target):
        replaced.append((self, Path(target)))
        return orig_replace(self, target)

    monkeypatch.setattr(Path, 'replace', spy_replace)
    target = tmp_path / 'atomic_out.bin'
    trophies._write_if_changed(target, b'hello')
    assert target.read_bytes() == b'hello'
    assert any(src.name.endswith('.part') and dst == target for src, dst in replaced)
    assert not target.with_name(target.name + '.part').exists()


def test_warnings_for_duplicate_steam_name_missing_icons_and_disappeared_locked_id(make_port, tmp_path, capsys):
    appid = '123450'
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "large"\n'
        'icon = "missing_banner.png"\n'
        'icon_source = "missing_capsule.jpg"\n'
        '[trophies.platinum]\nicon = "missing_plat.png"\n'
        '[trophies.overrides.ACH_01]\nicon = "missing_item.png"\n'
        '[trophies.overrides.ALIAS_A]\nsteam_name = "Milestone 2"\n'
        '[trophies.overrides.ALIAS_B]\nsteam_name = "Milestone 2"\n',
        root=tmp_path / 'port_warns',
    )
    # Lock includes GONE_ACH which is no longer returned by Steam.
    lock_lines = ['1\tGONE_ACH', *(f'{i + 1}\tACH_{i:02d}' for i in range(1, 12))]
    (root / 'trophies.lock').write_text('\n'.join(lock_lines) + '\n', encoding='utf-8')
    p = port.load(root)
    fixtures = _fixture_achievements(11)
    ts, trp, _tsv = trophies.build_port(p, http_get=_make_mock_http(appid, fixtures))
    assert trp.is_file()
    out_log = capsys.readouterr().out
    all_warns = '\n'.join(ts.warnings) + '\n' + out_log

    assert 'duplicate steam_name' in all_warns.lower()
    assert 'missing_banner.png' in all_warns
    assert 'missing_plat.png' in all_warns
    assert 'missing_item.png' in all_warns
    assert 'GONE_ACH' in all_warns

    # Missing explicit icon_source (without explicit icon) also warns.
    root_src = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "small"\nicon_source = "no_such_art.jpg"\n',
        root=tmp_path / 'port_missing_src',
    )
    capsys.readouterr()
    trophies.build_port(port.load(root_src), http_get=_make_mock_http(appid, _fixture_achievements(4)))
    assert 'no_such_art.jpg' in capsys.readouterr().out


# ---------------------------------------------------------------- icons, LiveArea ICON0, offline fallback


def test_icons_upscaling_livearea_icon0_and_offline_fallback(make_port, tmp_path, capsys):
    appid = '123450'
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "large"\n'
        '[trophies.platinum]\nname = "All Done"\ndetail = "Unlock all trophies."\n',
        root=tmp_path / 'port',
    )
    # Place cached LiveArea store art to test automatic ICON0.PNG composition (320x176).
    capsule = root / 'work' / 'livearea' / 'store' / 'capsule.jpg'
    capsule.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (616, 353), (180, 40, 20)).save(capsule, format='JPEG')

    p = port.load(root)
    fixtures = _fixture_achievements(12)
    _ts, trp, _tsv = trophies.build_port(p, http_get=_make_mock_http(appid, fixtures))

    # Resolved icons live under work/trophies/resolved/ only; nothing committed in port root.
    resolved_dir = root / 'work' / 'trophies' / 'resolved'
    assert (resolved_dir / 'ICON0.PNG').is_file()
    assert (resolved_dir / 'TROP000.PNG').is_file()
    assert (resolved_dir / 'TROP012.PNG').is_file()

    # ICON0.PNG came from LiveArea capsule (red-dominant), resized to 320x176 RGBA.
    archive = trophies.unpack_trp(trp.read_bytes())
    with Image.open(io.BytesIO(archive.get('ICON0.PNG').data)) as img:
        assert img.size == (320, 176)
        assert img.mode == 'RGBA'
        r, g, b, _a = img.getpixel((160, 88))
        assert r > 150 and g < 70 and b < 50

    # Steam 64x64 JPGs upscaled to 240x240 RGBA.
    with Image.open(io.BytesIO(archive.get('TROP001.PNG').data)) as img:
        assert img.size == (240, 240)
        assert img.mode == 'RGBA'

    # Now delete cache AND LiveArea store art, and build completely offline (network raises).
    common.remove_tree(root / 'work')

    def offline_error(url, headers):
        raise trophy_steam.SteamFetchError('network disabled')

    ts_off, trp_off, tsv_off = trophies.build_port(p, http_get=offline_error)
    out_log = capsys.readouterr().out
    assert 'falling back to placeholder' in out_log
    assert trp_off.is_file() and tsv_off.is_file()
    assert len(ts_off.all_trophies) == 13
    assert [t.key for t in ts_off.items] == [f'ACH_{i:02d}' for i in range(1, 13)]
    assert ts_off.platinum is not None and ts_off.platinum.name == 'All Done'

    # Offline fallback TRP is structurally valid and passes psp2pubcmd.
    errors, _warnings, pub = trophies.verify_trp(trp_off, use_pubcmd=PUBCMD is not None)
    assert errors == []
    if pub is not None:
        assert pub.ok


def test_generic_placeholder_generator_is_deterministic():
    p1 = trophy_icons.encode_png(trophy_icons.draw_trophy_placeholder('P', 'Platinum', 0))
    p2 = trophy_icons.encode_png(trophy_icons.draw_trophy_placeholder('P', 'Platinum', 0))
    assert p1 == p2
    for grade in ('P', 'G', 'S', 'B'):
        img = trophy_icons.draw_trophy_placeholder(grade, f'Sample {grade}', 1)
        assert img.size == (240, 240) and img.mode == 'RGBA'
    banner = trophy_icons.draw_icon0_placeholder('Example Game')
    assert banner.size == (320, 176) and banner.mode == 'RGBA'


# ---------------------------------------------------------------- TRP v2 byte layout, CLI & Sony psp2pubcmd oracle


def test_trp_v2_byte_layout_sha1_xml_and_determinism(make_port, tmp_path):
    appid = '123450'
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        '[trophies]\npolicy = "large"\ntitle = "Example\\nDeluxe"\ndetail = "Collect all trophies."\n'
        '[trophies.platinum]\nname = "Platinum Example"\ndetail = "Unlock every other trophy."\n',
        root=tmp_path / 'port',
    )
    p = port.load(root)
    ts, trp_path, tsv_path = trophies.build_port(p, http_get=_make_mock_http(appid, _fixture_achievements(12)))
    raw = trp_path.read_bytes()

    # Deterministic across repeated builds.
    assert trophies.build_trp_bytes(ts) == raw

    assert len(raw) % 16 == 0
    magic, version, file_size, count, entry_size, dev_flag, sha1, pad = struct.unpack('>IIQIII20s16s', raw[:64])
    assert (magic, version, file_size, count, entry_size, dev_flag, pad) == (
        0xDCA24D00,
        2,
        len(raw),
        2 + 1 + 13,
        64,
        0,
        bytes(16),
    )
    assert sha1 == hashlib.sha1(raw[:28] + bytes(20) + raw[48:]).digest()

    archive = trophies.unpack_trp(raw)
    assert archive.sha1_ok
    conf_text = archive.get('TROPCONF.SFM').data.decode('utf-8')
    trop_text = archive.get('TROP.SFM').data.decode('utf-8')
    assert conf_text.startswith('<!--Sce-Np-Trophy-Signature: ' + 'x' * 320 + '-->\n')
    assert 'Example&#x0a;Deluxe' in trop_text
    assert 'Milestone &amp; &lt;1&gt;' in trop_text
    conf_root = ET.fromstring(conf_text)
    t_elems = conf_root.findall('trophy')
    assert t_elems[0].attrib == {'id': '000', 'hidden': 'no', 'ttype': 'P', 'pid': '-1'}
    assert t_elems[12].attrib['hidden'] == 'yes'

    # Runtime TSV map
    lines = tsv_path.read_text(encoding='utf-8').splitlines()
    assert lines[0] == 'np_comm_id\tEXMP00001_00'
    assert lines[1] == '1\tACH_01'
    assert lines[-1] == '12\tACH_12'

    # Tampered byte fails SHA-1 check
    tampered = bytearray(raw)
    tampered[-1] ^= 0xFF
    assert not trophies.unpack_trp(bytes(tampered)).sha1_ok


def test_cli_fetch_build_verify_dump(make_port, tmp_path, monkeypatch, capsys):
    appid = '123450'
    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "small"\n',
        root=tmp_path / 'port',
    )
    http_get = _make_mock_http(appid, _fixture_achievements(4))
    monkeypatch.setattr(trophy_steam, 'default_http_get', http_get)

    assert trophies.main(['fetch', '--port', str(root)]) == 0
    assert (root / 'trophies.lock').is_file()
    assert (root / 'work' / 'trophies' / 'cache' / 'manifest.json').is_file()

    # Build offline using the populated cache (network disabled).
    def fail_net(url, headers):
        raise AssertionError(f'Unexpected network call: {url}')

    monkeypatch.setattr(trophy_steam, 'default_http_get', fail_net)
    out = tmp_path / 'out'
    assert trophies.main(['build', '--port', str(root), '--out', str(out)]) == 0
    trp = out / 'TROPHY.TRP'
    tsv = out / 'trophies.tsv'
    assert trp.is_file() and tsv.is_file()
    assert trophies.main(['verify', '--port', str(root)]) == 0
    assert trophies.main(['verify', str(trp), '--no-pubcmd']) == 0

    extracted = tmp_path / 'extracted'
    assert trophies.main(['dump', str(trp), '--extract', str(extracted)]) == 0
    assert (extracted / 'TROPCONF.SFM').is_file()
    assert 'EXMP00001_00' in capsys.readouterr().out


def test_verify_trp_reports_malformed_xml_as_error(tmp_path):
    icon0 = trophy_icons.encode_png(trophy_icons.draw_icon0_placeholder('Ex'))
    bad_trp = tmp_path / 'bad.trp'
    bad_trp.write_bytes(
        trophies.pack_trp(
            [
                ('TROPCONF.SFM', b'<trophyconf><unclosed>'),
                ('TROP.SFM', b'<trophyconf><also-unclosed>'),
                ('ICON0.PNG', icon0),
            ]
        )
    )
    errors, _warnings, _pub = trophies.verify_trp(bad_trp, use_pubcmd=False)
    assert any('TROPCONF.SFM XML parse error' in e for e in errors)
    assert any('TROP.SFM XML parse error' in e for e in errors)


def test_verify_with_pubcmd_nonzero_without_error_lines_is_error(tmp_path, monkeypatch):
    fake_tool = tmp_path / 'psp2pubcmd.exe'
    fake_tool.write_bytes(b'')
    trp_path = tmp_path / 'TROPHY.TRP'
    trp_path.write_bytes(b'')

    monkeypatch.setattr(
        trophies.subprocess,
        'run',
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 2, stdout='fatal crash\n', stderr=''),
    )
    res = trophies.verify_with_pubcmd(trp_path, fake_tool)
    assert not res.ok
    assert res.returncode == 2
    assert any('status 2' in e for e in res.unexpected_errors)
    assert not trophies.PubcmdResult(returncode=1, errors=(), unexpected_errors=(), warnings=(), stdout='').ok


@pytest.mark.skipif(PUBCMD is None, reason='Sony Publishing Tools psp2pubcmd.exe not installed')
@pytest.mark.parametrize(('policy', 'count'), [('small', 4), ('large', 18), ('freemium', 2)])
def test_pubcmd_file_verify_and_trp_extract_from_fixture_data(make_port, tmp_path, policy, count):
    root = make_port(
        f'[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "{policy}"\n',
        root=tmp_path / f'port_{policy}',
    )
    p = port.load(root)
    _ts, trp_path, _tsv = trophies.build_port(p, http_get=_make_mock_http('123450', _fixture_achievements(count)))

    result = trophies.verify_with_pubcmd(trp_path, PUBCMD)
    assert result.ok, f'Unexpected psp2pubcmd errors:\n{result.stdout}'
    assert any(e.rstrip().endswith('Not signed.') for e in result.errors)

    extract_dir = tmp_path / f'pub_extract_{policy}'
    extract_dir.mkdir()
    trx = extract_dir / 'out.trx'
    proc = subprocess.run([str(PUBCMD), 'trp_extract', str(trp_path), str(trx)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert trx.is_file()
    assert (extract_dir / 'ICON0.PNG').is_file()
    assert (extract_dir / 'TROP000.PNG').is_file()
    assert 'EXMP00001_00' in trx.read_text(encoding='utf-8')


@pytest.mark.skipif(not SDK_SAMPLE_TRP.is_file(), reason='PS Vita SDK sample TROPHY.TRP not installed')
def test_unpack_sdk_sample_trp():
    archive = trophies.unpack_trp(SDK_SAMPLE_TRP.read_bytes())
    assert archive.version == 2
    assert archive.sha1_ok
    assert archive.get('TROPCONF.SFM') is not None
    assert archive.get('ICON0.PNG') is not None


# ---------------------------------------------------------------- wiring & byte-identical untouched ports


def _minimal_project(project_dir: Path):
    settings = project_dir / 'ProjectSettings' / 'ProjectSettings.asset'
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n--- !u!129 &1\nPlayerSettings:\n  productName: Example\n',
        encoding='utf-8',
    )
    return project_dir


def test_ports_without_trophies_are_byte_identical(make_port, tmp_path, monkeypatch):
    make_port(
        '[assets]\nprefix = "Example"\ngame_assembly = "Recovered.Example"\n'
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        'app_version = "01.00"\n'
    )
    from vitakit.builder import editor_settings, il2cpp, package

    p = port.current()
    assert not trophies.configured(p)

    monkeypatch.setattr(editor_settings, 'PORT', p)
    monkeypatch.setattr(
        editor_settings,
        'OPTIONS',
        {
            'content_id': 'IV0000-EXMP00001_00-EXAMPLEVITA00000',
            'short_title': None,
            'memory_expansion_mode': '3',
            'app_version': '01.00',
        },
    )
    editor_settings.app_version.cache_clear()
    proj = _minimal_project(tmp_path / 'proj')
    ps = editor_settings.player_settings(proj)
    assert ps['psp2NPCommsID'] == ''
    assert ps['psp2NPTrophyPackPath'] == ''

    appinfo = il2cpp.application_info(proj, 42)
    assert 'g_PSP2TitleNPHasTrophyPack = false;' in appinfo
    assert "{ 'D','C','B','A','5','4','3','2','1' }" in appinfo
    assert b'NP_COMMUNICATION_ID' not in package.param_sfo(ps)

    out = tmp_path / 'build'
    out.mkdir()
    assert trophies.install(out, p) is None
    assert list(out.rglob('*')) == []

    runs = []
    monkeypatch.setattr(pipeline.progress, 'run', lambda *a, **kw: runs.append(a))
    pipeline.Pipeline().native_plugins(out)
    assert runs == []

    unity_exe = tmp_path / 'Unity.exe'
    unity_exe.write_bytes(b'')
    captured = []

    def fake_subprocess_editor(cmd, env=None, check=False):
        captured.append(cmd)
        target = Path(cmd[cmd.index('-buildOutput') + 1])
        (target / 'Media').mkdir(parents=True, exist_ok=True)
        (target / 'example.self').write_bytes(b'')
        (target / 'Media' / 'globalgamemanagers').write_bytes(b'')
        (target / 'Media' / 'boot.config').write_text('vr-enabled=0\n', encoding='utf-8')
        log_file = Path(cmd[cmd.index('-logFile') + 1])
        log_file.write_text('DOWNGRADE_BUILD Succeeded errors=0\n', encoding='utf-8')
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pipeline, 'editor_exe', lambda _v: unity_exe)
    monkeypatch.setattr(pipeline, 'editor_has_open', lambda _p: False)
    monkeypatch.setattr(pipeline, 'reproducible_player_data', lambda *a, **kw: None)
    monkeypatch.setattr(pipeline.subprocess, 'run', fake_subprocess_editor)
    monkeypatch.setattr(pipeline.Pipeline, 'check_paths', lambda *a: None)
    monkeypatch.setattr(pipeline.Pipeline, 'warn_stale_plugins', lambda *a: None)
    monkeypatch.setattr(pipeline.Pipeline, 'build_inputs', lambda *a: {})
    monkeypatch.setattr(pipeline.Pipeline, 'editor_scripts', lambda *a: {})
    monkeypatch.setattr(pipeline.Pipeline, 'save_code_stage', lambda *a: None)
    monkeypatch.setattr(pipeline.Pipeline, 'app_version', lambda *a: '01.00')
    monkeypatch.setattr(common, 'setting', lambda _n: None)

    editor_out = tmp_path / 'editor-build-none'
    pipeline.Pipeline().build(proj, '2018.2.19f1', editor_out, 'vita')
    cmd = captured[-1]
    assert '-vitaNpCommId' not in cmd
    assert '-vitaTrophyPack' not in cmd


def test_builder_and_pipeline_wiring_with_trophies(make_port, tmp_path, monkeypatch):
    root = make_port(
        '[assets]\nprefix = "Example"\ngame_assembly = "Recovered.Example"\n'
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n'
        'app_version = "01.00"\n'
        '[trophies]\npolicy = "small"\n',
        root=tmp_path / 'port',
    )
    monkeypatch.setattr(trophy_steam, 'default_http_get', _make_mock_http('123450', _fixture_achievements(4)))
    from vitakit.builder import editor_settings, il2cpp, package

    p = port.current()
    assert trophies.configured(p)

    # 1. Editor-free builder settings need no network or cache.
    monkeypatch.setattr(editor_settings, 'PORT', p)
    monkeypatch.setattr(
        editor_settings,
        'OPTIONS',
        {
            'content_id': 'IV0000-EXMP00001_00-EXAMPLEVITA00000',
            'short_title': None,
            'memory_expansion_mode': '3',
            'app_version': '01.00',
        },
    )
    editor_settings.app_version.cache_clear()
    proj = _minimal_project(tmp_path / 'proj')
    ps = editor_settings.player_settings(proj)
    assert ps['psp2NPCommsID'] == 'EXMP00001_00'
    assert ps['psp2NPTrophyPackPath'] == 'sce_sys/trophy/EXMP00001_00/TROPHY.TRP'

    appinfo = il2cpp.application_info(proj, 42)
    assert 'g_PSP2TitleNPHasTrophyPack = true;' in appinfo
    assert "{ 'E','X','M','P','0','0','0','0','1' },'\\0',0, 0" in appinfo
    assert b'NP_COMMUNICATION_ID' not in package.param_sfo(ps)

    # 2. trophies.install runs fetch+build and copies TRP + key map.
    out = tmp_path / 'vita-build'
    out.mkdir()
    trp_dst, map_dst = trophies.install(out, p)
    assert trp_dst == out / 'sce_sys' / 'trophy' / 'EXMP00001_00' / 'TROPHY.TRP'
    assert map_dst == out / 'Media' / 'Plugins' / 'trophies.tsv'
    assert trp_dst.is_file() and map_dst.is_file()
    assert (root / 'work' / 'trophies' / 'cache' / 'manifest.json').is_file()
    assert il2cpp.is_code_output('Media/Plugins/trophies.tsv')
    assert il2cpp.data_file_count(out) == 0

    # 3. Pipeline.native_plugins auto-builds trophy plugin when [trophies] exists.
    runs = []

    def fake_run(name, command, log_path, env=None, **kwargs):
        runs.append((name, [str(c) for c in command], env))
        built = root / 'work' / 'native' / 'trophy'
        built.mkdir(parents=True, exist_ok=True)
        for file in ('ExampleTrophy.suprx', 'ExampleTrophy.suprx.b.suprx'):
            (built / file).write_bytes(b'prx')

    monkeypatch.setattr(pipeline.progress, 'run', fake_run)
    pipeline.Pipeline().native_plugins(out)
    assert len(runs) == 1
    assert runs[0][0] == 'Native plugin trophy'

    # 4. Editor build passes -vitaNpCommId and -vitaTrophyPack to Unity (using cached Steam data offline!).
    monkeypatch.setattr(
        trophy_steam,
        'default_http_get',
        lambda url, headers: (_ for _ in ()).throw(AssertionError(f'Unexpected network call: {url}')),
    )
    unity_exe = tmp_path / 'Unity.exe'
    unity_exe.write_bytes(b'')
    captured = []

    def fake_subprocess_editor(cmd, env=None, check=False):
        captured.append(cmd)
        target = Path(cmd[cmd.index('-buildOutput') + 1])
        (target / 'Media').mkdir(parents=True, exist_ok=True)
        (target / 'example.self').write_bytes(b'')
        (target / 'Media' / 'globalgamemanagers').write_bytes(b'')
        (target / 'Media' / 'boot.config').write_text('vr-enabled=0\n', encoding='utf-8')
        log_file = Path(cmd[cmd.index('-logFile') + 1])
        log_file.write_text('DOWNGRADE_BUILD Succeeded errors=0\n', encoding='utf-8')
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pipeline, 'editor_exe', lambda _v: unity_exe)
    monkeypatch.setattr(pipeline, 'editor_has_open', lambda _p: False)
    monkeypatch.setattr(pipeline, 'reproducible_player_data', lambda *a, **kw: None)
    monkeypatch.setattr(pipeline.subprocess, 'run', fake_subprocess_editor)
    monkeypatch.setattr(pipeline.Pipeline, 'check_paths', lambda *a: None)
    monkeypatch.setattr(pipeline.Pipeline, 'warn_stale_plugins', lambda *a: None)
    monkeypatch.setattr(pipeline.Pipeline, 'build_inputs', lambda *a: {})
    monkeypatch.setattr(pipeline.Pipeline, 'editor_scripts', lambda *a: {})
    monkeypatch.setattr(pipeline.Pipeline, 'save_code_stage', lambda *a: None)
    monkeypatch.setattr(pipeline.Pipeline, 'app_version', lambda *a: '01.00')
    monkeypatch.setattr(common, 'setting', lambda _n: None)

    editor_out = tmp_path / 'editor-build'
    pipeline.Pipeline().build(proj, '2018.2.19f1', editor_out, 'vita')
    cmd = captured[-1]
    assert '-vitaNpCommId' in cmd
    assert cmd[cmd.index('-vitaNpCommId') + 1] == 'EXMP00001_00'
    assert '-vitaTrophyPack' in cmd
    assert Path(cmd[cmd.index('-vitaTrophyPack') + 1]).is_file()
    assert (editor_out / 'sce_sys' / 'trophy' / 'EXMP00001_00' / 'TROPHY.TRP').is_file()
    assert (editor_out / 'Media' / 'Plugins' / 'trophies.tsv').is_file()
    assert (editor_out / 'Media' / 'Plugins' / 'ExampleTrophy.suprx').is_file()
    assert (editor_out / 'Media' / 'Plugins' / 'ExampleTrophy.suprx.b.suprx').is_file()

    at = pipeline.VITA_PATCHER_USSE_OFFSET
    player = bytearray(at + 8)
    player[at - 4 : at + 4] = pipeline.VITA_PATCHER_USSE_UNITY.to_bytes(4, 'little') * 2
    (editor_out / 'example.self').write_bytes(player)
    monkeypatch.setattr('vitakit.downgrade.livearea.generate', lambda: tmp_path)
    app_files = dict(pipeline.vita_app_files(editor_out))
    assert 'sce_sys/trophy/EXMP00001_00/TROPHY.TRP' in app_files
    assert 'Media/Plugins/trophies.tsv' in app_files
    assert 'Media/Plugins/ExampleTrophy.suprx' in app_files
    assert 'Media/Plugins/ExampleTrophy.suprx.b.suprx' in app_files


def test_trophies_progress_tracking_cold_warm_and_offline(make_port, tmp_path, monkeypatch, capsys):
    """Cold fetch+build tracks per-icon/pack progress, warm cache skips steps, and offline has no false error."""
    import contextlib

    from vitakit.downgrade import progress

    recorded: list[dict] = []
    real_step = progress.step

    @contextlib.contextmanager
    def spy_step(name, total=None, eta=False, count='items', timed=False):
        entry = {'name': name, 'total': total, 'timed': timed, 'notes': [], 'advances': 0, 'updates': []}
        recorded.append(entry)
        with real_step(name, total=total, eta=eta, count=count, timed=timed) as real:

            class _Proxy:
                def advance(self, n=1):
                    entry['advances'] += n
                    real.advance(n)

                def update(self, completed, total=None):
                    entry['updates'].append((completed, total))
                    real.update(completed, total=total)

                def note(self, text):
                    entry['notes'].append(str(text))
                    real.note(text)

            yield _Proxy()

    monkeypatch.setattr(progress, 'step', spy_step)

    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "small"\n',
        root=tmp_path / 'online',
    )
    p = port.load(root)
    appid = p.game.steam_app_id
    items = _fixture_achievements(4)
    http = _make_mock_http(appid, items)

    # 1. Cold fetch + build: tracks both Steam fetch (4 icons) and TRP packing (ICON0 + 4 icons = 5).
    capsys.readouterr()
    trophies.build_port(p, http_get=http)
    out = capsys.readouterr().out
    assert [e['name'] for e in recorded] == ['Fetching Steam achievements', 'Building the trophy pack']
    fetch_entry, build_entry = recorded
    assert fetch_entry['updates'] == [(0, 4)]
    assert fetch_entry['advances'] == 4
    assert 'ACH_01' in fetch_entry['notes']
    assert build_entry['total'] == 5
    assert build_entry['advances'] == 5
    assert 'ICON0.PNG' in build_entry['notes']
    assert 'TROP000.PNG' in build_entry['notes']
    assert 'TROPHY.TRP' in build_entry['notes']
    assert 'Fetching Steam achievements' in out
    assert 'Building the trophy pack' in out

    # 2. Warm rebuild: both caches hit, so no progress steps open.
    recorded.clear()
    capsys.readouterr()
    trophies.build_port(p, http_get=http)
    assert recorded == []

    # 3. Direct trophy_steam.fetch: opens its own timed step when cold, skips when warm.
    direct_dir = tmp_path / 'direct-cache'
    recorded.clear()
    trophy_steam.fetch(direct_dir, steam_app_id=appid, http_get=http)
    assert [e['name'] for e in recorded] == ['Fetching Steam achievements']
    assert recorded[0]['timed'] is True
    assert recorded[0]['advances'] == 4
    recorded.clear()
    trophy_steam.fetch(direct_dir, steam_app_id=appid, http_get=http)
    assert recorded == []

    # 4. Offline fallback: no red "Failed in:" on stderr and no misleading fetch success line, while TRP pack tracks.
    root2 = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\n[trophies]\npolicy = "small"\n',
        root=tmp_path / 'offline',
    )
    p_off = port.load(root2)
    (p_off.root / 'trophies.lock').write_text('0\tOFF_0\n1\tOFF_1\n2\tOFF_2\n3\tOFF_3\n', encoding='utf-8')
    recorded.clear()
    capsys.readouterr()

    def _fail_http(_url, _headers):
        raise trophy_steam.SteamFetchError('network down')

    trophies.build_port(p_off, http_get=_fail_http)
    captured = capsys.readouterr()
    assert 'Failed in:' not in captured.err
    assert 'Fetching Steam achievements' not in captured.out
    assert 'Building the trophy pack' in captured.out
    assert [e['name'] for e in recorded] == ['Fetching Steam achievements', 'Building the trophy pack']
    assert recorded[1]['total'] == 5
    assert recorded[1]['advances'] == 5
