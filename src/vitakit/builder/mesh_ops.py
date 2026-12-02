"""Generic Unity 2018.2 Mesh, Material, Shader, and DXT1/DXT5 atlas utilities for process_scene hooks."""

import re
from pathlib import Path

import numpy as np

from . import convert, shader_object, textures
from .scene_edit import as_int

_CHANNEL_FMT_SIZE = {0: 4, 1: 2, 2: 1, 3: 1, 4: 2, 5: 2, 6: 1, 7: 1, 8: 2, 9: 2, 10: 4, 11: 4}
_QUEUE_BASE = {'Background': 1000, 'Geometry': 2000, 'AlphaTest': 2450, 'Transparent': 3000, 'Overlay': 4000}


class _IdentityPptrCtx:
    def pptr(self, ref, _node):
        return dict(ref)


def mesh_key(ref):
    """Canonical (guid_or_None, fileID) key for a YAML/release PPtr dict, or None if null."""
    if not isinstance(ref, dict):
        return None
    fid = int(ref.get('fileID', 0))
    if not fid:
        return None
    guid = ref.get('guid')
    return (guid if guid and guid != '0' * 32 else None, fid)


def load_mesh_release(g, key, cache: dict):
    """Return a release-format Mesh dict (class 43) for a scene-local synthetic or project YAML mesh."""
    if key in cache:
        return cache[key]
    guid, fid = key
    if guid is None:
        syn = g.sc.synthetic.get(fid)
        rel = syn.data if syn is not None and syn.class_id == 43 else None
    else:
        asset = g.info.db.by_guid.get(guid)
        if asset is None or not asset.is_yaml or asset.classes.get(fid) != 43:
            rel = None
        else:
            doc = asset.docs.get(fid)
            if doc is None:
                rel = None
            else:
                rel, _ = convert.convert(43, doc.fields, _IdentityPptrCtx())
                keep = bool(int(rel.get('m_MeshUsageFlags', 0)) & 0x20)
                rel['m_KeepVertices'] = keep
                rel['m_KeepIndices'] = keep
    cache[key] = rel
    return rel


def mesh_streams(vd: dict):
    """Split m_VertexData into per-stream (stream_id, stride, u8_NxS) arrays and position channel info."""
    vcount = int(vd['m_VertexCount'])
    channels = vd['m_Channels']
    raw = bytes(vd['m_DataSize'])
    strides: dict[int, int] = {}
    pos_ch = None
    for idx, ch in enumerate(channels):
        dim = int(ch['dimension']) & 0xF
        if dim == 0:
            continue
        stream = int(ch['stream'])
        off = int(ch['offset'])
        fmt = int(ch['format'])
        size = dim * _CHANNEL_FMT_SIZE.get(fmt, 4)
        strides[stream] = max(strides.get(stream, 0), off + size)
        if idx == 0:
            pos_ch = (stream, off, fmt, dim)
    if not strides or pos_ch is None:
        return [], None
    streams = []
    pos = 0
    for s in sorted(strides):
        stride = strides[s]
        if len(strides) == 1 and vcount and len(raw) == vcount * stride:
            chunk = raw
        else:
            if pos % 16:
                pos += 16 - (pos % 16)
            chunk = raw[pos : pos + vcount * stride]
            pos += vcount * stride
        arr = (
            np.frombuffer(chunk, dtype=np.uint8).reshape(vcount, stride).copy()
            if vcount
            else np.zeros((0, stride), dtype=np.uint8)
        )
        streams.append((s, stride, arr))
    return streams, pos_ch


def pack_streams(streams) -> bytes:
    out = bytearray()
    for i, (_s, _stride, arr) in enumerate(streams):
        if i and len(out) % 16:
            out.extend(b'\x00' * (16 - (len(out) % 16)))
        out.extend(np.ascontiguousarray(arr, dtype=np.uint8).tobytes())
    return bytes(out)


def mesh_positions(streams, pos_ch):
    stream_id, off, fmt, dim = pos_ch
    arr = next(a for s, _st, a in streams if s == stream_id)
    if len(arr) == 0:
        return np.zeros((0, 3), dtype=np.float32)
    if fmt == 0 and dim >= 3:
        return np.frombuffer(np.ascontiguousarray(arr[:, off : off + 12]).tobytes(), dtype='<f4').reshape(-1, 3).copy()
    if fmt == 1 and dim >= 3:
        return (
            np.frombuffer(np.ascontiguousarray(arr[:, off : off + 6]).tobytes(), dtype='<f2')
            .reshape(-1, 3)
            .astype(np.float32)
        )
    return None


