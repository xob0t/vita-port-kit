import json
import os
import sys
from pathlib import Path

import pytest

from vitakit import common
from vitakit.downgrade import pipeline
from vitakit.downgrade.pipeline import Pipeline, Rule, RuleContext


def test_identity_defaults(make_port):
    make_port()
    p = Pipeline()
    assert p.compat_name == 'ExampleCompat'
    assert p.compat_guid == common.guid_for('plugin', 'ExampleCompat')  # the ports' asset_rules.COMPAT_GUID
    assert p.compat_define == 'EXAMPLE_VITA'
    assert p.scenes_option == '-exampleScenes'
    assert p.rip_stamp_name == 'example-rip.txt'
    assert p.sync_record == '.example-sync.json'
    assert p.project_inputs_name == '.example-inputs.json'
    assert p.rewriter_env('2018.2.19f1', 'vita') == {'EXAMPLE_API_VERSION': '2018.2.19f1'}
    assert p.windows_data('2018.2.19f1').name == 'Example_Data'
    assert pipeline.title_id() == 'EXMP00001'


def test_identity_from_port_toml(make_port):
    make_port('[downgrade]\ncompat_name = "CustomCompat"\ncompat_guid = "' + 'c' * 32 + '"\nscenes_option = "-x"')
    p = Pipeline()
    assert (p.compat_name, p.compat_guid, p.scenes_option) == ('CustomCompat', 'c' * 32, '-x')


def test_rip_target(make_port):
    make_port()
    p = Pipeline()
    assert p.rip_target('2018.2.19f1') == '2018.2.19f1'
    p.rip_version = 'source'
    assert p.rip_target('2018.2.19f1') == '2019.4.13f1'


def test_pipeline_assetripper_defaults_to_port_toml(make_port, tmp_path):
    make_port()
    assert Pipeline().assetripper() == common.ASSETRIPPER
    root = make_port('[paths]\nassetripper = "tools/external/ar-custom/AssetRipper.GUI.Free.exe"\n')
    assert Pipeline().assetripper() == root / 'tools' / 'external' / 'ar-custom' / 'AssetRipper.GUI.Free.exe'
    absolute = tmp_path / 'AssetRipper.GUI.Free.exe'
    make_port(f'[paths]\nassetripper = "{absolute.as_posix()}"\n')
    assert Pipeline().assetripper() == absolute


def test_check_parts(make_port):
    root = make_port()
    compat = root / 'tools' / 'downgrade' / 'compat'
    compat.mkdir(parents=True)
    (compat / 'A.cs').write_text('', encoding='utf-8')
    p = Pipeline()
    p.compat_parts = ['Compat2018.cs', 'compat/A.cs']
    p.check_parts()
    (compat / 'B.cs').write_text('', encoding='utf-8')
    with pytest.raises(SystemExit, match=r'compat/B\.cs'):
        p.check_parts()


def test_source_prefers_the_port(make_port):
    root = make_port()
    own = root / 'tools' / 'downgrade' / 'rewriter' / 'Patches.cs'
    own.parent.mkdir(parents=True)
    own.write_text('// the port', encoding='utf-8')
    assert pipeline.source('rewriter/Patches.cs') == own


def test_asset_rules_in_order(make_port, tmp_path):
    make_port()
    seen = []

    class Game(Pipeline):
        def asset_rules(self):
            return [
                Rule('first', lambda c: {Path('Assets/a'): b'1'}),
                Rule('windows only', lambda c: {Path('Assets/w'): b'w'}, platforms=('windows',)),
                Rule('second', lambda c: seen.append(dict(c.overlay)) or ({Path('Assets/a'): b'2'}, {Path('x')})),
                Rule('excludes', lambda c: {Path('y')}),
            ]

    overlay, excluded = Game().asset_overlay(tmp_path, tmp_path, '2018.2.19f1', 'vita', [])
    assert overlay == {Path('Assets/a'): b'2'}
    assert excluded == {Path('x'), Path('y')}
    assert seen == [{Path('Assets/a'): b'1'}]  # a rule sees the rules before it


def test_link_xml_rule(make_port):
    make_port()
    rule = pipeline.link_xml_rule(lambda assemblies, platform: f'<linker>{platform}</linker>')
    context = RuleContext(Path(), Path(), '2018.2.19f1', 'vita', [])
    result = rule.function(context)
    assert result[Path('Assets/link.xml')] == b'<linker>vita</linker>'
    assert b'TextScriptImporter' in result[Path('Assets/link.xml.meta')]


