"""Generic Unity 2018.2 scene-graph editing, transform math, and YAML helpers for process_scene hooks."""

import math
import struct
from pathlib import Path

import numpy as np

from . import scripts

# --------------------------------------------------------------------------- Scalar & YAML helpers


def as_bool(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip() not in ('0', 'false', 'False', '')


def as_float(val, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def as_int(val, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def hex_bytes(val) -> list[int]:
    if isinstance(val, str):
        s = val.strip()
        return list(bytes.fromhex(s)) if s else []
    if isinstance(val, (bytes, bytearray)):
        return list(val)
    return [int(x) for x in (val or ())]


def hex_i32_list(val) -> list[int]:
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        raw = bytes.fromhex(s)
        return list(struct.unpack(f'<{len(raw) // 4}i', raw))
    return [int(x) for x in (val or ())]


def hex_u32_list(val) -> list[int]:
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        raw = bytes.fromhex(s)
        return list(struct.unpack(f'<{len(raw) // 4}I', raw))
    return [int(x) for x in (val or ())]


def local_fid(ref) -> int:
    """Return the local fileID of a YAML PPtr dict (0 if null or external asset)."""
    if not isinstance(ref, dict):
        return 0
    guid = ref.get('guid')
    if guid and guid != '0' * 32:
        return 0
    return as_int(ref.get('fileID', 0))


def ref_to_tr(g: 'SceneGraph', ref) -> int:
    """Resolve a local YAML reference (GameObject, Transform, or Component) to its Transform fileID, or 0."""
    fid = local_fid(ref)
    if not fid:
        return 0
    doc = g.by_id.get(fid)
    if doc is None:
        return 0
    if doc.class_id == 1:
        return g.tr_of_go.get(fid, 0)
    if doc.class_id in (4, 224):
        return fid
    go_ref = doc.fields.get('m_GameObject')
    if isinstance(go_ref, dict):
        return g.tr_of_go.get(as_int(go_ref.get('fileID', 0)), 0)
    return 0


def collect_local_refs(value, out: list[int]):
    """Collect all local scene object fileIDs from a YAML value (excluding Unity internal header keys)."""
    if isinstance(value, dict):
        if 'fileID' in value and len(value) <= 3 and set(value) <= {'fileID', 'guid', 'type'}:
            fid = local_fid(value)
            if fid:
                out.append(fid)
            return
        for k, v in value.items():
            if k in (
                'm_ObjectHideFlags',
                'm_CorrespondingSourceObject',
                'm_PrefabParentObject',
                'm_PrefabInternal',
                'm_GameObject',
                'm_Script',
                'm_EditorClassIdentifier',
            ):
                continue
            collect_local_refs(v, out)
    elif isinstance(value, list):
        for item in value:
            collect_local_refs(item, out)


# --------------------------------------------------------------------------- Transform math


def compose_trs(pos, rot, scl) -> np.ndarray:
    """Compose a 4x4 float64 TRS matrix from position (x,y,z), quaternion (x,y,z,w), and scale (x,y,z)."""
    tx, ty, tz = pos
    qx, qy, qz, qw = rot
    sx, sy, sz = scl
    xx, yy, zz = qx * qx, qy * qy, qz * qz
    xy, xz, yz = qx * qy, qx * qz, qy * qz
    wx, wy, wz = qw * qx, qw * qy, qw * qz
    return np.array(
        [
            [(1 - 2 * (yy + zz)) * sx, 2 * (xy - wz) * sy, 2 * (xz + wy) * sz, tx],
            [2 * (xy + wz) * sx, (1 - 2 * (xx + zz)) * sy, 2 * (yz - wx) * sz, ty],
            [2 * (xz - wy) * sx, 2 * (yz + wx) * sy, (1 - 2 * (xx + yy)) * sz, tz],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )


def _rot_mat_to_quat(r):
    trace = r[0, 0] + r[1, 1] + r[2, 2]
    if trace > 0.0:
        s = math.sqrt(trace + 1.0) * 2.0
        qw = 0.25 * s
        qx = (r[2, 1] - r[1, 2]) / s
        qy = (r[0, 2] - r[2, 0]) / s
        qz = (r[1, 0] - r[0, 1]) / s
    elif r[0, 0] > r[1, 1] and r[0, 0] > r[2, 2]:
        s = math.sqrt(1.0 + r[0, 0] - r[1, 1] - r[2, 2]) * 2.0
        qw = (r[2, 1] - r[1, 2]) / s
        qx = 0.25 * s
        qy = (r[0, 1] + r[1, 0]) / s
        qz = (r[0, 2] + r[2, 0]) / s
    elif r[1, 1] > r[2, 2]:
        s = math.sqrt(1.0 + r[1, 1] - r[0, 0] - r[2, 2]) * 2.0
        qw = (r[0, 2] - r[2, 0]) / s
        qx = (r[0, 1] + r[1, 0]) / s
        qy = 0.25 * s
        qz = (r[1, 2] + r[2, 1]) / s
    else:
        s = math.sqrt(1.0 + r[2, 2] - r[0, 0] - r[1, 1]) * 2.0
        qw = (r[1, 0] - r[0, 1]) / s
        qx = (r[0, 2] + r[2, 0]) / s
        qy = (r[1, 2] + r[2, 1]) / s
        qz = 0.25 * s
    n = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    if n > 0.0:
        qx, qy, qz, qw = qx / n, qy / n, qz / n, qw / n
    return (qx, qy, qz, qw)


def decompose_trs(mat):
    """Decompose a 4x4 affine matrix into (pos3, quat4, scale3)."""
    pos = (float(mat[0, 3]), float(mat[1, 3]), float(mat[2, 3]))
    m = mat[:3, :3]
    c0, c1, c2 = m[:, 0], m[:, 1], m[:, 2]
    sx = float(np.linalg.norm(c0))
    sy = float(np.linalg.norm(c1))
    sz = float(np.linalg.norm(c2))
    if float(np.linalg.det(m)) < 0.0:
        sx = -sx
    r = np.eye(3, dtype=np.float64)
    if abs(sx) > 1e-12:
        r[:, 0] = c0 / sx
    if abs(sy) > 1e-12:
        r[:, 1] = c1 / sy
    if abs(sz) > 1e-12:
        r[:, 2] = c2 / sz
    if abs(sx) <= 1e-12 or abs(sy) <= 1e-12 or abs(sz) <= 1e-12:
        u, _, vt = np.linalg.svd(r)
        r = u @ vt
        if np.linalg.det(r) < 0.0:
            u[:, -1] *= -1.0
            r = u @ vt
    return pos, _rot_mat_to_quat(r), (sx, sy, sz)


def matrices_same(a, b, tol: float = 1e-4) -> bool:
    return bool(np.all(np.abs(a - b) <= tol * np.maximum(1.0, np.abs(b))))


def euler_to_quat(ex_deg: float, ey_deg: float, ez_deg: float):
    """Unity Quaternion.Euler(x, y, z): intrinsic Z-X-Y (q = qY * qX * qZ)."""
    hx = math.radians(ex_deg) * 0.5
    hy = math.radians(ey_deg) * 0.5
    hz = math.radians(ez_deg) * 0.5
    cx, sx = math.cos(hx), math.sin(hx)
    cy, sy = math.cos(hy), math.sin(hy)
    cz, sz = math.cos(hz), math.sin(hz)
    qw = cy * cx * cz + sy * sx * sz
    qx = cy * sx * cz + sy * cx * sz
    qy = sy * cx * cz - cy * sx * sz
    qz = cy * cx * sz - sy * sx * cz
    return (qx, qy, qz, qw)


def quat_to_euler_deg(q):
    """Unity Quaternion.eulerAngles (ZXY order) in degrees."""
    qx, qy, qz, qw = q
    m = compose_trs((0.0, 0.0, 0.0), (qx, qy, qz, qw), (1.0, 1.0, 1.0))[:3, :3]
    sx = max(-1.0, min(1.0, -float(m[1, 2])))
    x = math.asin(sx)
    if abs(sx) < 0.99999:
        y = math.atan2(float(m[0, 2]), float(m[2, 2]))
        z = math.atan2(float(m[1, 0]), float(m[1, 1]))
    else:
        y = math.atan2(-float(m[2, 0]), float(m[0, 0]))
        z = 0.0
    return (math.degrees(x), math.degrees(y), math.degrees(z))


def matrix_to_yaml(mat) -> dict:
    """Serialize a 4x4 matrix to Unity's YAML Matrix4x4f dict (e00..e33)."""
    return {f'e{r}{c}': repr(float(mat[r, c])) for r in range(4) for c in range(4)}


# --------------------------------------------------------------------------- Unity Random (Xorshift128)


class UnityRandom:
    """UnityEngine.Random (Xorshift128) seeded via InitState(seed)."""

    def __init__(self, seed: int):
        s0 = seed & 0xFFFFFFFF
        s1 = (s0 * 1812433253 + 1) & 0xFFFFFFFF
        s2 = (s1 * 1812433253 + 1) & 0xFFFFFFFF
        s3 = (s2 * 1812433253 + 1) & 0xFFFFFFFF
        self.s = [s0, s1, s2, s3]

    def next_u32(self) -> int:
        s0, s1, s2, s3 = self.s
        t = (s0 ^ ((s0 << 11) & 0xFFFFFFFF)) & 0xFFFFFFFF
        new_s3 = ((s3 ^ (s3 >> 19)) ^ (t ^ (t >> 8))) & 0xFFFFFFFF
        self.s = [s1, s2, s3, new_s3]
        return new_s3

    def value(self) -> float:
        return (self.next_u32() & 0x7FFFFF) / 8388607.0

    def range_float(self, lo: float, hi: float) -> float:
        return hi - (hi - lo) * self.value()

    def range_int(self, lo: int, hi: int) -> int:
        if hi <= lo:
            return lo
        return lo + (self.next_u32() % (hi - lo))


# --------------------------------------------------------------------------- Component field templates


def make_mesh_filter_fields(mesh_fid: int) -> dict:
    return {
        'm_ObjectHideFlags': '0',
        'm_PrefabParentObject': {'fileID': '0'},
        'm_PrefabInternal': {'fileID': '0'},
        'm_Mesh': {'fileID': str(mesh_fid)},
    }


def make_mesh_renderer_fields(template_fields: dict, mat_refs: list) -> dict:
    """Create MeshRenderer YAML fields copying shadow/probe/sorting settings from a source renderer."""
    return {
        'm_ObjectHideFlags': '0',
        'm_PrefabParentObject': {'fileID': '0'},
        'm_PrefabInternal': {'fileID': '0'},
        'm_Enabled': '1',
        'm_CastShadows': str(template_fields.get('m_CastShadows', '1')),
        'm_ReceiveShadows': str(template_fields.get('m_ReceiveShadows', '1')),
        'm_DynamicOccludee': str(template_fields.get('m_DynamicOccludee', '1')),
        'm_MotionVectors': str(template_fields.get('m_MotionVectors', '1')),
        'm_LightProbeUsage': str(template_fields.get('m_LightProbeUsage', '1')),
        'm_ReflectionProbeUsage': str(template_fields.get('m_ReflectionProbeUsage', '1')),
        'm_RenderingLayerMask': str(template_fields.get('m_RenderingLayerMask', '4294967295')),
        'm_Materials': [dict(m) for m in mat_refs],
        'm_StaticBatchInfo': {'firstSubMesh': '0', 'subMeshCount': '0'},
        'm_StaticBatchRoot': {'fileID': '0'},
        'm_ProbeAnchor': {'fileID': '0'},
        'm_LightProbeVolumeOverride': {'fileID': '0'},
        'm_ScaleInLightmap': '1',
        'm_PreserveUVs': '0',
        'm_IgnoreNormalsForChartDetection': '0',
        'm_ImportantGI': '0',
        'm_StitchLightmapSeams': '0',
        'm_SelectedEditorRenderState': '3',
        'm_MinimumChartSize': '4',
        'm_AutoUVMaxDistance': '0.5',
        'm_AutoUVMaxAngle': '89',
        'm_LightmapParameters': {'fileID': '0'},
        'm_SortingLayerID': str(template_fields.get('m_SortingLayerID', '0')),
        'm_SortingLayer': str(template_fields.get('m_SortingLayer', '0')),
        'm_SortingOrder': str(template_fields.get('m_SortingOrder', '0')),
    }


# --------------------------------------------------------------------------- SceneGraph


class SceneGraph:
    """Cached hierarchy lookups and editing operations over a vitakit.builder.scene.Scene."""

    def __init__(self, sc, info, script_lib):
        self.sc = sc
        self.info = info
        self.scripts = script_lib
        self.name = Path(info.path).stem
        self._pending_drop: set[int] = set()
        self._script_refs: dict[tuple[str, str, str], dict] = {}
        self.rebuild()

    def rebuild(self):
        self.sc.rebuild_index()
        self.by_id = self.sc.by_id
        self.tr_of_go: dict[int, int] = {}
        self.go_of_comp: dict[int, int] = {}
        self.comps_of_go: dict[int, list[int]] = {}
        self.parent_of_tr: dict[int, int] = {}
        self.children_of_tr: dict[int, list[int]] = {}
        for d in self.sc.docs:
            if d.class_id == 1:
                cids = [int(next(iter(c.values()))['fileID']) for c in (d.fields.get('m_Component') or [])]
                self.comps_of_go[d.file_id] = cids
                for cid in cids:
                    self.go_of_comp[cid] = d.file_id
            elif d.class_id in (4, 224):
                go_id = int(d.fields['m_GameObject']['fileID'])
                self.tr_of_go[go_id] = d.file_id
                self.parent_of_tr[d.file_id] = int((d.fields.get('m_Father') or {}).get('fileID', 0))
                self.children_of_tr[d.file_id] = [int(c['fileID']) for c in (d.fields.get('m_Children') or [])]

    def script_name(self, doc):
        if doc.class_id != 114:
            return None
        resolved = self.scripts.resolve(doc.fields.get('m_Script') or {}, doc.fields)
        return resolved[2] if resolved else None

    def script_ref(self, class_name: str, namespace: str, assembly: str) -> dict:
        key = (assembly, namespace, class_name)
        if key not in self._script_refs:
            guid = next(
                (g for g, dll in self.scripts.assemblies.items() if dll.name == assembly),
                None,
            )
            if guid is None:
                raise KeyError(f'Assembly {assembly} not found in project')
            fid = scripts.file_id(namespace, class_name)
            self._script_refs[key] = {'fileID': str(fid), 'guid': guid, 'type': 3}
        return dict(self._script_refs[key])

    def component(self, go_id: int, class_id: int):
        for cid in self.comps_of_go.get(go_id, ()):
            d = self.by_id.get(cid)
            if d is not None and d.class_id == class_id:
                return d
        return None

    def active_in_hierarchy(self, go_id: int) -> bool:
        cur_go = go_id
        for _ in range(256):
            go = self.by_id.get(cur_go)
            if go is None or str(go.fields.get('m_IsActive', '1')) == '0':
                return False
            tr_id = self.tr_of_go.get(cur_go, 0)
            father_tr = self.parent_of_tr.get(tr_id, 0)
            if not father_tr:
                return True
            father = self.by_id.get(father_tr)
            if father is None:
                return True
            cur_go = int(father.fields['m_GameObject']['fileID'])
        return True

    def root_transforms(self) -> list[int]:
        return [d.file_id for d in self.sc.docs if d.class_id in (4, 224) and self.parent_of_tr.get(d.file_id, 0) == 0]

    def subtree_transforms(self, root_tr: int) -> list[int]:
        out = []
        stack = [root_tr]
        while stack:
            tid = stack.pop()
            if tid not in self.by_id:
                continue
            out.append(tid)
            stack.extend(reversed(self.children_of_tr.get(tid, ())))
        return out

    def inside(self, tr_id: int, root_tr: int) -> bool:
        cur = tr_id
        for _ in range(256):
            if cur == root_tr:
                return True
            cur = self.parent_of_tr.get(cur, 0)
            if not cur:
                return False
        return False

    def tag_of(self, go_id: int) -> str:
        d = self.by_id.get(go_id)
        return str(d.fields.get('m_TagString', 'Untagged')) if d is not None else 'Untagged'

    def layer_of(self, go_id: int) -> int:
        d = self.by_id.get(go_id)
        return int(d.fields.get('m_Layer', 0)) if d is not None else 0

    def sibling_index(self, tr_id: int) -> int:
        parent = self.parent_of_tr.get(tr_id, 0)
        sibs = self.children_of_tr.get(parent, ()) if parent else self.root_transforms()
        try:
            return sibs.index(tr_id)
        except ValueError:
            return 0

    def hierarchy_path(self, tr_id: int, depth: int = 4) -> str:
        parts = []
        cur = tr_id
        for _ in range(depth):
            if not cur or cur not in self.by_id:
                break
            go_id = int(self.by_id[cur].fields['m_GameObject']['fileID'])
            parts.append(str(self.by_id[go_id].fields.get('m_Name', '')))
            cur = self.parent_of_tr.get(cur, 0)
        return '/'.join(reversed(parts))

    def destroy_go(self, go_id: int, rebuild: bool = True) -> int:
        tr_id = self.tr_of_go.get(go_id)
        if tr_id is None or tr_id not in self.by_id:
            return 0
        parent_tr = self.parent_of_tr.get(tr_id, 0)
        if parent_tr and parent_tr in self.by_id:
            ch = self.by_id[parent_tr].fields.get('m_Children') or []
            self.by_id[parent_tr].fields['m_Children'] = [c for c in ch if int(c['fileID']) != tr_id]
            if parent_tr in self.children_of_tr:
                self.children_of_tr[parent_tr] = [c for c in self.children_of_tr[parent_tr] if c != tr_id]
        trs = self.subtree_transforms(tr_id)
        drop = set()
        for tid in trs:
            t = self.by_id.get(tid)
            if t is None:
                continue
            gid = int(t.fields['m_GameObject']['fileID'])
            drop.add(gid)
            drop.add(tid)
            drop.update(self.comps_of_go.get(gid, ()))
            self.tr_of_go.pop(gid, None)
            self.parent_of_tr.pop(tid, None)
            self.children_of_tr.pop(tid, None)
            for cid in self.comps_of_go.pop(gid, ()):
                self.go_of_comp.pop(cid, None)
        for fid in drop:
            self.by_id.pop(fid, None)
        self._pending_drop.update(drop)
        if rebuild:
            self.flush_drops()
        return len(trs)

    def flush_drops(self):
        if not self._pending_drop:
            return
        self.sc.remove_ids(self._pending_drop)
        self._pending_drop.clear()
        self.rebuild()

    def destroy_component(self, comp_id: int, rebuild: bool = False):
        go_id = self.go_of_comp.pop(comp_id, None)
        if go_id and go_id in self.by_id:
            go = self.by_id[go_id]
            go.fields['m_Component'] = [
                c for c in (go.fields.get('m_Component') or []) if int(next(iter(c.values()))['fileID']) != comp_id
            ]
            if go_id in self.comps_of_go:
                self.comps_of_go[go_id] = [c for c in self.comps_of_go[go_id] if c != comp_id]
        self.by_id.pop(comp_id, None)
        self._pending_drop.add(comp_id)
        if rebuild:
            self.flush_drops()

    def world_matrix(self, tr_id: int, cache: dict) -> np.ndarray:
        if tr_id in cache:
            return cache[tr_id]
        d = self.by_id[tr_id]
        f = d.fields
        lp = f.get('m_LocalPosition') or {}
        lr = f.get('m_LocalRotation') or {}
        ls = f.get('m_LocalScale') or {}
        local = compose_trs(
            (float(lp.get('x', 0)), float(lp.get('y', 0)), float(lp.get('z', 0))),
            (float(lr.get('x', 0)), float(lr.get('y', 0)), float(lr.get('z', 0)), float(lr.get('w', 1))),
            (float(ls.get('x', 1)), float(ls.get('y', 1)), float(ls.get('z', 1))),
        )
        parent = self.parent_of_tr.get(tr_id, 0)
        mat = self.world_matrix(parent, cache) @ local if parent and parent in self.by_id else local
        cache[tr_id] = mat
        return mat

    def add_component(self, go_id: int, class_id: int, class_name: str, fields: dict):
        fields = dict(fields)
        fields.setdefault('m_ObjectHideFlags', '0')
        fields['m_GameObject'] = {'fileID': str(go_id)}
        doc = self.sc.add_doc(class_id, class_name, fields)
        self.by_id[doc.file_id] = doc
        go = self.by_id[go_id]
        go.fields.setdefault('m_Component', []).append({'component': {'fileID': str(doc.file_id)}})
        self.comps_of_go.setdefault(go_id, []).append(doc.file_id)
        self.go_of_comp[doc.file_id] = go_id
        return doc

    def add_monobehaviour(self, go_id: int, script_ref: dict, extra_fields: dict, enabled: bool = True):
        fields = {
            'm_ObjectHideFlags': '0',
            'm_PrefabParentObject': {'fileID': '0'},
            'm_PrefabInternal': {'fileID': '0'},
            'm_GameObject': {'fileID': str(go_id)},
            'm_Enabled': '1' if enabled else '0',
            'm_EditorHideFlags': '0',
            'm_Script': dict(script_ref),
            'm_Name': '',
            'm_EditorClassIdentifier': '',
        }
        fields.update(extra_fields)
        return self.add_component(go_id, 114, 'MonoBehaviour', fields)

    def add_game_object(
        self,
        name: str,
        parent_tr: int = 0,
        layer: int = 0,
        tag: str = 'Untagged',
        active: bool = True,
        sibling_index: int | None = None,
        local_pos=(0.0, 0.0, 0.0),
        local_rot=(0.0, 0.0, 0.0, 1.0),
        local_scale=(1.0, 1.0, 1.0),
    ):
        go_fid = self.sc.alloc_id()
        tr_fid = self.sc.alloc_id()
        go_doc = self.sc.add_doc(
            1,
            'GameObject',
            {
                'm_ObjectHideFlags': '0',
                'm_PrefabParentObject': {'fileID': '0'},
                'm_PrefabInternal': {'fileID': '0'},
                'serializedVersion': '5',
                'm_Component': [{'component': {'fileID': str(tr_fid)}}],
                'm_Layer': str(int(layer)),
                'm_Name': name,
                'm_TagString': tag,
                'm_Icon': {'fileID': '0'},
                'm_NavMeshLayer': '0',
                'm_StaticEditorFlags': '0',
                'm_IsActive': '1' if active else '0',
            },
            file_id=go_fid,
        )
        tr_doc = self.sc.add_doc(
            4,
            'Transform',
            {
                'm_ObjectHideFlags': '0',
                'm_PrefabParentObject': {'fileID': '0'},
                'm_PrefabInternal': {'fileID': '0'},
                'm_GameObject': {'fileID': str(go_fid)},
                'm_LocalRotation': {
                    'x': repr(float(local_rot[0])),
                    'y': repr(float(local_rot[1])),
                    'z': repr(float(local_rot[2])),
                    'w': repr(float(local_rot[3])),
                },
                'm_LocalPosition': {
                    'x': repr(float(local_pos[0])),
                    'y': repr(float(local_pos[1])),
                    'z': repr(float(local_pos[2])),
                },
                'm_LocalScale': {
                    'x': repr(float(local_scale[0])),
                    'y': repr(float(local_scale[1])),
                    'z': repr(float(local_scale[2])),
                },
                'm_Children': [],
                'm_Father': {'fileID': str(parent_tr)},
                'm_RootOrder': '0',
                'm_LocalEulerAnglesHint': {'x': '0', 'y': '0', 'z': '0'},
            },
            file_id=tr_fid,
        )
        self.by_id[go_fid] = go_doc
        self.by_id[tr_fid] = tr_doc
        self.tr_of_go[go_fid] = tr_fid
        self.comps_of_go[go_fid] = [tr_fid]
        self.go_of_comp[tr_fid] = go_fid
        self.parent_of_tr[tr_fid] = parent_tr
        self.children_of_tr[tr_fid] = []
        if parent_tr and parent_tr in self.by_id:
            ch = self.by_id[parent_tr].fields.setdefault('m_Children', [])
            c_list = self.children_of_tr.setdefault(parent_tr, [])
            if sibling_index is None or sibling_index >= len(ch):
                ch.append({'fileID': str(tr_fid)})
                c_list.append(tr_fid)
            else:
                idx = max(0, int(sibling_index))
                ch.insert(idx, {'fileID': str(tr_fid)})
                c_list.insert(idx, tr_fid)
        return go_doc, tr_doc

    def set_parent(self, tr_id: int, new_parent_tr: int, world_position_stays: bool = True, sibling_index=None) -> bool:
        """Reparent `tr_id` under `new_parent_tr` (0 = scene root). Returns True if world pose matches (no skew)."""
        tr = self.by_id[tr_id]
        old_parent = self.parent_of_tr.get(tr_id, 0)
        world_before = self.world_matrix(tr_id, {}) if world_position_stays else None
        if old_parent and old_parent in self.by_id:
            ch = self.by_id[old_parent].fields.get('m_Children') or []
            self.by_id[old_parent].fields['m_Children'] = [c for c in ch if int(c['fileID']) != tr_id]
            if old_parent in self.children_of_tr:
                self.children_of_tr[old_parent] = [c for c in self.children_of_tr[old_parent] if c != tr_id]
        self.parent_of_tr[tr_id] = new_parent_tr
        tr.fields['m_Father'] = {'fileID': str(new_parent_tr)}
        if new_parent_tr and new_parent_tr in self.by_id:
            ch = self.by_id[new_parent_tr].fields.setdefault('m_Children', [])
            c_list = self.children_of_tr.setdefault(new_parent_tr, [])
            if sibling_index is None or sibling_index >= len(ch):
                ch.append({'fileID': str(tr_id)})
                c_list.append(tr_id)
            else:
                idx = max(0, int(sibling_index))
                ch.insert(idx, {'fileID': str(tr_id)})
                c_list.insert(idx, tr_id)
        if not world_position_stays:
            return True
        parent_world = self.world_matrix(new_parent_tr, {}) if new_parent_tr else np.eye(4, dtype=np.float64)
        local_mat = np.linalg.inv(parent_world) @ world_before
        pos, rot, scl = decompose_trs(local_mat)
        tr.fields['m_LocalPosition'] = {'x': repr(float(pos[0])), 'y': repr(float(pos[1])), 'z': repr(float(pos[2]))}
        tr.fields['m_LocalRotation'] = {
            'x': repr(float(rot[0])),
            'y': repr(float(rot[1])),
            'z': repr(float(rot[2])),
            'w': repr(float(rot[3])),
        }
        tr.fields['m_LocalScale'] = {'x': repr(float(scl[0])), 'y': repr(float(scl[1])), 'z': repr(float(scl[2]))}
        world_after = parent_world @ compose_trs(pos, rot, scl)
        return matrices_same(world_after, world_before)
