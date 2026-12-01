"""Tests for PS Vita trophy support: port.toml [trophies] schema, TRP v2 binary packer, CLI,
optional Sony Publishing Tools oracle, and builder/pipeline wiring (including byte-identical output
when [trophies] is absent)."""

import hashlib
import io
import struct
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image

from vitakit import common, port, trophies
from vitakit.downgrade import pipeline

PUBCMD = trophies.find_psp2pubcmd()
SDK_SAMPLE_TRP = Path(
    r'C:\vitasdk\sdk\target\samples\sample_code\network\api_np\np_trophy\sce_sys\trophy\NPXS00032_00\TROPHY.TRP'
)


def _write_icon(path: Path, size=(64, 64), mode='RGB', color=(30, 90, 150)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size, color).save(path, format='PNG')
    return path


def _small_table(root: Path, *, comm_id=None, extra=None):
    """A valid 300-point small-policy trophy set (3G + 1S = 300 pts)."""
    _write_icon(root / 'art' / 'icon0.png', size=(400, 220), mode='RGB')
    items = []
    for i, (grade, hidden) in enumerate([('G', False), ('G', False), ('G', False), ('S', True)]):
        _write_icon(root / 'art' / f't{i}.png', size=(128, 128), mode='RGBA', color=(10 + i * 20, 40, 80, 200))
        items.append(
            {
                'id': i,
                'key': f'ACH_{i}',
                'grade': grade,
                'hidden': hidden,
                'name': f'Trophy {i}',
                'detail': f'Detail for trophy {i}.',
                'icon': f'art/t{i}.png',
            }
        )
    table = {
        'policy': 'small',
        'version': '01.00',
        'title': 'Example',
        'detail': 'Example trophy set.',
        'icon': 'art/icon0.png',
        'items': items,
    }
    if comm_id is not None:
        table['np_comm_id'] = comm_id
    if extra:
        table.update(extra)
    return table


def _large_table(root: Path):
    """A valid 1005-point large-policy trophy set (1P + 11G + 1B = 1005 pts)."""
    _write_icon(root / 'art' / 'icon0.png', size=(320, 176), mode='RGBA', color=(10, 20, 30, 255))
    _write_icon(root / 'art' / 'plat.png', size=(240, 240), mode='RGBA', color=(200, 200, 255, 255))
    items = []
    for i in range(1, 13):
        _write_icon(root / 'art' / f't{i}.png', size=(96, 96), mode='RGB', color=(i * 15, 50, 100))
        items.append(
            {
                'id': i,
                'key': f'ACH_{i:02d}',
                'grade': 'B' if i == 12 else 'gold',
                'hidden': i == 12,
                'name': f'Trophy & <{i}>',
                'detail': f'Line 1\nLine 2 for #{i}.',
                'icon': f'art/t{i}.png',
            }
        )
    return {
        'title': 'Example\nDeluxe',
        'detail': 'Collect all trophies.',
        'icon': 'art/icon0.png',
        'platinum': {
            'name': 'Platinum Example',
            'detail': 'Unlock every other trophy.',
            'icon': 'art/plat.png',
        },
        'items': items,
    }


def _small_toml(root: Path):
    _write_icon(root / 'art' / 'icon0.png')
    for i in range(4):
        _write_icon(root / 'art' / f't{i}.png')
    lines = [
        '[assets]',
        'prefix = "Example"',
        'game_assembly = "Recovered.Example"',
        '[builder]',
        'content_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"',
        '[trophies]',
        'policy = "small"',
        'detail = "Example trophies."',
        'icon = "art/icon0.png"',
    ]
    for i, grade in enumerate(('G', 'G', 'G', 'S')):
        lines += [
            '[[trophies.items]]',
            f'id = {i}',
            f'key = "ACH_{i}"',
            f'grade = "{grade}"',
            f'name = "Trophy {i}"',
            f'detail = "Earn trophy {i}."',
            f'icon = "art/t{i}.png"',
        ]
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------- schema validation


