"""Unit tests for vitakit.builder.scene_edit and vitakit.builder.mesh_ops."""

import types

import numpy as np

from vitakit.builder import mesh_ops, scene, scene_edit, textures


def _empty_scene(tmp_path):
    p = tmp_path / 'Empty.unity'
    p.write_text(
        '%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n'
        '--- !u!1 &10\nGameObject:\n  m_Component:\n  - component: {fileID: 20}\n'
        '  m_Name: Root\n  m_Layer: 0\n  m_TagString: Untagged\n  m_IsActive: 1\n'
        '--- !u!4 &20\nTransform:\n  m_GameObject: {fileID: 10}\n'
        '  m_LocalRotation: {x: 0, y: 0, z: 0, w: 1}\n'
        '  m_LocalPosition: {x: 2, y: 3, z: 4}\n'
        '  m_LocalScale: {x: 1, y: 1, z: 1}\n'
        '  m_Children: []\n  m_Father: {fileID: 0}\n',
        encoding='utf-8',
    )
    sc = scene.Scene(p)
    info = scene.SceneInfo(index=0, path='Assets/Empty.unity', project=tmp_path, db=None, scenes=[])
    return scene_edit.SceneGraph(sc, info, types.SimpleNamespace(resolve=lambda _r, _f=None: None, assemblies={}))


def test_trs_roundtrip_and_reflection():
    q = scene_edit.euler_to_quat(15.0, -40.0, 25.0)
    ex, ey, ez = scene_edit.quat_to_euler_deg(q)
    q2 = scene_edit.euler_to_quat(ex, ey, ez)
    assert abs(sum(a * b for a, b in zip(q, q2, strict=True))) > 0.9999

    mat = scene_edit.compose_trs((1.5, -2.0, 3.25), q, (-2.0, 1.5, 0.75))
    pos, rot, scl = scene_edit.decompose_trs(mat)
    rebuilt = scene_edit.compose_trs(pos, rot, scl)
    assert scene_edit.matrices_same(rebuilt, mat)


def test_scene_graph_reparent_and_skew_detection(tmp_path):
    g = _empty_scene(tmp_path)
    child_go, child_tr = g.add_game_object('Child', parent_tr=20, local_pos=(1.0, 0.0, 0.0))
    assert g.active_in_hierarchy(child_go.file_id)
    assert g.hierarchy_path(child_tr.file_id) == 'Root/Child'

    # Reparenting to scene root preserves world position (2+1, 3, 4)
    assert g.set_parent(child_tr.file_id, 0, world_position_stays=True)
    w = g.world_matrix(child_tr.file_id, {})
    assert np.allclose(w[:3, 3], [3.0, 3.0, 4.0], atol=1e-5)

    # Skewed parent (non-uniform scale + rotated child) is detected by set_parent
    skew_go, skew_tr = g.add_game_object('Skew', parent_tr=0, local_scale=(2.0, 1.0, 1.0))
    rot45 = scene_edit.euler_to_quat(0.0, 0.0, 45.0)
    _, sub_tr = g.add_game_object('Sub', parent_tr=skew_tr.file_id, local_rot=rot45)
    assert not g.set_parent(sub_tr.file_id, 0, world_position_stays=True)

    dropped = g.destroy_go(skew_go.file_id)
    assert dropped == 1
    assert skew_go.file_id not in g.by_id


def test_mesh_release_extract_and_combine_with_negative_scale(tmp_path):
    g = _empty_scene(tmp_path)
    pos = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
    nrm = np.array([[0.0, 0.0, 1.0], [0.0, 0.0, 1.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    uv0 = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    rel = mesh_ops.make_mesh_release('Tri', pos, [[0, 1, 2]], normals=nrm, uv0=uv0)
    assert mesh_ops.mesh_channels_str(rel) == 'n0'
    ep, en, et, ec, eu0, eu1, subs, topos, ch = mesh_ops.mesh_extract_attrs(rel)
    assert np.allclose(ep, pos)
    assert np.allclose(en, nrm)
    assert et is None and ec is None and eu1 is None
    assert np.allclose(eu0, uv0)
    assert list(subs[0]) == [0, 1, 2]
    assert topos == [0] and ch == 'n0'

    # Combine one positive-scale and one negative-scale (mirrored) instance
    _, t1 = g.add_game_object('A', parent_tr=0, local_pos=(0.0, 0.0, 0.0))
    _, t2 = g.add_game_object('B', parent_tr=0, local_pos=(5.0, 0.0, 0.0), local_scale=(-1.0, 1.0, 1.0))
    mat_ref = {'fileID': '2100000', 'guid': 'a' * 32, 'type': 2}
    combined, mats, vcount, bcount = mesh_ops.combine_slot_meshes(
        'Merged',
        [(t1.file_id, rel, (None, 1), 0, mat_ref), (t2.file_id, rel, (None, 1), 0, mat_ref)],
        np.eye(4, dtype=np.float64),
        'n0',
        {},
        {},
        g,
    )
    assert vcount == 6 and bcount > 0 and len(mats) == 1
    c_subs = mesh_ops.mesh_submesh_triangles(combined)
    # First triangle keeps winding (0,1,2), mirrored triangle flips to (3,5,4)
    assert list(c_subs[0]) == [0, 1, 2, 3, 5, 4]


def test_atlas_texture_and_sampling_and_shader_queue():
    rgba = np.zeros((16, 32, 4), dtype=np.uint8)
    rgba[:, :, 0] = 200
    rgba[:, :, 3] = 255
    t1, b1 = mesh_ops.make_atlas_texture_release('AtlasRGB', rgba, alpha=False, filter_mode=1)
    assert t1['m_TextureFormat'] == textures.DXT1 and len(b1) == (32 * 16) // 2
    t5, b5 = mesh_ops.make_atlas_texture_release('AtlasRGBA', rgba, alpha=True, filter_mode=0)
    assert t5['m_TextureFormat'] == textures.DXT5 and len(b5) == 32 * 16

    src = (rgba.astype(np.float32) / 255.0, True, True, False, 1)
    sampled = mesh_ops.sample_source_grid(src, np.array([[0.5]]), np.array([[0.5]]))
    assert np.allclose(sampled[0, 0], [200 / 255.0, 0.0, 0.0, 1.0], atol=1e-4)

    assert mesh_ops.parse_shader_queue('Tags { "Queue"="AlphaTest+5" }') == 2455
    assert mesh_ops.parse_shader_queue('Tags { "Queue"="Transparent-10" }') == 2990
    assert mesh_ops.parse_shader_queue('Shader "Test" {}') == 2000
    assert mesh_ops.material_float({'m_Floats': {'_Depth': '-1.5'}}, '_Depth') == -1.5
    assert mesh_ops.material_float({'m_Floats': [('_Depth', 2.0)]}, '_Depth') == 2.0
