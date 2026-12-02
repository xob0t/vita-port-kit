"""What the editor's build changes beyond copying an object's fields (see convert.py).

Each fixup in FIXUPS takes the release dict, the YAML Doc, the Project and the Scene (None for an
object in a prefab), and edits the dict in place. ASSET_FIXUPS take the dict, the Doc, the Asset and
the Project.
"""

import re
from functools import cached_property

from . import unityyaml
from .assets import REF
from .layout import build_scenes

RENDERERS = {23, 96, 120, 137, 199, 212, 331}  # Mesh, Trail, Line, SkinnedMesh, Particle, Sprite renderers, SpriteMask
# Unity's built-in tags; the project's own tags are numbered from 20000.
BUILTIN_TAGS = {
    'Untagged': 0,
    'Respawn': 1,
    'Finish': 2,
    'EditorOnly': 3,
    'MainCamera': 5,
    'Player': 6,
    'GameController': 7,
}
SPRITE_SET = re.compile(r'^  m_Sprite: \{fileID: (?!0\})', re.MULTILINE)
MATERIAL_LIST = re.compile(r'^  m_Materials:\r?\n((?:  - .*\n)*)', re.MULTILINE)


class Project:
    def __init__(self, root, db=None):
        self.root = root
        self.db = db
        self._lighting_cache = {}

    def asset_path(self, guid, hint=None):
        """Relative asset path for a GUID, using db when present or checking beside `hint`."""
        if self.db is not None:
            a = self.db.by_guid.get(guid)
            return self.root / a.path if a is not None else None
        if hint is not None:
            candidate = hint.parent / hint.stem / 'LightingData.asset'
            meta = candidate.with_name(candidate.name + '.meta')
            if meta.is_file() and guid in meta.read_text(encoding='utf-8', errors='replace'):
                return candidate
        return None

    def lighting_data(self, guid, scene_path=None):
        """Fields of the LightingDataAsset (class 1120) with this GUID, or None."""
        if guid not in self._lighting_cache:
            path = self.asset_path(guid, scene_path)
            doc = (
                next((d for d in unityyaml.load(path) if d.class_id == 1120), None) if path and path.is_file() else None
            )
            self._lighting_cache[guid] = doc.fields if doc is not None else None
        return self._lighting_cache[guid]

    @cached_property
    def tags(self):
        manager = unityyaml.meta(self.root / 'ProjectSettings' / 'TagManager.asset')['TagManager']
        tags = dict(BUILTIN_TAGS)
        for i, tag in enumerate(manager.get('tags') or []):
            tags[tag] = 20000 + i
        return tags

    @cached_property
    def sprite_materials(self):
        """(GUID, fileID) of each material that a SpriteRenderer or SpriteMask with a sprite uses, in
        the build's scenes or in a prefab."""
        files = [self.root / s['path'] for s in build_scenes(self.root)]
        files += sorted((self.root / 'Assets').rglob('*.prefab'))
        used = set()
        for path in files:
            for doc in path.read_text(encoding='utf-8', errors='replace').split('\n--- !u!')[1:]:
                if doc.startswith(('212 ', '331 ')) and SPRITE_SET.search(doc):
                    block = MATERIAL_LIST.search(doc)
                    used |= {(g, int(fid)) for fid, g in REF.findall(block[1] if block else '')}
        return used


def renderer(d, doc, project, scene):
    # No baked lighting: the build writes "no lightmap" (65535) and the identity scale/offset.
    for name in ('m_LightmapIndex', 'm_LightmapIndexDynamic'):
        d[name] = 65535
    for name in ('m_LightmapTilingOffset', 'm_LightmapTilingOffsetDynamic'):
        d[name] = {'x': 1.0, 'y': 1.0, 'z': 0.0, 'w': 0.0}


def sprite_renderer(d, doc, project, scene):
    renderer(d, doc, project, scene)
    # Loading a renderer whose sprite is gone (room templates lose theirs) clears the flag.
    d['m_WasSpriteAssigned'] = bool(d['m_Sprite']['m_PathID'])


def particle_renderer(d, doc, project, scene):
    renderer(d, doc, project, scene)
    # The second material slot is the trail material.
    while len(d['m_Materials']) < 2:
        d['m_Materials'].append({'m_FileID': 0, 'm_PathID': 0})


def particle_system(d, doc, project, scene):
    # 2018's startDelay is a constant or a random pick between two: its curves are not kept.
    for curve in ('maxCurve', 'minCurve'):
        d['startDelay'][curve]['m_Curve'] = []


def game_object(d, doc, project, scene):
    d['m_Tag'] = project.tags.get(doc.fields.get('m_TagString', 'Untagged'), 0)