def test_schema_defaults_and_grades(tmp_path):
    table = _large_table(tmp_path)
    ts = trophies.from_table(table, root=tmp_path, default_title='Fallback', default_title_id='EXMP00001')
    assert ts.np_comm_id == 'EXMP00001_00'
    assert ts.policy == 'large'  # inferred from platinum
    assert ts.version == '01.00'
    assert ts.parental_level == 0
    assert ts.platinum is not None and ts.platinum.id == 0 and ts.platinum.grade == 'P'
    assert len(ts.all_trophies) == 13
    assert ts.points == 11 * 90 + 15
    assert ts.warnings == []

    small = trophies.from_table(_small_table(tmp_path), root=tmp_path, default_title_id='EXMP00002')
    assert small.np_comm_id == 'EXMP00002_00'
    assert small.policy == 'small'
    assert small.platinum is None
    assert small.points == 300
    assert small.warnings == []


def test_schema_refuses_retail_and_bad_np_comm_id(tmp_path):
    with pytest.raises(trophies.TrophyError, match='NPWR'):
        trophies.from_table(_small_table(tmp_path, comm_id='NPWR12345_00'), root=tmp_path)
    for bad in ('EXMP00001', 'EXMP00001_0', 'exmp00001_00', 'EXMP00001_AA', 'SHORT_00'):
        with pytest.raises(trophies.TrophyError, match='12 characters'):
            trophies.from_table(_small_table(tmp_path, comm_id=bad), root=tmp_path)
    for octal_bad in ('EXMP00001_08', 'EXMP00001_09'):
        with pytest.raises(trophies.TrophyError, match='octal'):
            trophies.from_table(_small_table(tmp_path, comm_id=octal_bad), root=tmp_path)
    for ok_id in ('EXMP00001_00', 'EXMP00001_07', 'EXMP00001_10', 'EXMP00001_99'):
        ts = trophies.from_table(_small_table(tmp_path, comm_id=ok_id), root=tmp_path)
        assert ts.np_comm_id == ok_id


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


def test_schema_policy_and_platinum_rules(tmp_path):
    table = _small_table(tmp_path)
    table['policy'] = 'large'
    with pytest.raises(trophies.TrophyError, match='requires'):
        trophies.from_table(table, root=tmp_path, default_title_id='EXMP00001')

    large = _large_table(tmp_path)
    large['policy'] = 'small'
    with pytest.raises(trophies.TrophyError, match='cannot include'):
        trophies.from_table(large, root=tmp_path, default_title_id='EXMP00001')

    hidden_plat = _large_table(tmp_path)
    hidden_plat['platinum']['hidden'] = True
    with pytest.raises(trophies.TrophyError, match='cannot be hidden'):
        trophies.from_table(hidden_plat, root=tmp_path, default_title_id='EXMP00001')

    zero_item = _large_table(tmp_path)
    zero_item['items'][0]['id'] = 0
    with pytest.raises(trophies.TrophyError, match='reserved for'):
        trophies.from_table(zero_item, root=tmp_path, default_title_id='EXMP00001')

    plat_in_items = _small_table(tmp_path)
    plat_in_items['items'][0]['grade'] = 'P'
    with pytest.raises(trophies.TrophyError, match=r'\[trophies\.platinum\]'):
        trophies.from_table(plat_in_items, root=tmp_path, default_title_id='EXMP00001')


