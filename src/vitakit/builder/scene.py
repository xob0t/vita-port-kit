"""Scene YAML -> the objects of a levelN file.

Unity writes a level's objects in class ID order, MonoBehaviours last, each class in the YAML's
fileID order, numbered 1..N. NavMeshSettings stays in the editor. Components that an [ExecuteInEditMode]
script adds on scene load are not simulated here, since the game adds them at runtime anyway.

Prefab instances (!u!1001, m_IsPrefabAsset: 0) are expanded from their source .prefab assets with
m_Modification applied. A port's process_scene hook can edit docs and attach scene-local release
objects (SyntheticObject: e.g. baked Meshes, Materials, Texture2Ds).
"""

import re
from dataclasses import dataclass

from . import unityyaml

EDITOR_ONLY = {196, 1001}  # NavMeshSettings, Prefab instance records
MONOBEHAVIOUR = 114
ARRAY_INDEX = re.compile(r'^(.*)\.Array\.data\[(\d+)\]$')


@dataclass
class SyntheticObject:
    """A scene-local release object synthesized by a process_scene hook (e.g. a baked Mesh, Material or
    Texture2D). Any {'fileID': ...} PPtr dicts inside `data` are resolved when the level is written;
    `stream_data`, when set on a Texture2D, is appended to levelN.resS."""

    file_id: int
    class_id: int
    data: dict
    tree: object = None
    script: object = None
    stream_data: bytes | None = None


@dataclass
class SceneObject:
    path_id: int
    doc: object  # unityyaml.Doc or SyntheticObject


@dataclass(frozen=True)
class SceneInfo:
    """Context passed to a port's process_scene(scene, info) hook."""

    index: int
    path: str
    project: object
    db: object
    scenes: list


def _find_prefab(guid, project, db=None):
    if db is not None and guid in db.by_guid:
        return project / db.by_guid[guid].path
    if project is None:
        return None
    for meta in (project / 'Assets').rglob('*.prefab.meta'):
        if guid in meta.read_text(encoding='utf-8', errors='replace'):
            return meta.with_suffix('')
    return None


def _remap_refs(value, remap):
    """Rewrite internal {fileID: X} references (no guid or zero guid) through `remap`."""
    if isinstance(value, dict):
        if 'fileID' in value and len(value) <= 3 and set(value) <= {'fileID', 'guid', 'type'}:
            guid = value.get('guid')
            if guid in (None, '0' * 32):
                fid = int(value['fileID'])
                if fid in remap:
                    return {'fileID': str(remap[fid])}
            return dict(value)
        return {k: _remap_refs(v, remap) for k, v in value.items()}
    if isinstance(value, list):
        return [_remap_refs(v, remap) for v in value]
    return value


def _apply_property_path(fields, prop_path, value, obj_ref):
    """Apply one Prefab m_Modification entry to a YAML doc's fields dict."""
    parts = prop_path.split('.')
    # Collapse '<name>.Array.data[N]' segments into (name, index) steps.
    steps = []
    i = 0
    while i < len(parts):
        if i + 2 < len(parts) and parts[i + 1] == 'Array' and parts[i + 2].startswith('data['):
            idx = int(parts[i + 2][5:-1])
            steps.append((parts[i], idx))
            i += 3
        else:
            steps.append((parts[i], None))
            i += 1
    cur = fields
    for key, idx in steps[:-1]:
        if key not in cur or not isinstance(cur[key], (dict, list)):
            cur[key] = [] if idx is not None else {}
        cur = cur[key]
        if idx is not None:
            while len(cur) <= idx:
                cur.append({})
            cur = cur[idx]
    key, idx = steps[-1]
    use_ref = isinstance(obj_ref, dict) and int(obj_ref.get('fileID', 0)) != 0
    existing = (
        cur[key][idx] if idx is not None and isinstance(cur.get(key), list) and idx < len(cur[key]) else cur.get(key)
    )
    if use_ref or (isinstance(existing, dict) and 'fileID' in existing and not value):
        new_val = dict(obj_ref) if isinstance(obj_ref, dict) else {'fileID': '0'}
    else:
        new_val = str(value) if value is not None else ''
    if idx is not None:
        arr = cur.setdefault(key, [])
        while len(arr) <= idx:
            arr.append({})
        arr[idx] = new_val
    else:
        cur[key] = new_val