def mesh_submesh_triangles(rel: dict) -> list[np.ndarray]:
    """Return list of (N,) int32 triangle index arrays, one per submesh (empty for non-triangle topology)."""
    idx_raw = bytes(rel['m_IndexBuffer'])
    fmt = int(rel.get('m_IndexFormat', 0))
    elem = 4 if fmt else 2
    dtype = '<u4' if fmt else '<u2'
    out = []
    for sub in rel['m_SubMeshes']:
        if int(sub.get('topology', 0)) != 0:
            out.append(np.zeros(0, dtype=np.int32))
            continue
        fb = int(sub['firstByte'])
        cnt = int(sub['indexCount'])
        base_v = int(sub.get('baseVertex', 0))
        arr = np.frombuffer(idx_raw[fb : fb + cnt * elem], dtype=dtype).astype(np.int32)
        if base_v:
            arr = arr + base_v
        out.append(arr)
    return out


def rebuild_mesh_release(base_rel: dict, streams, pos_ch, positions: np.ndarray, submesh_tris: list) -> dict:
    """Clone base_rel with updated stream arrays, positions and submesh triangle index arrays."""
    vcount = len(positions)
    stream_id, off, fmt, _dim = pos_ch
    for s, _st, arr in streams:
        if s == stream_id and vcount:
            if fmt == 0:
                arr[:, off : off + 12] = np.ascontiguousarray(positions, dtype='<f4').view(np.uint8).reshape(vcount, 12)
            elif fmt == 1:
                arr[:, off : off + 6] = np.ascontiguousarray(positions, dtype='<f2').view(np.uint8).reshape(vcount, 6)
    index_format = 1 if vcount > 65535 else 0
    idx_dtype = '<u4' if index_format else '<u2'
    idx_bytes = bytearray()
    sub_dicts = []
    for sub_orig, tris in zip(base_rel['m_SubMeshes'], submesh_tris, strict=True):
        arr = np.asarray(tris, dtype=idx_dtype)
        first_byte = len(idx_bytes)
        idx_bytes.extend(arr.tobytes())
        if len(tris):
            pts = positions[np.asarray(tris, dtype=np.int64)]
            lo, hi = pts.min(axis=0), pts.max(axis=0)
            center = ((lo + hi) * 0.5).astype(np.float32)
            extent = ((hi - lo) * 0.5).astype(np.float32)
            first_v = int(arr.min())
            vert_span = int(arr.max()) - first_v + 1
        else:
            center = extent = np.zeros(3, dtype=np.float32)
            first_v = vert_span = 0
        sub_dicts.append(
            {
                'firstByte': first_byte,
                'indexCount': len(tris),
                'topology': int(sub_orig.get('topology', 0)),
                'baseVertex': 0,
                'firstVertex': first_v,
                'vertexCount': vert_span,
                'localAABB': {
                    'm_Center': {'x': float(center[0]), 'y': float(center[1]), 'z': float(center[2])},
                    'm_Extent': {'x': float(extent[0]), 'y': float(extent[1]), 'z': float(extent[2])},
                },
            }
        )
    if vcount:
        lo, hi = positions.min(axis=0), positions.max(axis=0)
        center = ((lo + hi) * 0.5).astype(np.float32)
        extent = ((hi - lo) * 0.5).astype(np.float32)
    else:
        center = extent = np.zeros(3, dtype=np.float32)
    out = dict(base_rel)
    out['m_SubMeshes'] = sub_dicts
    out['m_IndexFormat'] = index_format
    out['m_IndexBuffer'] = list(idx_bytes)
    out['m_VertexData'] = {
        'm_VertexCount': vcount,
        'm_Channels': [dict(c) for c in base_rel['m_VertexData']['m_Channels']],
        'm_DataSize': pack_streams(streams),
    }
    out['m_LocalAABB'] = {
        'm_Center': {'x': float(center[0]), 'y': float(center[1]), 'z': float(center[2])},
        'm_Extent': {'x': float(extent[0]), 'y': float(extent[1]), 'z': float(extent[2])},
    }
    return out