def test_schema_contiguous_ids_keys_limits_and_unknown_keys(tmp_path):
    gap = _small_table(tmp_path)
    gap['items'][1]['id'] = 9
    with pytest.raises(trophies.TrophyError, match='contiguous'):
        trophies.from_table(gap, root=tmp_path, default_title_id='EXMP00001')

    dup_key = _small_table(tmp_path)
    dup_key['items'][1]['key'] = dup_key['items'][0]['key']
    with pytest.raises(trophies.TrophyError, match='duplicate achievement key'):
        trophies.from_table(dup_key, root=tmp_path, default_title_id='EXMP00001')

    tab_key = _small_table(tmp_path)
    tab_key['items'][0]['key'] = 'BAD\tKEY'
    with pytest.raises(trophies.TrophyError, match='tabs or newlines'):
        trophies.from_table(tab_key, root=tmp_path, default_title_id='EXMP00001')

    # Multi-byte UTF-8 boundary check: 42 * 3 = 126 ok, 43 * 3 = 129 rejected; 127 ASCII ok, 128 rejected.
    ok_len = _small_table(tmp_path)
    ok_len['items'][0]['name'] = 'A' * 127
    ok_len['items'][0]['detail'] = 'B' * 1023
    trophies.from_table(ok_len, root=tmp_path, default_title_id='EXMP00001')

    long_name = _small_table(tmp_path)
    long_name['items'][0]['name'] = 'A' * 128
    with pytest.raises(trophies.TrophyError, match='exceeds limit of 127'):
        trophies.from_table(long_name, root=tmp_path, default_title_id='EXMP00001')

    long_detail = _small_table(tmp_path)
    long_detail['items'][0]['detail'] = 'B' * 1024
    with pytest.raises(trophies.TrophyError, match='exceeds limit of 1023'):
        trophies.from_table(long_detail, root=tmp_path, default_title_id='EXMP00001')

    unknown = _small_table(tmp_path, extra={'typo_key': 1})
    with pytest.raises(trophies.TrophyError, match='unknown key'):
        trophies.from_table(unknown, root=tmp_path, default_title_id='EXMP00001')

    too_many = _small_table(tmp_path)
    too_many['items'] = [
        {'id': i, 'key': f'K{i}', 'grade': 'B', 'name': f'N{i}', 'detail': f'D{i}', 'icon': 'art/t0.png'}
        for i in range(129)
    ]
    with pytest.raises(trophies.TrophyError, match=r'0\.\.127'):
        trophies.from_table(too_many, root=tmp_path, default_title_id='EXMP00001')


def test_points_warning_does_not_fail(tmp_path):
    table = _small_table(tmp_path)
    table['items'] = [table['items'][0]]  # 1G = 90 pts (< 285)
    ts = trophies.from_table(table, root=tmp_path, default_title_id='EXMP00001')
    assert ts.points == 90
    assert len(ts.warnings) == 1
    assert '285-315' in ts.warnings[0]


def test_large_policy_without_gold_warns(tmp_path):
    # 1P + 33S + 1B = 1005 pts (in range for "large", but no Gold trophy).
    _write_icon(tmp_path / 'art' / 'icon0.png', size=(320, 176), mode='RGBA')
    _write_icon(tmp_path / 'art' / 't.png', size=(240, 240), mode='RGBA')
    table = {
        'policy': 'large',
        'title': 'No Gold Set',
        'detail': 'No gold trophies here.',
        'icon': 'art/icon0.png',
        'platinum': {'name': 'Plat', 'detail': 'All trophies.', 'icon': 'art/t.png'},
        'items': [
            {
                'id': i,
                'key': f'ACH_{i:02d}',
                'grade': 'S' if i <= 33 else 'B',
                'name': f'Trophy {i}',
                'detail': f'Detail {i}.',
                'icon': 'art/t.png',
            }
            for i in range(1, 35)
        ],
    }
    ts = trophies.from_table(table, root=tmp_path, default_title_id='EXMP00001')
    assert ts.points == 1005
    assert len(ts.warnings) == 1
    assert 'no Gold trophy' in ts.warnings[0]

    trp_path, _ = trophies.build(ts, tmp_path / 'no_gold')
    errors, warnings, _pub = trophies.verify_trp(trp_path, use_pubcmd=False)
    assert errors == []
    assert any('no Gold trophy' in w for w in warnings)
    if PUBCMD is not None:
        pub = trophies.verify_with_pubcmd(trp_path, PUBCMD)
        assert not pub.ok
        assert any('Gold trophies' in e for e in pub.unexpected_errors)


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