def test_link_xml_needs_the_port(make_port):
    make_port()
    with pytest.raises(SystemExit, match='link_xml'):
        Pipeline().link_xml([], 'vita')


def test_sync_tree(make_port, tmp_path):
    make_port(root=tmp_path / 'port')
    source, destination = tmp_path / 'port' / 'export', tmp_path / 'port' / 'project'
    (source / 'sub').mkdir(parents=True)
    (source / 'keep.txt').write_text('keep', encoding='utf-8')
    (source / 'sub' / 'gone.txt').write_text('gone', encoding='utf-8')
    (source / 'replaced.txt').write_text('old', encoding='utf-8')
    destination.mkdir()
    (destination / 'stale.txt').write_text('stale', encoding='utf-8')
    (destination / 'editor.meta').write_text('meta', encoding='utf-8')  # the editor's .meta of a kept file
    (source / 'editor').write_text('e', encoding='utf-8')
    overlay = {Path('replaced.txt'): b'new', Path('added/new.txt'): b'added'}
    pipeline.sync_tree(source, destination, overlay, {Path('sub/gone.txt')})
    assert (destination / 'keep.txt').read_text(encoding='utf-8') == 'keep'
    assert (destination / 'replaced.txt').read_bytes() == b'new'
    assert (destination / 'added' / 'new.txt').read_bytes() == b'added'
    assert not (destination / 'sub' / 'gone.txt').exists()
    assert not (destination / 'stale.txt').exists()
    assert (destination / 'editor.meta').exists()


def test_sync_tree_excluded_directory_excludes_subtree_on_every_run(make_port, tmp_path):
    """Excluding a directory excludes its entire subtree on the first run and every rerun, while still allowing
    explicit overlay files inside it to survive reruns."""
    make_port(root=tmp_path / 'port')
    source, destination = tmp_path / 'port' / 'export', tmp_path / 'port' / 'project'
    (source / 'drop' / 'deep').mkdir(parents=True)
    (source / 'drop' / 'a.txt').write_text('a', encoding='utf-8')
    (source / 'drop' / 'deep' / 'b.txt').write_text('b', encoding='utf-8')
    (source / 'keep.txt').write_text('keep', encoding='utf-8')
    (source / 'replaced_dir').mkdir()
    (source / 'replaced_dir' / 'old.txt').write_text('old', encoding='utf-8')

    overlay = {Path('replaced_dir/new.txt'): b'new'}
    excluded = {Path('drop'), Path('replaced_dir')}

    for _ in range(2):
        pipeline.sync_tree(source, destination, overlay, excluded)
        assert (destination / 'keep.txt').read_text(encoding='utf-8') == 'keep'
        assert not (destination / 'drop').exists()
        assert not (destination / 'replaced_dir' / 'old.txt').exists()
        assert (destination / 'replaced_dir' / 'new.txt').read_bytes() == b'new'


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows junctions')
def test_sync_tree_refuses_overlap_and_links(make_port, tmp_path):
    import _winapi

    root = make_port(root=tmp_path / 'port')
    with pytest.raises(SystemExit, match='overlap'):
        pipeline.sync_tree(root / 'a', root / 'a' / 'b', {}, set())
    (tmp_path / 'game').mkdir()
    _winapi.CreateJunction(str(tmp_path / 'game'), str(root / 'link'))
    with pytest.raises(SystemExit, match='is a link'):
        pipeline.sync_tree(tmp_path / 'source', root / 'link' / 'project', {}, set())


def test_times():
    assert pipeline.coarse(5 * 10**9)
    assert not pipeline.coarse(5 * 10**9 + 100)
    assert pipeline.same_time((1, 5 * 10**9 + 100), (1, 5 * 10**9 + 100))
    assert not pipeline.same_time((1, 5 * 10**9), (1, 5 * 10**9))  # coarse: compare the bytes
    assert not pipeline.same_time((1, 5 * 10**9 + 100), None)


def test_write_does_not_go_through_hard_links(tmp_path):
    original = tmp_path / 'a'
    original.write_bytes(b'one')
    linked = tmp_path / 'b'
    os.link(original, linked)
    pipeline.write(linked, b'two')
    assert original.read_bytes() == b'one'
    assert linked.read_bytes() == b'two'