def _decode_channel(streams, ch, dim_wanted: int):
    dim = int(ch['dimension']) & 0xF
    if dim == 0:
        return None
    stream_id = int(ch['stream'])
    off = int(ch['offset'])
    fmt = int(ch['format'])
    arr = next((a for s, _st, a in streams if s == stream_id), None)
    if arr is None:
        return None
    n = len(arr)
    if n == 0:
        return np.zeros((0, dim_wanted), dtype=np.uint8 if fmt == 2 else np.float32)
    fsize = _CHANNEL_FMT_SIZE.get(fmt, 4)
    raw = np.ascontiguousarray(arr[:, off : off + dim * fsize]).tobytes()
    if fmt == 0:
        vals = np.frombuffer(raw, dtype='<f4').reshape(n, dim)
        return vals[:, :dim_wanted].copy()
    if fmt == 1:
        vals = np.frombuffer(raw, dtype='<f2').reshape(n, dim).astype(np.float32)
        return vals[:, :dim_wanted].copy()
    if fmt == 2:
        vals = np.frombuffer(raw, dtype=np.uint8).reshape(n, dim)
        return vals[:, :dim_wanted].copy()
    return None


def mesh_channels_str(rel: dict) -> str:
    """Compact signature string of present vertex channels ('ntc0123')."""
    chs = rel['m_VertexData']['m_Channels']

    def has(idx: int) -> bool:
        return idx < len(chs) and (int(chs[idx]['dimension']) & 0xF) > 0

    return (
        ('n' if has(1) else '')
        + ('t' if has(2) else '')
        + ('c' if has(3) else '')
        + ('0' if has(4) else '')
        + ('1' if has(5) else '')
        + ('2' if has(6) else '')
        + ('3' if has(7) else '')
    )


def mesh_extract_attrs(rel: dict):
    """Extract (positions, normals, tangents, colors_u8, uv0, uv1, submesh_tris, submesh_topos, channels_str)."""
    vd = rel['m_VertexData']
    streams, _pos_ch = mesh_streams(vd)
    chs = vd['m_Channels']
    pos = _decode_channel(streams, chs[0], 3) if len(chs) > 0 else None
    nrm = _decode_channel(streams, chs[1], 3) if len(chs) > 1 else None
    tan = _decode_channel(streams, chs[2], 4) if len(chs) > 2 else None
    col_raw = _decode_channel(streams, chs[3], 4) if len(chs) > 3 else None
    if col_raw is not None and col_raw.dtype != np.uint8:
        col = np.clip(np.round(col_raw * 255.0), 0, 255).astype(np.uint8)
    else:
        col = col_raw
    uv0 = _decode_channel(streams, chs[4], 2) if len(chs) > 4 else None
    uv1 = _decode_channel(streams, chs[5], 2) if len(chs) > 5 else None
    subs = mesh_submesh_triangles(rel)
    topos = [int(sub.get('topology', 0)) for sub in rel['m_SubMeshes']]
    return pos, nrm, tan, col, uv0, uv1, subs, topos, mesh_channels_str(rel)