def expand_prefabs(docs, project, db=None):
    """Expand Unity 2018.2 Prefab instances (!u!1001, m_IsPrefabAsset == 0) in `docs`."""
    instances = [d for d in docs if d.class_id == 1001 and str(d.fields.get('m_IsPrefabAsset', '0')) == '0']
    if not instances or project is None:
        return docs
    used_ids = {d.file_id for d in docs}
    next_id = max(used_ids, default=1000) + 1
    by_id = {d.file_id: d for d in docs}
    out = [d for d in docs if d.class_id != 1001]
    for inst in instances:
        source = inst.fields.get('m_SourcePrefab') or inst.fields.get('m_ParentPrefab') or {}
        guid = source.get('guid')
        if not guid:
            continue
        prefab_path = _find_prefab(guid, project, db)
        if prefab_path is None or not prefab_path.is_file():
            raise FileNotFoundError(f'Prefab instance {inst.file_id}: source prefab guid {guid} not found')
        prefab_docs = [d for d in unityyaml.load(prefab_path) if not d.stripped]
        prefab_header = next((d for d in prefab_docs if d.class_id == 1001), None)
        prefab_body = [d for d in prefab_docs if d.class_id != 1001]
        remap = {}
        for d in prefab_body:
            while next_id in used_ids:
                next_id += 1
            remap[d.file_id] = next_id
            used_ids.add(next_id)
            next_id += 1
        cloned = {}
        for d in prefab_body:
            fields = _remap_refs(d.fields, remap)
            fields['m_PrefabInternal'] = {'fileID': '0'}
            if 'm_CorrespondingSourceObject' in fields:
                fields['m_CorrespondingSourceObject'] = {'fileID': '0'}
            if 'm_PrefabParentObject' in fields:
                fields['m_PrefabParentObject'] = {'fileID': '0'}
            nd = unityyaml.Doc(d.class_id, remap[d.file_id], False, d.class_name, fields)
            cloned[d.file_id] = nd
        mod = inst.fields.get('m_Modification') or {}
        # Removed components
        removed_orig = {
            int(r['fileID'])
            for r in (mod.get('m_RemovedComponents') or [])
            if isinstance(r, dict) and r.get('guid') in (None, guid)
        }
        removed_new = {remap[fid] for fid in removed_orig if fid in remap}
        if removed_new:
            for orig_fid in list(cloned):
                if orig_fid in removed_orig:
                    del cloned[orig_fid]
            for nd in cloned.values():
                if nd.class_id == 1 and 'm_Component' in nd.fields:
                    nd.fields['m_Component'] = [
                        c for c in nd.fields['m_Component'] if int(next(iter(c.values()))['fileID']) not in removed_new
                    ]
        # Property modifications
        for m in mod.get('m_Modifications') or []:
            target = m.get('target') or {}
            if target.get('guid') not in (None, guid):
                continue
            target_fid = int(target.get('fileID', 0))
            nd = cloned.get(target_fid)
            if nd is None:
                continue
            prop = m.get('propertyPath') or ''
            if prop:
                _apply_property_path(nd.fields, prop, m.get('value'), m.get('objectReference'))
        # Parent root transform if m_TransformParent is set
        parent_ref = mod.get('m_TransformParent') or {}
        parent_fid = int(parent_ref.get('fileID', 0))
        if parent_fid:
            root_go = int((prefab_header.fields.get('m_RootGameObject') or {}).get('fileID', 0)) if prefab_header else 0
            root_t = next(
                (
                    nd
                    for orig_fid, nd in cloned.items()
                    if nd.class_id in (4, 224)
                    and (
                        (root_go and int(nd.fields['m_GameObject']['fileID']) == remap.get(root_go))
                        or (not root_go and int((nd.fields.get('m_Father') or {}).get('fileID', 0)) == 0)
                    )
                ),
                None,
            )
            if root_t is not None:
                root_t.fields['m_Father'] = {'fileID': str(parent_fid)}
                parent_doc = by_id.get(parent_fid)
                if parent_doc is not None:
                    parent_doc.fields.setdefault('m_Children', []).append({'fileID': str(root_t.file_id)})
        out.extend(cloned.values())
    return out


