"""Tests for 3D assets, typehash structs, AudioMixer defaults, AnimatorController transitions,
prefab expansion, and scene hooks."""

import types

import pytest

from vitakit.builder import (
    animation,
    assets,
    build,
    check_levels,
    classes,
    convert,
    hooks,
    layout,
    mixer,
    options,
    paths,
    references,
    scene,
    shader_object,
    typehash,
    unityyaml,
)


def test_typehash_engine_structs_and_sub4_arrays():
    base = typehash.editor_base(convert.VERSION)
    model = {
        'k': 'struct',
        't': 'Sample',
        'full': 'Sample',
        'fields': [
            {'n': 'flags', 'node': {'k': 'array', 'e': {'k': 'prim', 't': 'UInt8', 'size': 1}}},
            {'n': 'bits', 'node': {'k': 'array', 'e': {'k': 'prim', 't': 'bool', 'size': 1}}},
            {'n': 'ints', 'node': {'k': 'array', 'e': {'k': 'prim', 't': 'int', 'size': 4}}},
            {'n': 'res', 'node': {'k': 'struct', 't': 'Vector2Int', 'full': 'UnityEngine.Vector2Int', 'fields': []}},
            {'n': 'mat', 'node': {'k': 'struct', 't': 'Matrix4x4', 'full': 'UnityEngine.Matrix4x4', 'fields': []}},
            {'n': 'box', 'node': {'k': 'struct', 't': 'Bounds', 'full': 'UnityEngine.Bounds', 'fields': []}},
        ],
    }
    nodes = typehash.build(base, model)
    by_name = {n['m_Name']: n for n in nodes[len(base) :]}
    assert by_name['flags']['m_MetaFlag'] == typehash.ALIGN
    assert by_name['bits']['m_MetaFlag'] == typehash.ALIGN
    assert by_name['ints']['m_MetaFlag'] == 0
    assert (by_name['res']['m_Type'], by_name['res']['m_ByteSize']) == ('int2_storage', 8)
    assert (by_name['mat']['m_Type'], by_name['mat']['m_ByteSize']) == ('Matrix4x4f', 64)
    assert (by_name['box']['m_Type'], by_name['box']['m_ByteSize']) == ('AABB', 24)
    assert by_name['m_Center']['m_Type'] == 'Vector3f'
    assert by_name['m_Extent']['m_Type'] == 'Vector3f'
    assert len(typehash.type_hash(nodes)) == 16


def test_options_accepts_texture_resize_importer():
    assert options.load({'texture_resize': 'importer'})['texture_resize'] == 'importer'


def test_mesh_fixup_clears_keep_flags_without_flag_bit():
    d = {'m_MeshUsageFlags': 0, 'm_KeepVertices': True, 'm_KeepIndices': True}
    classes.fixup(43, d, None, None, None)
    assert d['m_KeepVertices'] is False and d['m_KeepIndices'] is False
    d2 = {'m_MeshUsageFlags': 52, 'm_KeepVertices': False, 'm_KeepIndices': False}
    classes.fixup(43, d2, None, None, None)
    assert d2['m_KeepVertices'] is True and d2['m_KeepIndices'] is True