def test_rewritten_problems(tmp_path):
    folder = tmp_path / 'assemblies'
    assert pipeline.rewritten_problems(folder) == [f'{folder} does not exist']
    folder.mkdir()
    (folder / 'A.dll').write_bytes(b'12')
    assert 'no rewrite-complete.json' in pipeline.rewritten_problems(folder)[0]
    assert pipeline.rewritten_problems(folder, stamp_required=False) == []
    (folder / pipeline.REWRITE_STAMP).write_text(json.dumps({'files': {'A.dll': 3, 'B.dll': 1}}), encoding='utf-8')
    problems = pipeline.rewritten_problems(folder, required=('Standin',))
    assert problems == ['A.dll has 2 bytes, the stamp 3', 'B.dll missing', 'Standin.dll missing']


def test_inputs_helpers():
    assert pipeline.changed_inputs({'a': 1, 'switch X': 'on'}, {'a': 1, 'switch X': 'off', 'b': 2}) == [
        'b',
        'switch X=on->off',
    ]
    assert pipeline.linker_xmls('-x "C:\\Users\\John Smith\\a.tmp" -x C:\\b.tmp -d x') == [
        'C:\\Users\\John Smith\\a.tmp',
        'C:\\b.tmp',
    ]
    assert (
        pipeline.logged_arguments('Invoking il2cpp with arguments: one\nInvoking il2cpp with arguments: two', 'il2cpp')
        == 'two'
    )
    assert pipeline.writes_vita_build('build', 'vita')
    assert not pipeline.writes_vita_build('build', 'windows')
    assert pipeline.writes_vita_build('package', 'windows')


def test_patcher_usse():
    player = bytearray(pipeline.VITA_PATCHER_USSE_OFFSET + 8)
    at = pipeline.VITA_PATCHER_USSE_OFFSET
    player[at - 4 : at + 4] = pipeline.VITA_PATCHER_USSE_UNITY.to_bytes(4, 'little') * 2
    pipeline.patcher_usse(player)
    assert int.from_bytes(player[at : at + 4], 'little') == pipeline.VITA_PATCHER_USSE_BYTES
    with pytest.raises(SystemExit, match='another player'):
        pipeline.patcher_usse(bytearray(at + 8))


@pytest.mark.parametrize(('extra', 'patched'), [('', True), ('[downgrade]\npatcher_usse = false', False)])
def test_vita_app_files_usse(make_port, tmp_path, monkeypatch, extra, patched):
    make_port(extra)
    at = pipeline.VITA_PATCHER_USSE_OFFSET
    player = bytearray(at + 8)
    player[at - 4 : at + 4] = pipeline.VITA_PATCHER_USSE_UNITY.to_bytes(4, 'little') * 2
    build = tmp_path / 'example-vita'
    build.mkdir()
    (build / 'example-2018.2.self').write_bytes(player)
    monkeypatch.setattr('vitakit.downgrade.livearea.generate', lambda: tmp_path)
    eboot = dict(pipeline.vita_app_files(build))['eboot.bin']
    usse = pipeline.VITA_PATCHER_USSE_BYTES if patched else pipeline.VITA_PATCHER_USSE_UNITY
    assert int.from_bytes(eboot[at : at + 4], 'little') == usse
    assert eboot[0x80] == 0  # the trial flag, either way


def test_require_complete(tmp_path):
    build = tmp_path / 'example-vita'
    build.mkdir()
    pipeline.require_complete(build)
    pipeline.build_incomplete(build).write_text('the builder started at 10:00', encoding='utf-8')
    with pytest.raises(SystemExit, match='is incomplete'):
        pipeline.require_complete(build)


def test_copy_whole(tmp_path):
    sources = {tmp_path / 'module.new': b'module', tmp_path / 'metadata.new': b'metadata'}
    for path, data in sources.items():
        path.write_bytes(data)
    targets = {tmp_path / 'module': tmp_path / 'module.new', tmp_path / 'metadata': tmp_path / 'metadata.new'}
    pipeline.copy_whole(targets)
    assert (tmp_path / 'module').read_bytes() == b'module'
    assert not list(tmp_path.glob('*.part'))


class FakeObject:
    """A UnityPy object of reproducible_player_data's: its tree, and 32 bytes at byte_start that save_typetree writes
    from the tree."""

    SIZE = 32

    def __init__(self, name, index, tree, content):
        self.type = type('Type', (), {'name': name})
        self.path_id = index + 1
        self.byte_start = index * self.SIZE
        self.tree = tree
        content[self.byte_start : self.byte_start + self.SIZE] = self.save_typetree(tree)

    def read_typetree(self):
        return json.loads(json.dumps(self.tree))

    def get_raw_data(self):
        return self.save_typetree(self.tree)

    def save_typetree(self, tree):
        import hashlib

        return hashlib.sha256(json.dumps(tree, sort_keys=True).encode()).digest()[: self.SIZE]