def _collect_refs(value, out):
    """Collect (guid, fileID) pairs from any dict/list structure (YAML or SyntheticObject data)."""
    if isinstance(value, dict):
        if 'fileID' in value and len(value) <= 3 and set(value) <= {'fileID', 'guid', 'type'}:
            fid = int(value['fileID'])
            guid = value.get('guid')
            if fid and guid and guid != '0' * 32:
                out.add((guid, fid))
            return
        for k, v in value.items():
            if k not in (
                'm_PrefabParentObject',
                'm_PrefabInternal',
                'm_CorrespondingSourceObject',
                'm_PrefabInstance',
                'm_PrefabAsset',
                'm_ParentPrefab',
                'm_SourcePrefab',
                'm_RootGameObject',
            ):
                _collect_refs(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _collect_refs(v, out)


def hierarchy_paths(docs):
    """fileID -> 'Root/Child#1/...' for GameObjects, through their Transforms; #n numbers
    siblings that share a name, in their parent's child order."""
    by_id = {d.file_id: d for d in docs}
    transform_of = {}
    for d in docs:
        if d.class_id in (4, 224):
            transform_of[int(d.fields['m_GameObject']['fileID'])] = d
    names = {}

    def label(go_id, siblings):
        name = by_id[go_id].fields.get('m_Name', '')
        same = [g for g in siblings if by_id[g].fields.get('m_Name', '') == name]
        return name if len(same) < 2 else f'{name}#{same.index(go_id)}'

    def path(go_id, depth=0):
        if go_id in names:
            return names[go_id]
        t = transform_of.get(go_id)
        parent = int(t.fields.get('m_Father', {}).get('fileID', 0)) if t else 0
        if parent and depth < 256:
            father = by_id[parent]
            siblings = [
                int(by_id[int(c['fileID'])].fields['m_GameObject']['fileID'])
                for c in father.fields.get('m_Children', [])
            ]
            name = path(int(father.fields['m_GameObject']['fileID']), depth + 1) + '/' + label(go_id, siblings)
        else:
            name = by_id[go_id].fields.get('m_Name', '')
        names[go_id] = name
        return name

    for d in docs:
        if d.class_id == 1:
            path(d.file_id)
    return names


class Scene:
    """A scene's documents (and any synthesized scene-local objects) with lookups the class fixups
    and process_scene hooks need."""

    def __init__(self, path, project=None, db=None):
        self.path = path
        raw = [d for d in unityyaml.load(path) if not d.stripped]
        self.docs = expand_prefabs(raw, project, db)
        self.synthetic = {}  # file_id -> SyntheticObject
        self.by_id = {d.file_id: d for d in self.docs}
        self._next_id = max(self.by_id, default=1000) + 1

    def alloc_id(self):
        while self._next_id in self.by_id or self._next_id in self.synthetic:
            self._next_id += 1
        fid = self._next_id
        self._next_id += 1
        return fid

    def rebuild_index(self):
        self.by_id = {d.file_id: d for d in self.docs}

    def add_doc(self, class_id, class_name, fields, file_id=None):
        fid = self.alloc_id() if file_id is None else file_id
        doc = unityyaml.Doc(class_id, fid, False, class_name, fields)
        self.docs.append(doc)
        self.by_id[fid] = doc
        return doc

    def add_synthetic(self, class_id, data, file_id=None, tree=None, script=None, stream_data=None):
        fid = self.alloc_id() if file_id is None else file_id
        self.synthetic[fid] = SyntheticObject(fid, class_id, data, tree, script, stream_data)
        return fid

    def remove_ids(self, file_ids):
        drop = set(file_ids)
        if not drop:
            return
        self.docs = [d for d in self.docs if d.file_id not in drop]
        for fid in drop:
            self.by_id.pop(fid, None)
            self.synthetic.pop(fid, None)

    def all_refs(self):
        """Set of external (guid, fileID) pairs referenced by this scene's docs and synthetic objects."""
        out = set()
        for d in self.docs:
            if d.class_id not in EDITOR_ONLY:
                _collect_refs(d.fields, out)
        for s in self.synthetic.values():
            _collect_refs(s.data, out)
        return out

    def objects(self):
        items = [d for d in self.docs if d.class_id not in EDITOR_ONLY]
        items.extend(self.synthetic.values())
        order = sorted(items, key=lambda d: (d.class_id == MONOBEHAVIOUR, d.class_id, d.file_id))
        return [SceneObject(i + 1, d) for i, d in enumerate(order)]

    def components(self, go_ref):
        go = self.by_id.get(int(go_ref['fileID']))
        for c in go.fields.get('m_Component', []) if go else []:
            d = self.by_id.get(int(next(iter(c.values()))['fileID']))
            if d is not None:
                yield d

    def component(self, go_ref, class_id):
        return next((d for d in self.components(go_ref) if d.class_id == class_id), None)

    def script_component(self, go_ref, field):
        """The first MonoBehaviour on the GameObject that has the given field."""
        return next((d for d in self.components(go_ref) if d.class_id == MONOBEHAVIOUR and field in d.fields), None)