def test_render_settings_copies_lighting_data_probe_and_skybox(tmp_path):
    scene_dir = tmp_path / 'Assets' / 'Scenes'
    lda_dir = scene_dir / 'Intro'
    lda_dir.mkdir(parents=True)
    lda_guid = 'a' * 32
    cube_guid = 'b' * 32
    (lda_dir / 'LightingData.asset').write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n--- !u!1120 &112000000\nLightingDataAsset:\n'
        '  m_BakedAmbientProbeInLinear:\n    sh[ 0]: 0.5\n    sh[ 1]: -0.25\n'
        f'  m_BakedReflectionProbeCubemaps:\n  - {{fileID: 8900000, guid: {cube_guid}, type: 3}}\n',
        encoding='utf-8',
    )
    (lda_dir / 'LightingData.asset.meta').write_text(f'fileFormatVersion: 2\nguid: {lda_guid}\n', encoding='utf-8')
    sc_path = scene_dir / 'Intro.unity'
    sc_path.write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!104 &1\nRenderSettings:\n  m_AmbientMode: 0\n'
        '--- !u!157 &2\nLightmapSettings:\n'
        f'  m_LightingDataAsset: {{fileID: 112000000, guid: {lda_guid}, type: 2}}\n',
        encoding='utf-8',
    )
    sc = scene.Scene(sc_path)
    proj = classes.Project(tmp_path)
    d = {'m_AmbientProbe': {}, 'm_GeneratedSkyboxReflection': {'m_FileID': 0, 'm_PathID': 0}}
    ctx = types.SimpleNamespace(pptr=lambda ref, _n: {'m_FileID': 1, 'm_PathID': int(ref['fileID'])})
    classes.fixup(104, d, sc.docs[0], proj, sc, ctx)
    assert d['m_AmbientProbe'] == {'sh[ 0]': 0.5, 'sh[ 1]': -0.25}
    assert d['m_GeneratedSkyboxReflection'] == {'m_FileID': 1, 'm_PathID': 8900000}


def test_mixer_defaults_missing_group_volume_and_pitch():
    text = (
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!241 &24100000\nAudioMixerController:\n  m_Name: Reverb\n  m_MasterGroup: {fileID: 24300002}\n'
        '  m_Snapshots:\n  - {fileID: 24500008}\n  m_StartSnapshot: {fileID: 24500008}\n  m_ExposedParameters: []\n'
        '--- !u!243 &24300002\nAudioMixerGroupController:\n  m_Name: Master\n'
        '  m_GroupID: 00000000000000000000000000000001\n  m_Children: []\n'
        '  m_Volume: 00000000000000000000000000000002\n  m_Pitch: 00000000000000000000000000000003\n'
        '  m_Effects: []\n  m_Mute: 0\n  m_Solo: 0\n  m_BypassEffects: 0\n'
        '--- !u!245 &24500008\nAudioMixerSnapshotController:\n  m_Name: Snapshot\n'
        '  m_SnapshotID: 00000000000000000000000000000004\n  m_FloatValues: {}\n'
    )
    docs = {d.file_id: d for d in unityyaml.documents(text)}
    a = assets.Asset('0' * 32, 'Reverb.mixer', '.mixer')
    a.__dict__['docs'] = docs
    out = mixer.constant(docs[24100000], a)
    assert out['snapshots'][0]['values'] == [0.0, 1.0]


def test_animator_controller_bakes_state_transitions():
    text = (
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!91 &9100000\nAnimatorController:\n  m_Name: WalkRun\n  m_AnimatorParameters: []\n'
        '  m_AnimatorLayers:\n  - m_Name: Base Layer\n    m_StateMachine: {fileID: 1107001}\n'
        '    m_Mask: {fileID: 0}\n    m_Motions: []\n    m_Behaviours: []\n    m_BlendingMode: 0\n'
        '    m_DefaultWeight: 0\n    m_IKPass: 0\n    m_SyncedLayerAffectsTiming: 0\n'
        '--- !u!1107 &1107001\nAnimatorStateMachine:\n  m_Name: Walking\n'
        '  m_ChildStates:\n  - m_State: {fileID: 1102001}\n  - m_State: {fileID: 1102002}\n'
        '  m_DefaultState: {fileID: 1102001}\n'
        '--- !u!1102 &1102001\nAnimatorState:\n  m_Name: Idle\n  m_Speed: 1\n  m_CycleOffset: 0\n'
        '  m_Transitions:\n  - {fileID: 1101001}\n  m_Motion: {fileID: 0}\n  m_WriteDefaultValues: 1\n'
        '--- !u!1102 &1102002\nAnimatorState:\n  m_Name: Walk\n  m_Speed: 1\n  m_CycleOffset: 0\n'
        '  m_Transitions: []\n  m_Motion: {fileID: 0}\n  m_WriteDefaultValues: 1\n'
        '--- !u!1101 &1101001\nAnimatorStateTransition:\n  m_Name: \n  m_Conditions: []\n'
        '  m_DstState: {fileID: 1102002}\n  m_Mute: 0\n  m_Solo: 0\n  m_IsExit: 0\n'
        '  m_TransitionDuration: 0.25\n  m_TransitionOffset: 0\n  m_ExitTime: 0.75\n'
        '  m_HasExitTime: 1\n  m_HasFixedDuration: 1\n  m_InterruptionSource: 0\n'
        '  m_OrderedInterruption: 1\n  m_CanTransitionToSelf: 1\n'
    )
    docs = {d.file_id: d for d in unityyaml.documents(text)}
    a = assets.Asset('0' * 32, 'WalkRun.controller', '.controller')
    a.__dict__['docs'] = docs
    out = animation.controller(docs[9100000], None, a, types.SimpleNamespace(by_guid={}))
    sm = out['m_Controller']['m_StateMachineArray'][0]['data']
    trs = sm['m_StateConstantArray'][0]['data']['m_TransitionConstantArray']
    assert len(trs) == 1
    assert trs[0]['data']['m_DestinationState'] == 1
    tos = dict(out['m_TOS'])
    assert tos[animation.crc32('Idle -> Walk')] == 'Idle -> Walk'
    assert tos[animation.crc32('Walking.Idle -> Walking.Walk')] == 'Walking.Idle -> Walking.Walk'
    assert out['m_ControllerSize'] == animation.CONTROLLER_BASE + 2 * animation.STATE_SIZE + animation.TRANSITION_SIZE