def test_schema_text_control_chars_newlines_and_max_lines(tmp_path):
    # Control characters 0x00..0x1F (other than \n / normalized \r) are rejected in all text fields.
    for bad_ch in ('\x00', '\x01', '\t', '\x0b', '\x0c', '\x1f'):
        t_title = _small_table(tmp_path)
        t_title['title'] = f'Bad{bad_ch}Title'
        with pytest.raises(trophies.TrophyError, match='control character'):
            trophies.from_table(t_title, root=tmp_path, default_title_id='EXMP00001')

        t_detail = _small_table(tmp_path)
        t_detail['items'][0]['detail'] = f'Bad{bad_ch}Detail'
        with pytest.raises(trophies.TrophyError, match='control character'):
            trophies.from_table(t_detail, root=tmp_path, default_title_id='EXMP00001')

        t_plat = _large_table(tmp_path)
        t_plat['platinum']['name'] = f'Bad{bad_ch}Plat'
        with pytest.raises(trophies.TrophyError, match='control character'):
            trophies.from_table(t_plat, root=tmp_path, default_title_id='EXMP00001')

    # \r\n and \r are normalized to \n; title allows up to 3 lines, names allow 1 line.
    ok = _small_table(tmp_path)
    ok['title'] = 'Line 1\r\nLine 2\rLine 3'
    ok['detail'] = 'A\r\nB\rC\nD'
    ts = trophies.from_table(ok, root=tmp_path, default_title_id='EXMP00001')
    assert ts.title == 'Line 1\nLine 2\nLine 3'
    assert ts.detail == 'A\nB\nC\nD'

    for bad_title in ('L1\nL2\nL3\nL4', 'L1\r\nL2\r\nL3\r\n', 'L1\nL2\nL3\n'):
        t = _small_table(tmp_path)
        t['title'] = bad_title
        with pytest.raises(trophies.TrophyError, match='exceeds limit of 3 lines'):
            trophies.from_table(t, root=tmp_path, default_title_id='EXMP00001')

    for bad_name in ('Line 1\nLine 2', 'Line 1\r\nLine 2', 'Trailing\n', 'Trailing\r'):
        t_item = _small_table(tmp_path)
        t_item['items'][0]['name'] = bad_name
        with pytest.raises(trophies.TrophyError, match='exceeds limit of 1 line'):
            trophies.from_table(t_item, root=tmp_path, default_title_id='EXMP00001')

        t_plat = _large_table(tmp_path)
        t_plat['platinum']['name'] = bad_name
        with pytest.raises(trophies.TrophyError, match='exceeds limit of 1 line'):
            trophies.from_table(t_plat, root=tmp_path, default_title_id='EXMP00001')


def test_verify_trp_reports_malformed_xml_as_error(tmp_path):
    icon0 = trophies.convert_icon(_write_icon(tmp_path / 'i.png'), trophies.ICON0_SIZE)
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


# ---------------------------------------------------------------- byte-level TRP v2 packer