def fake_player_data(folder, monkeypatch, unity_orders):
    """A globalgamemanagers with the four objects reproducible_player_data sets, UnityPy faked; -> the objects."""
    import types

    manager = {
        'm_AssemblyNames': ['ZGame', 'ExampleCompat'],
        'm_NamespaceNames': ['', 'ExampleCompat'],
        'm_ClassInfos': [
            {
                'm_AssemblyNameIndex': 0,
                'm_NamespaceIndex': 0,
                'm_ClassName': 'B',
                'm_MethodIndex': 0,
                'm_NumOfMethods': 1,
            },
            {
                'm_AssemblyNameIndex': 1,
                'm_NamespaceIndex': 1,
                'm_ClassName': 'A',
                'm_MethodIndex': 1,
                'm_NumOfMethods': 1,
            },
        ],
        'm_ClassMethodInfos': [{'m_ClassIndex': 0, 'm_MethodName': 'b'}, {'m_ClassIndex': 1, 'm_MethodName': 'a'}],
        'm_BeforeMethodExecutionOrders': [0],
        'm_AfterMethodExecutionOrders': [1],
        'm_BeforeUnityMethodExecutionOrders': [0] if unity_orders else [],
        'm_AfterUnityMethodExecutionOrders': [],
    }
    trees = {
        'RuntimeInitializeOnLoadManager': manager,
        'MonoManager': {'m_Scripts': [{'m_FileID': 0, 'm_PathID': 2}, {'m_FileID': 0, 'm_PathID': 1}]},
        'ResourceManager': {'m_DependentAssets': []},
        'BuildSettings': {'buildGUID': {'data[0]': 1, 'data[1]': 2, 'data[2]': 3, 'data[3]': 4}},
    }
    content = bytearray(FakeObject.SIZE * len(trees))
    objects = [FakeObject(name, i, tree, content) for i, (name, tree) in enumerate(trees.items())]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'globalgamemanagers').write_bytes(bytes(content))
    monkeypatch.setitem(
        sys.modules, 'UnityPy', types.SimpleNamespace(load=lambda data: types.SimpleNamespace(objects=objects))
    )
    return objects


def test_reproducible_player_data(tmp_path, monkeypatch):
    objects = fake_player_data(tmp_path / 'Media', monkeypatch, unity_orders=False)
    before = (tmp_path / 'Media' / 'globalgamemanagers').read_bytes()
    pipeline.reproducible_player_data(tmp_path / 'Media')
    after = (tmp_path / 'Media' / 'globalgamemanagers').read_bytes()
    size = FakeObject.SIZE
    assert after[:size] != before[:size]  # the startup methods sorted
    assert after[size : 2 * size] != before[size : 2 * size]  # the scripts sorted
    assert len(after) == len(before)
    assert objects[0].tree['m_ClassInfos'][0]['m_ClassName'] == 'B'  # the tree read, not changed in place


def test_reproducible_player_data_with_unity_classes(tmp_path, monkeypatch):
    fake_player_data(tmp_path / 'Media', monkeypatch, unity_orders=True)
    with pytest.raises(SystemExit, match='Unity classes'):
        pipeline.reproducible_player_data(tmp_path / 'Media')
    before = (tmp_path / 'Media' / 'globalgamemanagers').read_bytes()
    pipeline.reproducible_player_data(tmp_path / 'Media', unity_orders='keep')
    after = (tmp_path / 'Media' / 'globalgamemanagers').read_bytes()
    size = FakeObject.SIZE
    assert after[:size] == before[:size]  # the manager as the editor wrote it
    assert after[size : 2 * size] != before[size : 2 * size]  # the rest still set
    assert after[3 * size :] != before[3 * size :]  # a build GUID from the content


def fake_editor_build(tmp_path, errors, messages):
    """A PS Vita build folder the editor reported a success for: -> (output, started, log)."""
    import time

    started = time.time() - 10
    output = tmp_path / 'example-vita'
    (output / 'Media').mkdir(parents=True)
    (output / 'example.self').write_bytes(b'')
    (output / 'Media' / 'globalgamemanagers').write_bytes(b'')
    log_path = tmp_path / 'build.log'
    log_path.write_text(f'DOWNGRADE_BUILD Succeeded errors={errors}\n', encoding='utf-8')
    output.with_name(output.name + '.messages.txt').write_text(''.join(f'{m}\n' for m in messages), encoding='utf-8')
    return output, started, log_path