def test_prefab_instance_expansion_and_synthetic_scene_objects(tmp_path):
    prefab_guid = 'c' * 32
    assets_dir = tmp_path / 'Assets'
    assets_dir.mkdir()
    (assets_dir / 'Hero.prefab').write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1001 &100100000\nPrefab:\n  m_RootGameObject: {fileID: 10}\n  m_IsPrefabAsset: 1\n'
        '--- !u!1 &10\nGameObject:\n  m_Component:\n  - component: {fileID: 20}\n  m_Name: Hero\n  m_IsActive: 0\n'
        '--- !u!4 &20\nTransform:\n  m_GameObject: {fileID: 10}\n  m_LocalPosition: {x: 1, y: 2, z: 3}\n'
        '  m_Children: []\n  m_Father: {fileID: 0}\n',
        encoding='utf-8',
    )
    (assets_dir / 'Hero.prefab.meta').write_text(f'fileFormatVersion: 2\nguid: {prefab_guid}\n', encoding='utf-8')
    sc_path = assets_dir / 'HeroScene.unity'
    sc_path.write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1001 &1000000001\nPrefab:\n  m_Modification:\n    m_TransformParent: {fileID: 0}\n'
        '    m_Modifications:\n'
        f'    - target: {{fileID: 10, guid: {prefab_guid}, type: 2}}\n      propertyPath: m_Name\n'
        '      value: Hero(Clone)\n      objectReference: {fileID: 0}\n'
        f'    - target: {{fileID: 20, guid: {prefab_guid}, type: 2}}\n      propertyPath: m_LocalPosition.x\n'
        '      value: 0\n      objectReference: {fileID: 0}\n'
        '    m_RemovedComponents: []\n'
        f'  m_SourcePrefab: {{fileID: 100100000, guid: {prefab_guid}, type: 2}}\n  m_IsPrefabAsset: 0\n',
        encoding='utf-8',
    )
    sc = scene.Scene(sc_path, project=tmp_path)
    go = next(d for d in sc.docs if d.class_id == 1)
    tr = next(d for d in sc.docs if d.class_id == 4)
    assert go.fields['m_Name'] == 'Hero(Clone)'
    assert go.fields['m_IsActive'] == '0'
    assert tr.fields['m_LocalPosition']['x'] == '0'
    assert int(tr.fields['m_GameObject']['fileID']) == go.file_id

    mesh_fid = sc.add_synthetic(43, {'m_Name': 'Baked', 'm_Ref': {'fileID': go.file_id}})
    objs = sc.objects()
    assert any(o.doc.file_id == mesh_fid and o.doc.class_id == 43 for o in objs)
    ctx = types.SimpleNamespace(pptr=lambda ref, _n: {'m_FileID': 0, 'm_PathID': int(ref['fileID']) + 100})
    resolved = build.resolve_synthetic_pptrs(sc.synthetic[mesh_fid].data, ctx)
    assert resolved['m_Ref']['m_PathID'] == go.file_id + 100