def test_trp_v2_byte_layout_sha1_xml_and_icons(tmp_path):
    ts = trophies.from_table(_large_table(tmp_path), root=tmp_path, default_title_id='EXMP00001')
    raw = trophies.build_trp_bytes(ts)

    # Deterministic across repeated builds.
    assert trophies.build_trp_bytes(ts) == raw

    # Header (64 bytes big-endian)
    assert len(raw) % 16 == 0
    magic, version, file_size, count, entry_size, dev_flag, sha1, pad = struct.unpack('>IIQIII20s16s', raw[:64])
    assert magic == 0xDCA24D00
    assert version == 2
    assert file_size == len(raw)
    assert count == 2 + 1 + 13  # TROPCONF.SFM, TROP.SFM, ICON0.PNG, TROP000..TROP012.PNG
    assert entry_size == 64
    assert dev_flag == 0
    assert pad == bytes(16)
    expected_sha1 = hashlib.sha1(raw[:28] + bytes(20) + raw[48:]).digest()
    assert sha1 == expected_sha1

    # Entry table and 16-byte aligned zero-padded payloads
    archive = trophies.unpack_trp(raw)
    assert archive.sha1_ok
    names = [e.name for e in archive.entries]
    assert names[:4] == ['TROPCONF.SFM', 'TROP.SFM', 'ICON0.PNG', 'TROP000.PNG']
    assert names[-1] == 'TROP012.PNG'
    for idx, entry in enumerate(archive.entries):
        assert entry.offset % 16 == 0
        assert entry.flag == 0
        end = entry.offset + entry.size
        pad_len = (-entry.size) % 16
        assert raw[end : end + pad_len] == bytes(pad_len)
        if idx + 1 < len(archive.entries):
            assert end + pad_len == archive.entries[idx + 1].offset
        else:
            assert end + pad_len == len(raw)

    # SFM XML signature placeholder, escaping, and pid links
    conf_text = archive.get('TROPCONF.SFM').data.decode('utf-8')
    trop_text = archive.get('TROP.SFM').data.decode('utf-8')
    assert conf_text.startswith('<!--Sce-Np-Trophy-Signature: ' + 'x' * 320 + '-->\n')
    assert trop_text.startswith('<!--Sce-Np-Trophy-Signature: ' + 'x' * 320 + '-->\n')
    assert 'Example&#x0a;Deluxe' in trop_text
    assert 'Trophy &amp; &lt;1&gt;' in trop_text
    conf_root = ET.fromstring(conf_text)
    t_elems = conf_root.findall('trophy')
    assert t_elems[0].attrib == {'id': '000', 'hidden': 'no', 'ttype': 'P', 'pid': '-1'}
    assert t_elems[1].attrib == {'id': '001', 'hidden': 'no', 'ttype': 'G', 'pid': '000'}
    assert t_elems[12].attrib == {'id': '012', 'hidden': 'yes', 'ttype': 'B', 'pid': '000'}

    # Icons resized and converted to RGBA PNG
    with Image.open(io.BytesIO(archive.get('ICON0.PNG').data)) as img:
        assert img.size == (320, 176)
        assert img.mode == 'RGBA'
    with Image.open(io.BytesIO(archive.get('TROP001.PNG').data)) as img:
        assert img.size == (240, 240)
        assert img.mode == 'RGBA'

    # Tampered byte fails SHA-1 check
    tampered = bytearray(raw)
    tampered[-1] ^= 0xFF
    assert not trophies.unpack_trp(bytes(tampered)).sha1_ok


def test_key_map_text(tmp_path):
    ts = trophies.from_table(_large_table(tmp_path), root=tmp_path, default_title_id='EXMP00001')
    lines = trophies.key_map_text(ts).splitlines()
    assert lines[0] == 'np_comm_id\tEXMP00001_00'
    assert lines[1] == '1\tACH_01'
    assert lines[-1] == '12\tACH_12'
    assert len(lines) == 13  # header + 12 non-platinum items


def test_cli_build_verify_dump(make_port, tmp_path, capsys):
    root = make_port(_small_toml(tmp_path / 'port'), root=tmp_path / 'port')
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
    assert (extracted / 'ICON0.PNG').is_file()
    assert 'EXMP00001_00' in capsys.readouterr().out


# ---------------------------------------------------------------- optional Sony Publishing Tools & SDK oracles