def test_check_build_output_editor_only_errors(make_port, tmp_path):
    make_port()
    p = Pipeline()
    output, started, log_path = fake_editor_build(tmp_path, 0, [])
    p.check_build_output(output, 'vita', started, log_path)  # no errors
    output, started, log_path = fake_editor_build(tmp_path / 'a', 2, ['Error\tscene\tDestroy may not be called'])
    with pytest.raises(SystemExit, match='reports 2 errors'):
        p.check_build_output(output, 'vita', started, log_path)
    p.editor_only_errors = [r'^Error\t[^\t]*\tDestroy may not be called']
    p.check_build_output(output, 'vita', started, log_path)  # the editor's own errors only
    output, started, log_path = fake_editor_build(tmp_path / 'b', 1, ['Error\tscene\tsomething else'])
    with pytest.raises(SystemExit, match='reports 1 errors'):
        p.check_build_output(output, 'vita', started, log_path)


def test_check_build_output_errors_without_lines(make_port, tmp_path):
    make_port()
    p = Pipeline()
    output, started, log_path = fake_editor_build(tmp_path, 1, [])
    with pytest.raises(SystemExit, match='reports 1 errors'):
        p.check_build_output(output, 'vita', started, log_path)  # default: any error stops it
    p.editor_only_errors = ['never matches']
    p.check_build_output(output, 'vita', started, log_path)  # with an allowlist and no error lines, passes


def test_asset_overlay_excludes_earlier_overlay(make_port, tmp_path):
    make_port()
    source = Path('Assets/Mesh/hero.asset')
    moved = Path('Assets/Resources/Meshes/hero.asset')

    class MovingPipeline(Pipeline):
        def asset_rules(self):
            return [
                Rule('compact', lambda _c: {source: b'compact'}),
                Rule('move', lambda c: ({moved: c.overlay[source]}, {source})),
            ]

    overlay, excluded = MovingPipeline().asset_overlay(tmp_path, tmp_path, '2018.2.19f1', 'vita', [])
    assert source not in overlay
    assert overlay == {moved: b'compact'}
    assert excluded == {source}


def test_stage_lock_takes_and_releases(make_port, monkeypatch):
    root = make_port()
    (root / 'work').mkdir()
    monkeypatch.setenv('VITA_DEVICE_LOCK', str(root / 'device.lock'))
    from vitakit.downgrade import lock

    with Pipeline().stage_lock('build', 'vita'):
        assert lock.holder_of('vita-build').startswith('pipeline.py')
        assert 'vita-build' in lock.held_here()
        with Pipeline().stage_lock('package', 'vita'):  # nested: the outer run's lock
            pass
    assert lock.holder_of('vita-build') is None
    assert 'EXAMPLE_LOCKS' not in os.environ


def test_stage_lock_joins_job_before_taking_lock(make_port, monkeypatch):
    root = make_port()
    (root / 'work').mkdir()
    from vitakit.downgrade import lock

    order = []
    real_take = lock.take
    monkeypatch.setattr(lock, 'join_job_ending_with_this_process', lambda: order.append('join'))

    def fake_take(*args, **kwargs):
        order.append(('take', kwargs.get('process')))
        return real_take(*args, **kwargs)

    monkeypatch.setattr(lock, 'take', fake_take)
    with Pipeline().stage_lock('build', 'vita'):
        pass
    assert order == ['join', ('take', True)]


def test_stage_lock_no_take_ignores_vita_reader_for_pc_build(make_port, monkeypatch):
    """With take_lock = False, a vita-build reader (vita.py sync) blocks vita-build but not pc-build."""
    root = make_port()
    (root / 'work').mkdir()
    from vitakit.downgrade import lock

    lock_file = root / 'work' / 'vita-build.lock'
    lock_file.write_text('vita.py 999999: reading build 12:00\npid 999999 12345\nreader\n', encoding='utf-8')
    real_start = lock.process_start
    monkeypatch.setattr(lock, 'process_start', lambda pid: 12345 if pid == 999999 else real_start(pid))

    class NoTake(Pipeline):
        take_lock = False

    # PC build must not be blocked by a vita-build reader.
    with NoTake().stage_lock('build', 'windows'):
        pass

    # Vita build is still blocked by a vita-build reader.
    with pytest.raises(SystemExit, match='Held by another run'), NoTake().stage_lock('build', 'vita'):
        pass

    # Without the reader line, a vita-build writer blocks pc-build too.
    lock_file.write_text('build.py: vita 12:00\npid 999999 12345\n', encoding='utf-8')
    with pytest.raises(SystemExit, match='Held by another run'), NoTake().stage_lock('build', 'windows'):
        pass