def test_extra_scenes_hook(tmp_path):
    ps = tmp_path / 'ProjectSettings'
    ps.mkdir()
    (ps / 'EditorBuildSettings.asset').write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n--- !u!1045 &1\nEditorBuildSettings:\n'
        '  m_Scenes:\n  - enabled: 1\n    path: Assets/A.unity\n',
        encoding='utf-8',
    )
    try:
        hooks.reset()
        hooks._loaded = True
        hooks.register('extra_scenes', lambda _proj: ['Assets/Extra.unity'])
        scenes = layout.build_scenes(tmp_path)
        assert [s['path'] for s in scenes] == ['Assets/A.unity', 'Assets/Extra.unity']
    finally:
        hooks.reset()
        hooks.load()


def test_shader_shorthand_exclusions():
    orig = dict(shader_object.SHORTHANDS)
    try:
        shader_object.SHORTHANDS['multi_compile_fwdbase'] = [
            ['DIRECTIONAL'],
            [None, 'LIGHTMAP_ON'],
            [None, 'VERTEXLIGHT_ON'],
        ]
        got = shader_object.directive_sets('multi_compile_fwdbase', ['nolightmap', 'novertexlight'])
        assert got == [['DIRECTIONAL'], [None], [None]]
    finally:
        shader_object.SHORTHANDS.clear()
        shader_object.SHORTHANDS.update(orig)


def test_prefab_stripped_proxies_array_size_removed_and_parenting(tmp_path):
    prefab_guid = 'd' * 32
    assets_dir = tmp_path / 'Assets'
    assets_dir.mkdir()
    (assets_dir / 'Prop.prefab').write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1001 &100100000\nPrefab:\n  m_RootGameObject: {fileID: 10}\n  m_IsPrefabAsset: 1\n'
        '--- !u!1 &10\nGameObject:\n  m_Component:\n  - component: {fileID: 20}\n  - component: {fileID: 30}\n'
        '  - component: {fileID: 40}\n  m_Name: Prop\n  m_IsActive: 1\n'
        '--- !u!4 &20\nTransform:\n  m_GameObject: {fileID: 10}\n  m_Children: []\n  m_Father: {fileID: 0}\n'
        '--- !u!23 &30\nMeshRenderer:\n  m_GameObject: {fileID: 10}\n'
        '  m_Materials:\n  - {fileID: 1}\n  - {fileID: 2}\n  - {fileID: 3}\n'
        '--- !u!65 &40\nBoxCollider:\n  m_GameObject: {fileID: 10}\n',
        encoding='utf-8',
    )
    (assets_dir / 'Prop.prefab.meta').write_text(f'fileFormatVersion: 2\nguid: {prefab_guid}\n', encoding='utf-8')
    sc_path = assets_dir / 'Level.unity'
    sc_path.write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1 &100\nGameObject:\n  m_Component:\n  - component: {fileID: 101}\n  m_Name: Holder\n'
        '--- !u!4 &101\nTransform:\n  m_GameObject: {fileID: 100}\n  m_Children:\n  - {fileID: 777}\n'
        '  m_Father: {fileID: 0}\n'
        '--- !u!114 &102\nMonoBehaviour:\n  m_GameObject: {fileID: 100}\n  targetTransform: {fileID: 777}\n'
        '  targetRenderer: {fileID: 888}\n'
        '--- !u!4 &777 stripped\nTransform:\n'
        f'  m_CorrespondingSourceObject: {{fileID: 20, guid: {prefab_guid}, type: 2}}\n'
        '  m_PrefabInternal: {fileID: 500}\n'
        '--- !u!23 &888 stripped\nMeshRenderer:\n'
        f'  m_CorrespondingSourceObject: {{fileID: 30, guid: {prefab_guid}, type: 2}}\n'
        '  m_PrefabInternal: {fileID: 500}\n'
        '--- !u!1001 &500\nPrefab:\n  m_Modification:\n    m_TransformParent: {fileID: 101}\n'
        '    m_Modifications:\n'
        f'    - target: {{fileID: 30, guid: {prefab_guid}, type: 2}}\n'
        '      propertyPath: m_Materials.Array.size\n      value: 1\n      objectReference: {fileID: 0}\n'
        '    m_RemovedComponents:\n'
        f'    - {{fileID: 40, guid: {prefab_guid}, type: 2}}\n'
        f'  m_SourcePrefab: {{fileID: 100100000, guid: {prefab_guid}, type: 2}}\n  m_IsPrefabAsset: 0\n',
        encoding='utf-8',
    )
    sc = scene.Scene(sc_path, project=tmp_path)
    # Stripped proxy IDs are preserved as the expanded objects' fileIDs and no stripped docs remain.
    assert not any(d.stripped for d in sc.docs)
    assert sc.by_id[777].class_id == 4
    assert sc.by_id[888].class_id == 23
    # Parenting did not duplicate the existing child entry in m_Children.
    assert [int(c['fileID']) for c in sc.by_id[101].fields['m_Children']] == [777]
    assert int(sc.by_id[777].fields['m_Father']['fileID']) == 101
    # Array.size shrunk m_Materials cleanly.
    assert sc.by_id[888].fields['m_Materials'] == [{'fileID': '1'}]
    # Removed component was stripped from both docs and GameObject.m_Component.
    assert not any(d.class_id == 65 for d in sc.docs)
    prop_go = sc.by_id[int(sc.by_id[777].fields['m_GameObject']['fileID'])]
    assert len(prop_go.fields['m_Component']) == 2