def mesh(d, doc, project, scene):
    # Unity 2018.2's build clears m_KeepVertices/m_KeepIndices unless the keep flag (0x20) is set in
    # m_MeshUsageFlags, even when YAML saved them as 1. Keeping them true would pin CPU copies of
    # unreadable meshes in RAM.
    keep = bool(d['m_MeshUsageFlags'] & 0x20)
    d['m_KeepVertices'] = keep
    d['m_KeepIndices'] = keep


def render_settings(d, doc, project, scene, ctx=None):
    """Copy the baked ambient probe and generated skybox reflection cubemap from the scene's
    LightingDataAsset (class 1120) when LightmapSettings references one."""
    if scene is None:
        return
    lightmap = next((o for o in scene.docs if o.class_id == 157), None)
    ref = lightmap.fields.get('m_LightingDataAsset') if lightmap is not None else None
    guid = ref.get('guid') if isinstance(ref, dict) else None
    if not guid or not int(ref.get('fileID', 0)):
        return
    data = project.lighting_data(guid, getattr(scene, 'path', None))
    if not data:
        return
    from . import convert

    probe = data.get('m_BakedAmbientProbeInLinear')
    if isinstance(probe, dict):
        d['m_AmbientProbe'] = {k: convert.number(v, 'float') for k, v in probe.items()}
    cubemaps = data.get('m_BakedReflectionProbeCubemaps') or []
    if cubemaps and ctx is not None:
        d['m_GeneratedSkyboxReflection'] = ctx.pptr(cubemaps[0], None)


def lightmap_settings(d, doc, project, scene):
    # Without baked lighting the build writes these regardless of the scene's settings.
    d['m_LightmapsMode'] = 1
    d['m_UseShadowmask'] = True


def rect_transform(d, doc, project, scene):
    """A screen space camera canvas drives its root RectTransform. The editor build writes the
    values for its batch mode screen (640x480) scaled by the CanvasScaler; the player recomputes
    them every frame, so only their shape matters. A prefab keeps its values as saved."""
    if scene is None:
        return
    canvas = scene.component(doc.fields['m_GameObject'], 223)
    if canvas is None or canvas.fields.get('m_RenderMode') != '1':
        return
    scaler = scene.script_component(doc.fields['m_GameObject'], 'm_ReferenceResolution')
    height = float(scaler.fields['m_ReferenceResolution']['y']) if scaler else 480.0
    d['m_LocalPosition'] = {'x': 0.0, 'y': 0.0, 'z': float(canvas.fields.get('m_PlaneDistance', 100))}
    d['m_LocalScale'] = {'x': 1.0, 'y': 1.0, 'z': 1.0}
    d['m_SizeDelta'] = {'x': height * 640 / 480, 'y': height}
    d['m_Pivot'] = {'x': 0.5, 'y': 0.5}


FIXUPS = {
    1: game_object,
    43: mesh,
    104: render_settings,
    157: lightmap_settings,
    198: particle_system,
    199: particle_renderer,
    212: sprite_renderer,
    224: rect_transform,
}
for _cid in RENDERERS - {199, 212}:
    FIXUPS[_cid] = renderer


def fixup(class_id, d, doc, project, scene, ctx=None):
    fn = FIXUPS.get(class_id)
    if fn is None:
        return
    if fn is render_settings:
        fn(d, doc, project, scene, ctx)
    else:
        fn(d, doc, project, scene)


def sprite(d, doc, asset, project):
    # The build keys a sprite's render data by the sprite's own asset and fileID.
    from . import convert

    d['m_RenderDataKey'] = (convert.guid_words(asset.guid), doc.file_id)


def material(d, doc, asset, project):
    sprite_material(d, (asset.guid, doc.file_id), project)


def sprite_material(d, key, project):
    """The editor enables ETC1_EXTERNAL_ALPHA on every material that a SpriteRenderer or SpriteMask
    with a sprite uses, whatever the shader and the texture format. Built-in materials too."""
    keywords = d['m_ShaderKeywords'].split()
    if key in project.sprite_materials and 'ETC1_EXTERNAL_ALPHA' not in keywords:
        d['m_ShaderKeywords'] = ' '.join(['ETC1_EXTERNAL_ALPHA', *keywords])


# Fixups that need the asset the object comes from: f(release dict, YAML doc, Asset, Project).
ASSET_FIXUPS = {21: material, 213: sprite}


# A 2D collider takes its sprite tiling from its sprite renderer (sprite_tiling.py).
def collider_in_scene(d, doc, project, scene):
    from . import sprite_tiling

    sprite_tiling.in_scene(d, doc, project, scene)


def collider_in_prefab(d, doc, asset, project):
    from . import sprite_tiling

    sprite_tiling.in_prefab(d, doc, asset, project)


FIXUPS[60] = FIXUPS[61] = collider_in_scene
ASSET_FIXUPS[60] = ASSET_FIXUPS[61] = collider_in_prefab