def test_quickcode_output(make_port):
    root = make_port()
    assert Pipeline().quickcode_output('2018.2.19f1') == root / 'builds' / 'example-2018.2.19f1-vita-unity'
    make_port('[setup]\nvita = "editor"')
    assert Pipeline().quickcode_output('2018.2.19f1') == root / 'builds' / 'example-2018.2.19f1-vita'


ASSETS = '[assets]\nprefix = "Example"\ngame_assembly = "Recovered.Example"\n'


def test_editor_scripts(make_port):
    """The port's unity/*.cs in Assets/Editor/Downgrade with the GUIDs they had; the kit's it lacks, rendered, in
    Assets/Editor/Downgrade/Kit with GUIDs of their own."""
    root = make_port(ASSETS)
    unity = root / 'tools' / 'downgrade' / 'unity'
    unity.mkdir(parents=True)
    (unity / 'DowngradeBuild.cs').write_text('class DowngradeBuild {}', encoding='utf-8')
    overlay = Pipeline().editor_scripts()
    script = pipeline.EDITOR_SCRIPTS / 'DowngradeBuild.cs'
    assert overlay[script] == b'class DowngradeBuild {}'
    assert overlay[common.meta_of(script)] == common.stable_meta('script', 'DowngradeBuild.cs', 'MonoImporter').encode()
    # The port's DowngradeBuild.cs wins; the kit's BuildUtil.cs, which it lacks, goes to Kit/, rendered.
    kit = pipeline.KIT_EDITOR_SCRIPTS
    assert kit / 'DowngradeBuild.cs' not in overlay
    util = overlay[kit / 'BuildUtil.cs'].decode('utf-8')
    assert "A build switch's value (EXAMPLE_*," in util
    assert 'KitCompat' not in util and 'KIT_' not in util
    assert (
        overlay[common.meta_of(kit / 'BuildUtil.cs')]
        == common.stable_meta('script', 'kit/BuildUtil.cs', 'MonoImporter').encode()
    )
    assert common.meta_of(kit) in overlay


def test_editor_scripts_beside_remainders(make_port):
    """A port whose unity/ files are the remainders of the kit's lists the kit's: both are in the project."""
    root = make_port(ASSETS)
    unity = root / 'tools' / 'downgrade' / 'unity'
    unity.mkdir(parents=True)
    (unity / 'DowngradeBuild.cs').write_text('partial class DowngradeBuild {}', encoding='utf-8')

    class Split(Pipeline):
        kit_editor_scripts = ('unity/BuildUtil.cs', 'unity/DowngradeBuild.cs')

    overlay = Split().editor_scripts()
    assert overlay[pipeline.EDITOR_SCRIPTS / 'DowngradeBuild.cs'] == b'partial class DowngradeBuild {}'
    kit_build = overlay[pipeline.KIT_EDITOR_SCRIPTS / 'DowngradeBuild.cs'].decode('utf-8')
    assert '-exampleScenes' in kit_build and '-kitScenes' not in kit_build

    class Without(Pipeline):
        kit_editor_scripts = ()

    assert not any(pipeline.KIT_EDITOR_SCRIPTS in path.parents for path in Without().editor_scripts())


def test_editor_scripts_none(make_port):
    """A port with no unity/ scripts that takes none of the kit's gets nothing in its project, not even
    the folder's .meta."""
    make_port(ASSETS)

    class NoEditor(Pipeline):
        kit_editor_scripts = ()

    assert NoEditor().editor_scripts() == {}


def test_editor_scripts_need_the_names(make_port):
    make_port()  # no [assets]
    with pytest.raises(SystemExit, match=r'\[assets\]'):
        Pipeline().editor_scripts()


def test_kit_sources_are_rendered_into_work(make_port):
    root = make_port(ASSETS)
    staged = pipeline.source('compat/Helpers.cs')
    assert staged == root / 'work' / pipeline.KIT_STAGING / 'compat' / 'Helpers.cs'
    text = staged.read_text(encoding='utf-8')
    assert 'namespace ExampleCompat' in text and 'KitCompat' not in text
    # The port's own copy wins; 'kit:' takes the kit's beside it.
    own = root / 'tools' / 'downgrade' / 'compat' / 'Helpers.cs'
    own.parent.mkdir(parents=True)
    own.write_text('// remainder', encoding='utf-8')
    assert pipeline.source('compat/Helpers.cs') == own
    assert pipeline.source('kit:compat/Helpers.cs') == staged
    # Patches are the kit's own files, never rendered.
    patch = pipeline.source('patches/uscsandbox-swizzle.patch')
    assert patch == pipeline.assets.path('patches/uscsandbox-swizzle.patch')
    with pytest.raises(SystemExit, match='the kit has no'):
        pipeline.source('kit:compat/Nothing.cs')