@pytest.mark.skipif(PUBCMD is None, reason='Sony Publishing Tools psp2pubcmd.exe not installed')
@pytest.mark.parametrize('kind', ['small', 'large'])
def test_pubcmd_file_verify_and_trp_extract_round_trip(tmp_path, kind):
    table = _small_table(tmp_path) if kind == 'small' else _large_table(tmp_path)
    ts = trophies.from_table(table, root=tmp_path, default_title_id='EXMP00001')
    trp_path, _ = trophies.build(ts, tmp_path / 'build')

    result = trophies.verify_with_pubcmd(trp_path, PUBCMD)
    assert result.ok, f'Unexpected psp2pubcmd errors:\n{result.stdout}'
    assert any(e.rstrip().endswith('Not signed.') for e in result.errors)

    extract_dir = tmp_path / 'pub_extract'
    extract_dir.mkdir()
    trx = extract_dir / 'out.trx'
    proc = subprocess.run([str(PUBCMD), 'trp_extract', str(trp_path), str(trx)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert trx.is_file()
    assert (extract_dir / 'ICON0.PNG').is_file()
    assert (extract_dir / 'TROP000.PNG').is_file()
    assert 'EXMP00001_00' in trx.read_text(encoding='utf-8')


@pytest.mark.skipif(PUBCMD is None, reason='Sony Publishing Tools psp2pubcmd.exe not installed')
def test_pubcmd_text_rules_match_schema(tmp_path):
    # Valid 3-line normalized CRLF title and multi-line detail pass psp2pubcmd (only "Not signed.").
    table = _small_table(tmp_path)
    table['title'] = 'Line 1\r\nLine 2\rLine 3'
    table['items'][0]['detail'] = 'Detail 1\r\nDetail 2\nDetail 3'
    ts = trophies.from_table(table, root=tmp_path, default_title_id='EXMP00001')
    trp_path, _ = trophies.build(ts, tmp_path / 'valid_text')
    result = trophies.verify_with_pubcmd(trp_path, PUBCMD)
    assert result.ok, f'Unexpected psp2pubcmd errors:\n{result.stdout}'

    # Bypassing validation with a 4-line title, 2-line name, or control char (0x09) fails psp2pubcmd.
    bad_ts = trophies.TrophySet(
        np_comm_id=ts.np_comm_id,
        policy=ts.policy,
        version=ts.version,
        parental_level=ts.parental_level,
        title='L1\nL2\nL3\nL4',
        detail='Has\ttab',
        icon=ts.icon,
        platinum=None,
        items=(
            trophies.TrophyItem(
                id=0,
                key='ACH_0',
                grade='G',
                hidden=False,
                name='Two\nLines',
                detail='Ok',
                icon=ts.items[0].icon,
            ),
            *ts.items[1:],
        ),
    )
    bad_trp, _ = trophies.build(bad_ts, tmp_path / 'bad_text')
    bad_res = trophies.verify_with_pubcmd(bad_trp, PUBCMD)
    assert not bad_res.ok
    joined = '\n'.join(bad_res.unexpected_errors)
    assert 'Too many lines(4)' in joined
    assert 'Too many lines(2)' in joined
    assert 'Must not contain control characters(09)' in joined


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

    # Editor-free builder settings, ApplicationInfo.cpp, and param.sfo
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

    sfo_bytes = package.param_sfo(ps)
    assert b'NP_COMMUNICATION_ID' not in sfo_bytes

    # trophies.install touches nothing
    out = tmp_path / 'build'
    out.mkdir()
    assert trophies.install(out, p) is None
    assert list(out.rglob('*')) == []

    # Pipeline.native_plugins does not build trophy plugin
    runs = []
    monkeypatch.setattr(pipeline.progress, 'run', lambda *a, **kw: runs.append(a))
    pipeline.Pipeline().native_plugins(out)
    assert runs == []

    # Editor build omits trophy args when [trophies] is absent (DowngradeBuild then clears all four np* fields).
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
    root = make_port(_small_toml(tmp_path / 'port'), root=tmp_path / 'port')
    from vitakit.builder import editor_settings, il2cpp, package

    p = port.current()
    assert trophies.configured(p)

    # 1. Editor-free builder: ApplicationInfo.cpp globals updated; param.sfo keeps NP_COMMUNICATION_ID out.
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

    # 2. trophies.install writes TRP + key map; Media/Plugins/trophies.tsv excluded from g_PSP2FileCount.
    out = tmp_path / 'vita-build'
    out.mkdir()
    trp_dst, map_dst = trophies.install(out, p)
    assert trp_dst == out / 'sce_sys' / 'trophy' / 'EXMP00001_00' / 'TROPHY.TRP'
    assert map_dst == out / 'Media' / 'Plugins' / 'trophies.tsv'
    assert trp_dst.is_file() and map_dst.is_file()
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
    assert runs[0][1][1] == str(pipeline.assets.path('native/trophy/build.py'))
    assert (out / 'Media' / 'Plugins' / 'ExampleTrophy.suprx').is_file()
    assert (out / 'Media' / 'Plugins' / 'ExampleTrophy.suprx.b.suprx').is_file()

    # 4. Editor build passes -vitaNpCommId and -vitaTrophyPack to Unity.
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

    # Check vita_app_files includes TRP, key map, and trophy plugins.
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