def test_prefab_nested_expansion_and_cycle_detection(tmp_path):
    inner_guid = 'e' * 32
    outer_guid = 'f' * 32
    assets_dir = tmp_path / 'Assets'
    assets_dir.mkdir()
    (assets_dir / 'Inner.prefab').write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1001 &100100000\nPrefab:\n  m_RootGameObject: {fileID: 10}\n  m_IsPrefabAsset: 1\n'
        '--- !u!1 &10\nGameObject:\n  m_Component:\n  - component: {fileID: 20}\n  m_Name: InnerLeaf\n'
        '--- !u!4 &20\nTransform:\n  m_GameObject: {fileID: 10}\n  m_Children: []\n  m_Father: {fileID: 0}\n',
        encoding='utf-8',
    )
    (assets_dir / 'Inner.prefab.meta').write_text(f'fileFormatVersion: 2\nguid: {inner_guid}\n', encoding='utf-8')
    (assets_dir / 'Outer.prefab').write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1001 &100100000\nPrefab:\n  m_RootGameObject: {fileID: 10}\n  m_IsPrefabAsset: 1\n'
        '--- !u!1 &10\nGameObject:\n  m_Component:\n  - component: {fileID: 20}\n  m_Name: OuterRoot\n'
        '--- !u!4 &20\nTransform:\n  m_GameObject: {fileID: 10}\n  m_Children: []\n  m_Father: {fileID: 0}\n'
        '--- !u!1001 &30\nPrefab:\n  m_Modification:\n    m_TransformParent: {fileID: 20}\n'
        '    m_Modifications: []\n    m_RemovedComponents: []\n'
        f'  m_SourcePrefab: {{fileID: 100100000, guid: {inner_guid}, type: 2}}\n  m_IsPrefabAsset: 0\n',
        encoding='utf-8',
    )
    (assets_dir / 'Outer.prefab.meta').write_text(f'fileFormatVersion: 2\nguid: {outer_guid}\n', encoding='utf-8')
    sc_path = assets_dir / 'Nested.unity'
    sc_path.write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1001 &500\nPrefab:\n  m_Modification:\n    m_TransformParent: {fileID: 0}\n'
        '    m_Modifications: []\n    m_RemovedComponents: []\n'
        f'  m_SourcePrefab: {{fileID: 100100000, guid: {outer_guid}, type: 2}}\n  m_IsPrefabAsset: 0\n',
        encoding='utf-8',
    )
    sc = scene.Scene(sc_path, project=tmp_path)
    go_names = {d.fields['m_Name'] for d in sc.docs if d.class_id == 1}
    assert go_names == {'OuterRoot', 'InnerLeaf'}

    # Cycle detection raises ValueError instead of recursing forever.
    (assets_dir / 'Inner.prefab').write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1001 &100100000\nPrefab:\n  m_RootGameObject: {fileID: 10}\n  m_IsPrefabAsset: 1\n'
        '--- !u!1001 &30\nPrefab:\n  m_Modification:\n    m_TransformParent: {fileID: 0}\n'
        f'  m_SourcePrefab: {{fileID: 100100000, guid: {outer_guid}, type: 2}}\n  m_IsPrefabAsset: 0\n',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='Prefab cycle'):
        scene.Scene(sc_path, project=tmp_path)