def test_names_must_match_the_game(make_port):
    make_port(ASSETS + 'env = "OTHER"\n')
    with pytest.raises(SystemExit, match='env_prefix'):
        _ = Pipeline().names


def test_compat_name_and_scenes_from_the_names(make_port):
    make_port('[assets]\nprefix = "EX"\ngame_assembly = "Recovered.Example"\nenv = "EXAMPLE"\n')
    p = Pipeline()
    assert p.compat_name == 'EXCompat'  # not the slug's ExampleCompat
    assert p.scenes_option == '-exScenes'
    make_port(ASSETS + '[downgrade]\ncompat_name = "Other"\n')
    p = Pipeline()
    with pytest.raises(SystemExit, match='make them agree'):
        p.check_compat_name([pipeline.source('compat/Helpers.cs')])
    p.check_compat_name([Path('tools/downgrade/compat/Own.cs')])  # the port's own files: any name


def test_compile_units_get_their_defines(make_port, monkeypatch):
    root = make_port(ASSETS)
    commands = []
    monkeypatch.setattr(pipeline, 'compile_csharp', commands.append)
    monkeypatch.setattr(pipeline, 'mono_cecil', lambda: root / 'Mono.Cecil.dll')
    (root / 'Mono.Cecil.dll').write_bytes(b'cecil')

    class Port(Pipeline):
        compat_parts = ('kit:Compat2018.cs', 'kit:compat/Helpers.cs')
        compat_defines = ('VITAKIT_GC_SMALL_CAP',)
        rewriter_parts = ('kit:DowngradeAssemblies.cs', 'kit:rewriter/Redirect.cs')
        rewriter_defines = ('VITAKIT_OBSOLETE_AS_MISSING',)

    Port().compile_tools('2018.2.19f1', 'vita')
    compat, rewriter, stub, layout = (list(map(str, c)) for c in commands)
    assert '/define:VITAKIT_GC_SMALL_CAP' in compat and '/define:EXAMPLE_VITA' in compat
    assert '/define:VITAKIT_OBSOLETE_AS_MISSING' not in compat
    assert '/define:VITAKIT_OBSOLETE_AS_MISSING' in rewriter
    staging = str(root / 'work' / pipeline.KIT_STAGING)
    assert all(s.startswith(staging) for s in compat if s.endswith('.cs'))
    assert [s for s in rewriter if s.endswith('.cs')] == [
        str(root / 'work' / pipeline.KIT_STAGING / 'DowngradeAssemblies.cs'),
        str(root / 'work' / pipeline.KIT_STAGING / 'rewriter' / 'Redirect.cs'),
    ]
    assert stub[-1] == str(root / 'work' / pipeline.KIT_STAGING / 'StubAssembly.cs')
    assert layout[-1] == str(root / 'work' / pipeline.KIT_STAGING / 'SerializedLayout.cs')


def test_inputs_cover_the_kit_files(make_port):
    make_port(ASSETS)
    inputs = Pipeline().non_code_inputs()
    assert 'kit:unity/BuildUtil.cs' in inputs and 'kit:unity/DowngradeBuild.cs' in inputs
    assert 'kit:patches/uscsandbox-tiers.patch' in inputs
    make_port(ASSETS + '[downgrade]\nuscsandbox_patches = ["swizzle"]\n')
    inputs = Pipeline().non_code_inputs(Pipeline.project_sources)
    assert [k for k in inputs if k.startswith('kit:')] == ['kit:patches/uscsandbox-swizzle.patch']


def test_library_stubs(make_port, tmp_path, monkeypatch):
    """stubbed_libraries: every rewritten assembly but the stubbed ones gets StubAssembly --libraries."""
    make_port(ASSETS)
    calls = []

    def run(name, command, log_name=None, env=None):
        calls.append([str(c) for c in command])
        Path(command[2]).write_bytes(b'stubbed')

    def rewrite(name, command, log_path, **kwargs):
        Path(log_path).write_text('', encoding='utf-8')
        out = Path(command[2])
        out.mkdir()
        for stem in ('Game', 'Plugin', 'Steam'):
            (out / f'{stem}.dll').write_bytes(b'dll')
        return 0

    class Port(Pipeline):
        stubbed_on = {'vita': ['Steam']}  # noqa: RUF012
        stubbed_libraries = {'vita': ['steam_api64', 'InControlNative']}  # noqa: RUF012

        def compile_tools(self, version, platform):
            return tmp_path / 'C.dll', tmp_path / 'R.exe', []

    monkeypatch.setattr(common, 'run', run)
    monkeypatch.setattr(pipeline.progress, 'run', rewrite)
    Port().rewrite_assemblies(tmp_path, tmp_path / 'final', '2018.2.19f1', 'vita')
    stubbed = {Path(c[1]).stem: c[3:] for c in calls}
    assert stubbed['Steam'] == []
    assert stubbed['Game'] == stubbed['Plugin'] == ['--libraries', 'steam_api64,InControlNative']