def make_mesh_release(
    name: str,
    positions: np.ndarray,
    submeshes: list,
    normals=None,
    tangents=None,
    colors=None,
    uv0=None,
    uv1=None,
    readable: bool = False,
) -> dict:
    """Build a Unity 2018.2 release Mesh (class 43) dict from numpy vertex arrays and triangle submeshes."""
    vcount = len(positions)
    index_format = 1 if vcount > 65535 else 0
    idx_dtype = '<u4' if index_format else '<u2'
    idx_bytes = bytearray()
    sub_dicts = []
    for tris in submeshes:
        arr = np.asarray(tris, dtype=idx_dtype)
        first_byte = len(idx_bytes)
        idx_bytes.extend(arr.tobytes())
        if len(tris):
            pts = positions[np.asarray(tris, dtype=np.int64)]
            lo, hi = pts.min(axis=0), pts.max(axis=0)
            center = ((lo + hi) * 0.5).astype(np.float32)
            extent = ((hi - lo) * 0.5).astype(np.float32)
            first_v = int(arr.min())
            vert_span = int(arr.max()) - first_v + 1
        else:
            center = extent = np.zeros(3, dtype=np.float32)
            first_v = vert_span = 0
        sub_dicts.append(
            {
                'firstByte': first_byte,
                'indexCount': len(tris),
                'topology': 0,
                'baseVertex': 0,
                'firstVertex': first_v,
                'vertexCount': vert_span,
                'localAABB': {
                    'm_Center': {'x': float(center[0]), 'y': float(center[1]), 'z': float(center[2])},
                    'm_Extent': {'x': float(extent[0]), 'y': float(extent[1]), 'z': float(extent[2])},
                },
            }
        )
    if vcount:
        lo, hi = positions.min(axis=0), positions.max(axis=0)
        center = ((lo + hi) * 0.5).astype(np.float32)
        extent = ((hi - lo) * 0.5).astype(np.float32)
    else:
        center = extent = np.zeros(3, dtype=np.float32)
    channels = [{'stream': 0, 'offset': 0, 'format': 0, 'dimension': 0} for _ in range(14)]
    offset = 0
    channels[0] = {'stream': 0, 'offset': offset, 'format': 0, 'dimension': 3}
    offset += 12
    has_n = normals is not None and len(normals) == vcount
    if has_n:
        channels[1] = {'stream': 0, 'offset': offset, 'format': 0, 'dimension': 3}
        offset += 12
    has_t = tangents is not None and len(tangents) == vcount
    if has_t:
        channels[2] = {'stream': 0, 'offset': offset, 'format': 0, 'dimension': 4}
        offset += 16
    has_c = colors is not None and len(colors) == vcount
    if has_c:
        channels[3] = {'stream': 0, 'offset': offset, 'format': 2, 'dimension': 4}
        offset += 4
    has_0 = uv0 is not None and len(uv0) == vcount
    if has_0:
        channels[4] = {'stream': 0, 'offset': offset, 'format': 0, 'dimension': 2}
        offset += 8
    has_1 = uv1 is not None and len(uv1) == vcount
    if has_1:
        channels[5] = {'stream': 0, 'offset': offset, 'format': 0, 'dimension': 2}
        offset += 8
    buf = np.zeros((vcount, offset), dtype=np.uint8)
    if vcount:
        o = 0
        buf[:, o : o + 12] = np.ascontiguousarray(positions, dtype='<f4').view(np.uint8).reshape(vcount, 12)
        o += 12
        if has_n:
            buf[:, o : o + 12] = np.ascontiguousarray(normals, dtype='<f4').view(np.uint8).reshape(vcount, 12)
            o += 12
        if has_t:
            buf[:, o : o + 16] = np.ascontiguousarray(tangents, dtype='<f4').view(np.uint8).reshape(vcount, 16)
            o += 16
        if has_c:
            buf[:, o : o + 4] = np.ascontiguousarray(colors, dtype=np.uint8).reshape(vcount, 4)
            o += 4
        if has_0:
            buf[:, o : o + 8] = np.ascontiguousarray(uv0, dtype='<f4').view(np.uint8).reshape(vcount, 8)
            o += 8
        if has_1:
            buf[:, o : o + 8] = np.ascontiguousarray(uv1, dtype='<f4').view(np.uint8).reshape(vcount, 8)
            o += 8
    zero_packed = {'m_NumItems': 0, 'm_Range': 0.0, 'm_Start': 0.0, 'm_Data': [], 'm_BitSize': 0}
    zero_int = {'m_NumItems': 0, 'm_Data': [], 'm_BitSize': 0}
    return {
        'm_Name': name,
        'm_SubMeshes': sub_dicts,
        'm_Shapes': {'vertices': [], 'shapes': [], 'channels': [], 'fullWeights': []},
        'm_BindPose': [],
        'm_BoneNameHashes': [],
        'm_RootBoneNameHash': 0,
        'm_MeshCompression': 0,
        'm_IsReadable': bool(readable),
        'm_KeepVertices': False,
        'm_KeepIndices': False,
        'm_IndexFormat': index_format,
        'm_IndexBuffer': list(idx_bytes),
        'm_VertexData': {'m_VertexCount': vcount, 'm_Channels': channels, 'm_DataSize': buf.tobytes()},
        'm_CompressedMesh': {
            'm_Vertices': dict(zero_packed),
            'm_UV': dict(zero_packed),
            'm_Normals': dict(zero_packed),
            'm_Tangents': dict(zero_packed),
            'm_Weights': dict(zero_int),
            'm_NormalSigns': dict(zero_int),
            'm_TangentSigns': dict(zero_int),
            'm_FloatColors': dict(zero_packed),
            'm_BoneIndices': dict(zero_int),
            'm_Triangles': dict(zero_int),
            'm_UVInfo': 0,
        },
        'm_LocalAABB': {
            'm_Center': {'x': float(center[0]), 'y': float(center[1]), 'z': float(center[2])},
            'm_Extent': {'x': float(extent[0]), 'y': float(extent[1]), 'z': float(extent[2])},
        },
        'm_MeshUsageFlags': 0,
        'm_BakedConvexCollisionMesh': b'',
        'm_BakedTriangleCollisionMesh': b'',
        'm_MeshMetrics[0]': 1.0,
        'm_MeshMetrics[1]': 1.0,
    }