def test_scene_rejects_explicit_file_id_collisions(tmp_path):
    sc_path = tmp_path / 'Simple.unity'
    sc_path.write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n--- !u!1 &10\nGameObject:\n  m_Name: Root\n',
        encoding='utf-8',
    )
    sc = scene.Scene(sc_path)
    with pytest.raises(ValueError, match='file_id 10'):
        sc.add_doc(1, 'GameObject', {'m_Name': 'Dup'}, file_id=10)
    with pytest.raises(ValueError, match='file_id 10'):
        sc.add_synthetic(43, {'m_Name': 'Dup'}, file_id=10)
    syn_id = sc.add_synthetic(43, {'m_Name': 'MeshA'}, file_id=50)
    assert syn_id == 50
    with pytest.raises(ValueError, match='file_id 50'):
        sc.add_doc(1, 'GameObject', {'m_Name': 'DupSyn'}, file_id=50)
    with pytest.raises(ValueError, match='file_id 50'):
        sc.add_synthetic(43, {'m_Name': 'DupSyn2'}, file_id=50)


def test_yaml_refs_traverses_tuples_for_synthetic_materials():
    tex_guid = '1' * 32
    mat_data = {
        'm_Name': 'BakedMat',
        'm_SavedProperties': {
            'm_TexEnvs': [('_MainTex', {'m_Texture': {'fileID': 2800000, 'guid': tex_guid, 'type': 3}})],
        },
    }
    found = []
    references.yaml_refs(mat_data, found)
    assert found == [(tex_guid, 2800000)]


def test_check_levels_runs_process_scene_and_signatures_synthetic(tmp_path, monkeypatch):
    assets_dir = tmp_path / 'Assets'
    assets_dir.mkdir()
    (assets_dir / 'S.unity').write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n--- !u!104 &1\nRenderSettings:\n  m_AmbientMode: 0\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(paths, 'PROJECT', tmp_path)
    seen_info = []

    def proc(sc, info):
        seen_info.append(info)
        sc.add_synthetic(43, {'m_Name': 'BakedMesh'})

    sentinel_db = object()
    entries = [{'path': 'Assets/S.unity', 'enabled': True}]
    try:
        hooks.reset()
        hooks._loaded = True
        hooks.register('process_scene', proc)
        sc = check_levels.load_scene(0, entries, db=sentinel_db)
        assert len(seen_info) == 1
        assert seen_info[0].index == 0
        assert seen_info[0].path == 'Assets/S.unity'
        assert seen_info[0].project == tmp_path
        assert seen_info[0].db is sentinel_db
        assert seen_info[0].scenes == entries
        objs = sc.objects()
        sigs = check_levels.yaml_signatures(objs, lambda _r: ('', ''))
        assert (43, 'BakedMesh', 0) in sigs.values()
        assert (104, '', 0) in sigs.values()
    finally:
        hooks.reset()
        hooks.load()