def test_kit_clock(make_port, monkeypatch):
    root = make_port(ASSETS)
    runs = []

    def run(name, command, log, env=None, **kwargs):
        runs.append(([str(c) for c in command], env))
        built = root / 'work' / 'native' / 'clock'
        built.mkdir(parents=True, exist_ok=True)
        for file in ('ExampleClock.suprx', 'ExampleClock.suprx.b.suprx'):
            (built / file).write_bytes(b'prx')

    monkeypatch.setattr(pipeline.progress, 'run', run)

    class Port(Pipeline):
        native_plugins_built = {'clock': []}  # noqa: RUF012
        native_clock_sources = ('clock.c',)

    output = root / 'builds' / 'example-vita'
    Port().native_plugins(output)
    ((command, env),) = runs
    assert command[1] == str(pipeline.assets.path('native/clock/build.py'))
    assert command[2:] == ['--out', str(root / 'work' / 'native' / 'clock'), '--sources', 'clock.c']
    assert env['VITAKIT_PORT_ROOT'] == str(root)
    assert (output / 'Media' / 'Plugins' / 'ExampleClock.suprx.b.suprx').exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows junctions')
def test_refuse_links_allows_shared_work_junction_only(make_port, tmp_path):
    import _winapi

    root = make_port(
        '[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\nshared_work = true\n', root=tmp_path / 'wt'
    )
    shared = tmp_path / 'shared-work'
    (shared / 'proj').mkdir(parents=True)
    _winapi.CreateJunction(str(shared), str(root / 'work'))
    # work/ itself is the shared worktree junction: writing under work/proj is allowed.
    pipeline.refuse_links(root / 'work' / 'proj' / 'Assets')
    # A link *inside* work/ is still refused.
    (tmp_path / 'game').mkdir()
    _winapi.CreateJunction(str(tmp_path / 'game'), str(shared / 'proj' / 'Assets'))
    with pytest.raises(SystemExit, match='is a link'):
        pipeline.refuse_links(root / 'work' / 'proj' / 'Assets' / 'file')


def test_assetripper_hook_in_rip_stamp(make_port, tmp_path):
    make_port()
    game = tmp_path / 'game'
    (game / 'Game_Data').mkdir(parents=True)
    (game / 'Game_Data' / 'data').write_bytes(b'x')
    custom = tmp_path / 'AssetRipper.GUI.Free.exe'
    custom.write_bytes(b'custom-ripper')

    class CustomRipper(Pipeline):
        def assetripper(self):
            return custom

    assert CustomRipper().rip_stamp(game, '2018.2.19f1') != Pipeline().rip_stamp(game, '2018.2.19f1')


def test_pipeline_out_option(make_port, tmp_path, monkeypatch, capsys):
    make_port()
    seen = []

    class Custom(Pipeline):
        def check_game(self, game):
            pass

        def build_editor_free(self, version, out=None):
            seen.append(('build', version, out))

        def build(self, *args, **kwargs):
            seen.append(('editor-build', args))

    monkeypatch.setattr(pipeline, 'package_vita', lambda out: seen.append(('package', out)))
    out = tmp_path / 'custom-out'
    Custom().main(['build', '--out', str(out)])
    Custom().main(['package', '--out', str(out)])
    assert seen == [('build', '2018.2.19f1', out), ('package', out)]
    with pytest.raises(SystemExit):
        Custom().main(['build', '--unity', '--out', str(out)])
    assert '--out' in capsys.readouterr().err
    with pytest.raises(SystemExit):
        Custom().main(['build', '--version', '2018.2.21f1', '--out', str(out)])
    assert '--out' in capsys.readouterr().err
    with pytest.raises(SystemExit):
        Custom().main(['code', '--out', str(out)])
    assert '--out' in capsys.readouterr().err

    make_port('[setup]\nvita = "editor"\n')
    with pytest.raises(SystemExit):
        Custom().main(['build', '--out', str(out)])
    assert '--out' in capsys.readouterr().err
    assert all(kind != 'editor-build' for kind, *_ in seen)