def renderer_world_bounds(g, tr_id: int, rel_mesh: dict, wcache: dict):
    """Compute world-space AABB (min3, max3) of a MeshRenderer from its mesh's local AABB."""
    aabb = rel_mesh['m_LocalAABB']
    c = np.array([aabb['m_Center']['x'], aabb['m_Center']['y'], aabb['m_Center']['z']], dtype=np.float64)
    e = np.array([aabb['m_Extent']['x'], aabb['m_Extent']['y'], aabb['m_Extent']['z']], dtype=np.float64)
    mat = g.world_matrix(tr_id, wcache)
    wc = mat[:3, :3] @ c + mat[:3, 3]
    we = np.abs(mat[:3, :3]) @ e
    return wc - we, wc + we


def combine_slot_meshes(
    name: str,
    slots: list[tuple],
    target_inv_mat: np.ndarray,
    channels_str: str,
    attr_cache: dict,
    wcache: dict,
    g,
    readable: bool = False,
):
    """Combine a list of (tr_id, rel_mesh, mkey, submesh_idx, mat_ref) into one release Mesh dict.

    Transforms positions, normals, tangents, and flips winding under negative-determinant transforms.
    Returns (mesh_release_dict, used_mat_refs, vert_count, byte_count).
    """
    has_n = 'n' in channels_str
    has_t = 't' in channels_str
    has_c = 'c' in channels_str
    has_0 = '0' in channels_str
    has_1 = '1' in channels_str

    mat_order: list = []
    mat_key_to_idx: dict = {}
    sub_indices: list[list[np.ndarray]] = []

    pos_parts: list[np.ndarray] = []
    nrm_parts: list[np.ndarray] = []
    tan_parts: list[np.ndarray] = []
    col_parts: list[np.ndarray] = []
    uv0_parts: list[np.ndarray] = []
    uv1_parts: list[np.ndarray] = []
    v_offset = 0

    for tr_id, rel_mesh, mkey, sub_idx, mat_ref in slots:
        attrs = attr_cache.get(mkey)
        if attrs is None:
            attrs = mesh_extract_attrs(rel_mesh)
            attr_cache[mkey] = attrs
        pos, nrm, tan, col, uv0, uv1, subs, topos, _ch = attrs
        if pos is None or sub_idx >= len(subs) or topos[sub_idx] != 0:
            continue
        src_idx = subs[sub_idx]
        if len(src_idx) < 3:
            continue
        src_idx = src_idx[: (len(src_idx) // 3) * 3]
        uniq, first_pos = np.unique(src_idx, return_index=True)
        order = np.argsort(first_pos)
        used_verts = uniq[order]
        local_map = np.empty(len(pos), dtype=np.int32)
        local_map[used_verts] = np.arange(len(used_verts), dtype=np.int32)
        remapped = local_map[src_idx] + v_offset

        wmat = g.world_matrix(tr_id, wcache)
        mat = target_inv_mat @ wmat
        lin = mat[:3, :3]
        flip = float(np.linalg.det(lin)) < 0.0

        p_sub = pos[used_verts].astype(np.float64)
        pos_parts.append((p_sub @ lin.T + mat[:3, 3]).astype(np.float32))

        if has_n:
            if nrm is not None and len(nrm) == len(pos):
                try:
                    nmat = np.linalg.inv(lin).T
                except np.linalg.LinAlgError:
                    nmat = np.eye(3, dtype=np.float64)
                n_out = nrm[used_verts].astype(np.float64) @ nmat.T
                nl = np.linalg.norm(n_out, axis=1, keepdims=True)
                n_out = np.where(nl > 1e-12, n_out / np.where(nl > 1e-12, nl, 1.0), 0.0).astype(np.float32)
            else:
                n_out = np.tile(np.array([[0.0, 1.0, 0.0]], dtype=np.float32), (len(used_verts), 1))
            nrm_parts.append(n_out)

        if has_t:
            if tan is not None and len(tan) == len(pos):
                t_sub = tan[used_verts]
                td = t_sub[:, :3].astype(np.float64) @ lin.T
                tl = np.linalg.norm(td, axis=1, keepdims=True)
                td = np.where(tl > 1e-12, td / np.where(tl > 1e-12, tl, 1.0), 0.0).astype(np.float32)
                tw = (-t_sub[:, 3:4]) if flip else t_sub[:, 3:4]
                t_out = np.concatenate([td, tw.astype(np.float32)], axis=1)
            else:
                t_out = np.tile(np.array([[1.0, 0.0, 0.0, 1.0]], dtype=np.float32), (len(used_verts), 1))
            tan_parts.append(t_out)

        if has_c:
            if col is not None and len(col) == len(pos):
                col_parts.append(col[used_verts])
            else:
                col_parts.append(np.full((len(used_verts), 4), 255, dtype=np.uint8))

        if has_0:
            if uv0 is not None and len(uv0) == len(pos):
                uv0_parts.append(uv0[used_verts])
            else:
                uv0_parts.append(np.zeros((len(used_verts), 2), dtype=np.float32))

        if has_1:
            if uv1 is not None and len(uv1) == len(pos):
                uv1_parts.append(uv1[used_verts])
            else:
                uv1_parts.append(np.zeros((len(used_verts), 2), dtype=np.float32))

        if flip:
            t3 = remapped.reshape(-1, 3).copy()
            t3[:, [1, 2]] = t3[:, [2, 1]]
            remapped = t3.ravel()

        mk = mesh_key(mat_ref)
        mi = mat_key_to_idx.get(mk)
        if mi is None:
            mi = len(mat_order)
            mat_key_to_idx[mk] = mi
            mat_order.append(mat_ref)
            sub_indices.append([])
        sub_indices[mi].append(remapped)
        v_offset += len(used_verts)

    if v_offset == 0:
        return None, [], 0, 0

    all_pos = np.concatenate(pos_parts, axis=0)
    all_nrm = np.concatenate(nrm_parts, axis=0) if has_n else None
    all_tan = np.concatenate(tan_parts, axis=0) if has_t else None
    all_col = np.concatenate(col_parts, axis=0) if has_c else None
    all_uv0 = np.concatenate(uv0_parts, axis=0) if has_0 else None
    all_uv1 = np.concatenate(uv1_parts, axis=0) if has_1 else None
    all_subs = [np.concatenate(parts, axis=0) for parts in sub_indices]
    total_idx = sum(len(s) for s in all_subs)
    stride = (
        12
        + (12 if has_n else 0)
        + (16 if has_t else 0)
        + (4 if has_c else 0)
        + (8 if has_0 else 0)
        + (8 if has_1 else 0)
    )
    byte_count = v_offset * stride + total_idx * (4 if v_offset > 65535 else 2)
    rel = make_mesh_release(
        name,
        all_pos,
        all_subs,
        normals=all_nrm,
        tangents=all_tan,
        colors=all_col,
        uv0=all_uv0,
        uv1=all_uv1,
        readable=readable,
    )
    return rel, mat_order, v_offset, byte_count


# --------------------------------------------------------------------------- Materials, Shaders & Atlases


def parse_shader_queue(text: str) -> int:
    m = re.search(r'"Queue"\s*=\s*"([A-Za-z]+)([+-]\d+)?"', text)
    if not m:
        return 2000
    base = _QUEUE_BASE.get(m[1], 2000)
    return base + (int(m[2]) if m[2] else 0)


def shader_info(g, ref, cache: dict) -> tuple[str | None, int]:
    """Return (shader_name, default_render_queue) for a m_Shader reference."""
    key = mesh_key(ref)
    if key is None:
        return None, 2000
    if key in cache:
        return cache[key]
    guid, fid = key
    if guid is None:
        ed = shader_object.editor_builtin_shaders().get(fid)
        if ed is None:
            info = (None, 2000)
        else:
            pf = ed['m_ParsedForm']
            subs = pf.get('m_SubShaders') or ()
            q = int(subs[0].get('m_RenderQueue', 2000)) if subs else 2000
            info = (pf['m_Name'], q)
    else:
        asset = g.info.db.by_guid.get(guid)
        spath = (g.info.project / asset.path) if asset is not None else None
        if spath is None or not spath.is_file():
            info = (None, 2000)
        else:
            text = spath.read_text(encoding='utf-8', errors='replace')
            m = re.search(r'Shader\s+"([^"]+)"', text)
            info = (m[1] if m else None, parse_shader_queue(text))
    cache[key] = info
    return info


def shader_disable_batching(g, ref, cache: dict) -> bool:
    key = mesh_key(ref)
    if key is None:
        return False
    if key in cache:
        return cache[key]
    guid, _fid = key
    res = False
    if guid is not None:
        asset = g.info.db.by_guid.get(guid)
        spath = (g.info.project / asset.path) if asset is not None else None
        if spath is not None and spath.is_file():
            text = spath.read_text(encoding='utf-8', errors='replace')
            res = bool(re.search(r'"DisableBatching"\s*=\s*"True"', text))
    cache[key] = res
    return res


def material_float(saved_props: dict, prop_name: str):
    """Read a float property from a Material's m_SavedProperties (YAML dict/list or release pairs)."""
    floats = (saved_props or {}).get('m_Floats')
    if isinstance(floats, dict):
        return float(floats[prop_name]) if prop_name in floats else None
    if isinstance(floats, list):
        for entry in floats:
            if isinstance(entry, tuple) and len(entry) == 2 and entry[0] == prop_name:
                return float(entry[1])
            if isinstance(entry, dict) and prop_name in entry:
                return float(entry[prop_name])
    return None


def material_info(g, ref, mat_cache: dict, shader_cache: dict, float_prop: str | None = None):
    """Return (mat_name, shader_name, render_queue, float_prop_value) for a Material reference."""
    key = (mesh_key(ref), float_prop)
    if key[0] is None:
        return None
    if key in mat_cache:
        return mat_cache[key]
    guid, fid = key[0]
    if guid is None:
        syn = g.sc.synthetic.get(fid)
        if syn is None or syn.class_id != 21:
            mat_cache[key] = None
            return None
        d = syn.data
        mat_name = d.get('m_Name', '')
        s_name, s_q = shader_info(g, d.get('m_Shader'), shader_cache)
        custom_q = int(d.get('m_CustomRenderQueue', -1))
        extra = material_float(d.get('m_SavedProperties'), float_prop) if float_prop else None
    else:
        asset = g.info.db.by_guid.get(guid)
        if asset is None or not asset.is_yaml or asset.classes.get(fid) != 21:
            mat_cache[key] = None
            return None
        doc = asset.docs.get(fid)
        if doc is None:
            mat_cache[key] = None
            return None
        f = doc.fields
        mat_name = f.get('m_Name', '')
        s_name, s_q = shader_info(g, f.get('m_Shader'), shader_cache)
        custom_q = int(f.get('m_CustomRenderQueue', -1))
        extra = material_float(f.get('m_SavedProperties'), float_prop) if float_prop else None
    rq = custom_q if custom_q != -1 else s_q
    res = (mat_name, s_name, rq, extra)
    mat_cache[key] = res
    return res


def clone_material_release(g, ref):
    """Clone a Material (project .mat or SyntheticObject) into a mutable release Material dict."""
    key = mesh_key(ref)
    if key is None:
        return None
    guid, fid = key
    if guid is None:
        syn = g.sc.synthetic.get(fid)
        if syn is None or syn.class_id != 21:
            return None
        d = syn.data
        sp = d['m_SavedProperties']
        return {
            **d,
            'm_SavedProperties': {
                'm_TexEnvs': [(k, dict(v)) for k, v in sp['m_TexEnvs']],
                'm_Floats': list(sp['m_Floats']),
                'm_Colors': [(k, dict(v)) for k, v in sp['m_Colors']],
            },
        }
    asset = g.info.db.by_guid.get(guid)
    if asset is None or not asset.is_yaml or asset.classes.get(fid) != 21:
        return None
    doc = asset.docs.get(fid)
    if doc is None:
        return None
    rel, _ = convert.convert(21, doc.fields, _IdentityPptrCtx())
    return rel


def load_source_texture(g, tex_ref, tex_cache: dict):
    """Load source PNG/JPG texture as ((rgba_f32, clamp_u, clamp_v, point, filter_mode), why_or_None)."""
    key = mesh_key(tex_ref)
    if key is None:
        return None, None
    if key in tex_cache:
        return tex_cache[key]
    guid, _fid = key
    if guid is None:
        tex_cache[key] = (None, 'unreadable local texture')
        return tex_cache[key]
    asset = g.info.db.by_guid.get(guid)
    if asset is None:
        tex_cache[key] = (None, f'unreadable texture {guid}')
        return tex_cache[key]
    path = g.info.project / asset.path
    if path.suffix.lower() not in ('.png', '.jpg', '.jpeg') or not path.is_file():
        tex_cache[key] = (None, f'unreadable texture {path.stem}')
        return tex_cache[key]
    meta_path = Path(f'{path}.meta')
    settings = textures.meta(meta_path) if meta_path.is_file() else {}
    ts = settings.get('textureSettings') or {}
    wrap_u = as_int(ts.get('nWrapU', ts.get('wrapU', ts.get('wrapMode', 0))))
    wrap_v = as_int(ts.get('nWrapV', ts.get('wrapV', ts.get('wrapMode', 0))))
    if wrap_u in (2, 3) or wrap_v in (2, 3):  # Mirror / MirrorOnce
        tex_cache[key] = (None, f'mirror texture {path.stem}')
        return tex_cache[key]
    filt = as_int(ts.get('filterMode', 1))
    if filt < 0:
        filt = 1
    rgba_f = textures.load_rgba(path).astype(np.float32) / 255.0
    val = ((rgba_f, wrap_u == 1, wrap_v == 1, filt == 0, filt), None)
    tex_cache[key] = val
    return val


def sample_source_grid(src, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Vectorized Unity bilinear/point sampler on bottom-row-first (H, W, 4) float32 source texture."""
    rgba, clamp_u, clamp_v, point, _filt = src
    h, w = rgba.shape[:2]

    def wrap(i, n, clamp):
        return np.clip(i, 0, n - 1) if clamp else np.mod(i, n)

    if point:
        px = wrap(np.floor(u * w).astype(np.int64), w, clamp_u)
        py = wrap(np.floor(v * h).astype(np.int64), h, clamp_v)
        return rgba[py, px]
    x = u * w - 0.5
    y = v * h - 0.5
    x0 = np.floor(x).astype(np.int64)
    y0 = np.floor(y).astype(np.int64)
    fx = (x - x0)[..., None]
    fy = (y - y0)[..., None]
    xa = wrap(x0, w, clamp_u)
    xb = wrap(x0 + 1, w, clamp_u)
    ya = wrap(y0, h, clamp_v)
    yb = wrap(y0 + 1, h, clamp_v)
    a = rgba[ya, xa]
    b = rgba[ya, xb]
    c = rgba[yb, xa]
    d = rgba[yb, xb]
    return (a * (1.0 - fx) + b * fx) * (1.0 - fy) + (c * (1.0 - fx) + d * fx) * fy


def make_atlas_texture_release(name: str, rgba: np.ndarray, alpha: bool, filter_mode: int):
    """Encode a bottom-row-first RGBA uint8 array as a DXT1/DXT5 Texture2D release dict + stream_data bytes."""
    h, w = rgba.shape[:2]
    fmt = textures.DXT5 if alpha else textures.DXT1
    stream_data = textures.encode_level(np.ascontiguousarray(rgba, dtype=np.uint8), fmt)
    tex_dict = {
        'm_Name': name,
        'm_ForcedFallbackFormat': textures.RGBA32,
        'm_DownscaleFallback': False,
        'm_Width': int(w),
        'm_Height': int(h),
        'm_CompleteImageSize': len(stream_data),
        'm_TextureFormat': fmt,
        'm_MipCount': 1,
        'm_IsReadable': False,
        'm_StreamingMipmaps': False,
        'm_StreamingMipmapsPriority': 0,
        'm_ImageCount': 1,
        'm_TextureDimension': 2,
        'm_TextureSettings': {
            'm_FilterMode': int(filter_mode),
            'm_Aniso': 1,
            'm_MipBias': 0.0,
            'm_WrapU': 1,  # Clamp
            'm_WrapV': 1,
            'm_WrapW': 1,
        },
        'm_LightmapFormat': 0,
        'm_ColorSpace': 1,
        'image data': b'',
        'm_StreamData': {'offset': 0, 'size': 0, 'path': ''},
    }
    return tex_dict, stream_data
