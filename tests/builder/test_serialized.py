"""Serialized files and bundles without game files: the writer, the container round trip, UnityFS, param.sfo."""

import struct

import pytest
import UnityPy

from vitakit.builder import bundles, container, lz4unity, package, unityyaml, writer


def text_asset_file(name='hello', text='some text'):
    out = writer.SerializedWriter('sharedassets0.assets')
    out.add(2, 49, {'m_Name': name, 'm_Script': text})
    out.add(3, 49, {'m_Name': 'second', 'm_Script': ''})
    return out.write(writer.TypeHashes(script_info=None))


def test_writer_output_rebuilds_byte_for_byte():
    data = text_asset_file()
    parsed = container.parse_serialized(data)
    assert parsed.header.unity_version == '2018.2.19f1'
    assert parsed.header.target_platform == 30
    assert [o.path_id for o in parsed.objects] == [2, 3]
    assert container.rebuild(data) == data


def test_unitypy_reads_what_the_writer_wrote():
    env = UnityPy.load(text_asset_file('hello', 'abc'))
    trees = {o.path_id: o.read_typetree() for o in env.objects}
    assert trees[2]['m_Name'] == 'hello'
    assert trees[2]['m_Script'] == 'abc'


def test_missing_script_stops_by_default():
    assert writer.MISSING_SCRIPTS == 'error'
    out = writer.SerializedWriter('level0')
    out.add(1, 114, {'m_Script': {'m_FileID': 0, 'm_PathID': 0}}, None, None)
    with pytest.raises(ValueError, match='does not resolve to a script'):
        out.write(writer.TypeHashes(script_info=None))


def test_unityfs_round_trip(monkeypatch):
    monkeypatch.setattr(lz4unity, 'library', lambda: None)  # the lz4 package: no gcc, no download
    files = [('CAB-0123', bytes(range(256)) * 700), ('CAB-0123.resS', b'\x01\x02\x03')]
    data = bundles.unityfs(files)
    assert data.startswith(b'UnityFS\0')
    assert struct.unpack_from('>q', data, data.index(b'2018.2.19f1\0') + 12)[0] == len(data)
    assert bundles.read_unityfs(data) == files


def test_bundle_stream_files_end_on_four_bytes():
    assert bundles.stream_file('.resS', b'abcde') == b'abcde\0\0\0'
    assert bundles.stream_file('.resource', b'abcde') == b'abcde'


def test_param_sfo():
    settings = {
        'psp2ContentID': 'IV0000-EXMP00001_00-EXAMPLEGAMEVITA0',
        'psp2AppVersion': '01.00',
        'psp2MemoryExpansionMode': '3',
        'psp2EnterButtonAssignment': '2',
        'psp2Category': '0',
        'psp2ParentalLevel': '1',
        'psp2SaveDataQuota': '10240',
        'psp2ShortTitle': 'Example',
        'productName': 'Example Game',
        'psp2MasterVersion': '01.00',
    }
    sfo = package.param_sfo(settings)
    magic, version, key_table, data_table, count = struct.unpack_from('<4sIIII', sfo)
    assert (magic, version, count) == (b'\0PSF', 0x0101, 17)
    entries = {}
    for i in range(count):
        key_at, fmt, length, _size, data_at = struct.unpack_from('<HHIII', sfo, 20 + 16 * i)
        key = sfo[key_table + key_at : sfo.index(b'\0', key_table + key_at)].decode()
        raw = sfo[data_table + data_at : data_table + data_at + length]
        entries[key] = struct.unpack('<I', raw)[0] if fmt == 0x0404 else raw.rstrip(b'\0').decode()
    assert entries['TITLE_ID'] == 'EXMP00001'
    assert entries['ATTRIBUTE2'] == 12
    assert entries['STITLE'] == 'Example'
    assert list(entries) == sorted(entries)


def test_sfo_truncates_titles_and_rejects_overlong_identifiers(monkeypatch):
    """Over-long STITLE/TITLE truncate cleanly at a UTF-8 boundary with a warning; identifiers raise ValueError."""
    from vitakit import common

    warnings = []
    monkeypatch.setattr(common, 'log', warnings.append)

    # 50 ASCII bytes + a 2-byte UTF-8 char = 52 bytes (+ NUL = 53 > 52): must drop the multi-byte char cleanly.
    long_stitle = 'a' * 50 + 'é'
    long_title = 'あ' * 50  # 150 UTF-8 bytes (> 127 max payload)
    raw_sfo = package.sfo(
        [
            ('STITLE', long_stitle, 52),
            ('TITLE', long_title, 128),
            ('TITLE_ID', 'EXMP00001', 12),
        ]
    )
    magic, _version, key_table, data_table, count = struct.unpack_from('<4sIIII', raw_sfo)
    assert magic == b'\0PSF'
    parsed = {}
    for i in range(count):
        key_at, _fmt, length, size, data_at = struct.unpack_from('<HHIII', raw_sfo, 20 + 16 * i)
        assert length <= size
        key = raw_sfo[key_table + key_at : raw_sfo.index(b'\0', key_table + key_at)].decode()
        value_bytes = raw_sfo[data_table + data_at : data_table + data_at + length]
        assert value_bytes.endswith(b'\0')
        parsed[key] = value_bytes[:-1].decode('utf-8')
    assert parsed['STITLE'] == 'a' * 50
    assert parsed['TITLE'] == 'あ' * 42  # 42 * 3 = 126 <= 127
    assert parsed['TITLE_ID'] == 'EXMP00001'
    assert len(warnings) == 2
    assert any('STITLE' in w for w in warnings)
    assert any('TITLE' in w for w in warnings)

    for key, value, size in (
        ('CONTENT_ID', 'X' * 48, 48),
        ('TITLE_ID', 'TOOLONGTITLE', 12),
        ('APP_VER', '01.00.00', 8),
    ):
        with pytest.raises(ValueError, match=key):
            package.sfo([(key, value, size)])


def test_player_name_from_the_slug_and_target():
    assert package.player_name() == 'ex-2018.2'


def test_unityyaml_documents():
    text = (
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1 &100\nGameObject:\n  m_Name: Thing\n'
        '--- !u!4 &200 stripped\nTransform:\n  m_Father: {fileID: 0}\n'
    )
    docs = unityyaml.documents(text)
    assert [(d.class_id, d.file_id, d.stripped, d.class_name) for d in docs] == [
        (1, 100, False, 'GameObject'),
        (4, 200, True, 'Transform'),
    ]
    assert docs[0].fields['m_Name'] == 'Thing'
    assert docs[1].fields['m_Father'] == {'fileID': '0'}
