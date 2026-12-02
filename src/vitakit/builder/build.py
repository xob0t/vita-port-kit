"""Build a player's data from the translated project, without Unity.

    python -m vitakit.builder.build [--platform vita|windows] [--out dir] [--only level0,...] [--compare]

Writes Media/ (PS Vita) or <exe>_Data/ (Windows) under the output folder. --compare checks every written file
against the platform's reference build byte for byte and reports the first difference.

Targets: 'vita' builds work/<slug>-<version>-vita for the PS Vita (header platform 30); 'windows' builds the PC
project work/<slug>-<version> for Windows x64 (header platform 19), with Direct3D 11 shaders, PCM audio and the
Windows managers (windows_build.py registers the class builders in IMPORTED_FOR['windows']; an installed editor
provides the player).
"""

import argparse
import collections
import copy
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from . import (
    animation,
    audio,
    builtin_copies,
    builtin_extra,
    bundles,
    classes,
    convert,
    hooks,
    imported,
    managers,
    mixer,
    paths,
    shader_object,
    textures,
    typehash,
)
from . import preload as preloadlib
from . import scene as scenelib
from . import scripts as scriptlib
from .layout import Layout
from .paths import progress
from .placement import AssetContext, Placement, first_path_id
from .writer import SerializedWriter, TypeHashes

DEFAULT_RESOURCES = '0000000000000000e000000000000000'
WINDOWS_PLAYER = paths.INSTALLED_EDITOR_DATA / 'PlaybackEngines' / 'windowsstandalonesupport' / 'Variations'
WINDOWS_PLAYER = WINDOWS_PLAYER / 'win64_nondevelopment_mono'
# The Windows player's data folder: <the PC executable's name>_Data.
WINDOWS_DATA = f'{paths.PORT.game.exe.rsplit(".", 1)[0]}_Data'


@dataclass(frozen=True)
class Target:
    name: str
    platform: int  # BuildTarget in the serialized files' header
    project: Path  # the Unity project the data comes from
    data_dir: str  # the data folder under the output folder
    reference: Path  # the data folder of the build Unity made, for --compare
    default_resources: Path  # the player's 'unity default resources' (Texture2D and Sprite hashes)
    work: Path  # scratch space for caches keyed by path only


TARGETS = {
    'vita': Target(
        'vita',
        30,
        paths.PROJECT,
        'Media',
        paths.REFERENCE_MEDIA,
        paths.PSP2_PLAYER / 'Data' / 'Resources' / 'unity default resources',
        paths.WORK,
    ),
    'windows': Target(
        'windows',
        19,
        paths.SHARED_WORK / f'{paths.SLUG}-{paths.TARGET}',
        WINDOWS_DATA,
        paths.PORT.builds / f'{paths.SLUG}-{paths.TARGET}' / WINDOWS_DATA,
        WINDOWS_PLAYER / 'Data' / 'Resources' / 'unity default resources',
        paths.WORK / 'windows',
    ),
}


def use_target(target):
    """Point the modules that read paths.PROJECT at call time, or keep caches keyed by path
    under paths.WORK, at the target's project and scratch folder. The PS Vita target leaves them
    as they are; one process builds one target."""
    if target.name == 'vita':
        return
    from . import assets

    target.work.mkdir(parents=True, exist_ok=True)
    assets.PROJECT, assets.WORK = target.project, target.work  # Asset.docs, the asset index cache
    scriptlib.WORK = target.work  # Scripts.managed copies the project's DLLs here


class SceneContext(AssetContext):
    """References from a scene: its own objects by fileID, assets through the placement."""

    def __init__(self, placement, file_name, pid_of, scripts, monoscripts):
        super().__init__(placement, file_name, None, scripts, monoscripts)
        self.pid_of = pid_of

    def pptr(self, ref, node):
        fid = int(ref.get('fileID', 0))
        if fid == 0:
            return {'m_FileID': 0, 'm_PathID': 0}
        if ref.get('guid') in (None, '0' * 32):
            return {'m_FileID': 0, 'm_PathID': self.pid_of.get(fid, 0)}
        return super().pptr(ref, node)


def resolve_synthetic_pptrs(value, ctx):
    """Resolve any YAML-style {'fileID': ...} PPtr dicts inside a SyntheticObject's release data."""
    if isinstance(value, dict):
        if 'fileID' in value and len(value) <= 3 and set(value) <= {'fileID', 'guid', 'type'}:
            return ctx.pptr(value, None)
        return {k: resolve_synthetic_pptrs(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_synthetic_pptrs(v, ctx) for v in value]
    if isinstance(value, tuple):
        return tuple(resolve_synthetic_pptrs(v, ctx) for v in value)
    return value


class Build:
    def __init__(self, out, platform='vita'):
        hooks.load()
        self.target = TARGETS[platform]
        use_target(self.target)
        self.root = self.target.project  # the Unity project; class builders read assets under it
        self.out = out
        self.streams = {}  # '<file>.resS' / '<file>.resource' -> bytearray the class builders append to
        self.media = out / self.target.data_dir
        self.layout = Layout(project=self.root)
        shared = [f'sharedassets{i}.assets' for i in range(len(self.layout.scenes))]
        self.files = [*shared, 'resources.assets', 'globalgamemanagers.assets']
        self.placement = Placement(self.layout, self.files)
        self.scripts = scriptlib.Scripts(self.root)
        self.project = classes.Project(self.root, db=self.layout.db)
        self.entries = managers.monoscripts(self.layout, self.root)
        self.monoscripts = managers.monoscript_ids(self.entries)
        managers.register(self.placement, self.entries)
        self.preloader = preloadlib.Preload(self.layout, self.placement, self.root)
        self.imported = self.IMPORTED_FOR[platform]
        self.bundle_objects = {}  # a bundle's file -> its [(guid, fileID, class ID)] (bundles.py)
        self.trees = {}
        self.written = set()  # the data files this build wrote (make.py removes the others: stale ones)
        version = convert.VERSION

        def script_info(script):
            model = self.scripts.model(script)
            if model is None:
                raise LookupError(f'no serialization model for the script {script}')
            asm, ns, name = script
            return typehash.script_id(name, ns, asm), typehash.script_hash(model, version), self.monoscripts[script]

        overrides = (
            managers.player_type_hashes()
            if platform == 'vita'
            else self.texture_sprite_hashes(self.target.default_resources)
        )
        self.hashes = TypeHashes(script_info, overrides)

    @staticmethod
    def texture_sprite_hashes(player=TARGETS['vita'].default_resources):
        """Texture2D, Mesh and Sprite type hashes. UnityPy's TPK trees for these differ from the
        player's, so they come from the player's own unity default resources."""
        from .container import parse_serialized

        out = {}
        for t in parse_serialized(player.read_bytes()).types:
            if t.class_id in (28, 43, 213):
                out[t.class_id] = t.old_type_hash
        return out

    def script_tree(self, script):
        if script not in self.trees:
            model = script and self.scripts.model(script)
            self.trees[script] = self.scripts.release_tree(model) if model else None
        return self.trees[script]

    def level(self, index):
        name = f'level{index}'
        sc = self.layout.loaded_scenes.get(index)
        if sc is None:
            sc = scenelib.Scene(self.root / self.layout.scenes[index]['path'], project=self.root, db=self.layout.db)
        objects = sc.objects()
        pid_of = {o.doc.file_id: o.path_id for o in objects}
        ctx = SceneContext(self.placement, name, pid_of, self.scripts, self.monoscripts)
        mbs = [o.doc for o in objects if o.doc.class_id == 114 and not isinstance(o.doc, scenelib.SyntheticObject)]
        self.scripts.load_models({self.scripts.resolve(d.fields['m_Script'], d.fields) for d in mbs} - {None})
        out = SerializedWriter(name, self.target.platform)
        for o in objects:
            cid, doc = o.doc.class_id, o.doc
            if isinstance(doc, scenelib.SyntheticObject):
                data = resolve_synthetic_pptrs(copy.deepcopy(doc.data), ctx)
                if doc.stream_data is not None and cid == 28:
                    data['image data'] = b''
                    data['m_StreamData'] = imported.stream(self, name).add(doc.stream_data)
                out.add(o.path_id, cid, data, doc.tree, doc.script)
                continue
            tree, script = None, None
            if cid == 114:
                script = self.scripts.resolve(doc.fields['m_Script'], doc.fields)
                tree = self.script_tree(script)
            ctx.fields = doc.fields
            data, _ = convert.convert(cid, doc.fields, ctx, tree)
            classes.fixup(cid, data, doc, self.project, sc, ctx)
            out.add(o.path_id, cid, data, tree, script)
        return out.write(self.hashes)

    # Builders the other modules provide, by class: f(build, file_name, guid, file_id, asset) ->
    # (data, tree) or None while that class is not done yet. Stream data goes through self.streams.
    # IMPORTED is the PS Vita's table; a build uses IMPORTED_FOR[its platform] (windows_build.py
    # fills the Windows one). A port's hooks file can replace an entry.
    IMPORTED: ClassVar[dict] = {}
    IMPORTED_FOR: ClassVar[dict] = {'vita': IMPORTED, 'windows': {}}

    def shared(self, file_name):
        """A sharedassetsN.assets / resources.assets / globalgamemanagers.assets file. Returns (bytes,
        classes that could not be built yet)."""
        objects = self.layout.objects(file_name)
        start = first_path_id(file_name)
        out = SerializedWriter(file_name, self.target.platform)
        missing = collections.Counter()
        if start == 2:  # sharedassetsN.assets and globalgamemanagers.assets open with their PreloadData
            out.add(1, 150, self.preloader.preload(file_name))
        if file_name == 'globalgamemanagers.assets':
            for s in self.entries:
                out.add(s.path_id, 115, dict(s.fields))
        db = self.layout.db
        mbs = [db.by_guid[g].docs[fid] for g, fid, cid in objects if cid == 114]
        self.scripts.load_models({self.scripts.resolve(d.fields['m_Script'], d.fields) for d in mbs} - {None})
        for i, (g, fid, cid) in enumerate(progress.track(objects, 'Objects')):
            data, tree, script = self.make(file_name, g, fid, cid)
            if data is None:
                missing[cid] += 1
                continue
            out.add(start + i, cid, data, tree, script)
        return out.write(self.hashes), missing

    def objects(self, file_name):
        """[(guid, fileID, class ID)] of the objects a file holds, in path ID order."""
        if file_name in self.bundle_objects:
            return self.bundle_objects[file_name]
        return self.layout.objects(file_name)

    def make(self, file_name, g, fid, cid):
        """(data, tree, script) of one asset object as file_name holds it (data None: its class can't be
        built yet). References go through self.placement."""
        db = self.layout.db
        a = db.by_guid.get(g)
        tree, script, data = None, None, None
        if a is not None and a.is_yaml:
            doc = a.docs[fid]
            ctx = AssetContext(self.placement, file_name, g, self.scripts, self.monoscripts)
            ctx.fields = doc.fields
            if cid == 74:
                data = animation.clip(doc, ctx)
            elif cid == 91:
                data = animation.controller(doc, ctx, a, db)
            elif cid == 241:
                data = mixer.mixer(doc, ctx, a)
            else:
                if cid == 114:
                    script = self.scripts.resolve(doc.fields['m_Script'], doc.fields)
                    tree = self.script_tree(script)
                data, _ = convert.convert(cid, doc.fields, ctx, tree)
                if cid in classes.FIXUPS:
                    classes.FIXUPS[cid](data, doc, self.project, None)
                if cid in classes.ASSET_FIXUPS:
                    classes.ASSET_FIXUPS[cid](data, doc, a, self.project)
        elif cid in self.imported:
            made = self.imported[cid](self, file_name, g, fid, a)
            if made:
                data, tree = made
        return data, tree, script

    def globalgamemanagers(self):
        out = SerializedWriter('globalgamemanagers', self.target.platform)
        if self.target.name == 'windows':
            from . import windows_managers

            objects = windows_managers.managers(self.layout, self.placement, self.entries, self.root)
        else:
            objects = managers.managers(self.layout, self.placement, self.entries)
        for path_id, class_id, data in objects:
            out.add(path_id, class_id, data)
        return out.write(self.hashes)

    def write(self, name, data):
        path = self.media / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # A new file: writing in place would change every hard link to it too (e.g. builds composed with
        # hard-linked copies of a previous build folder).
        path.unlink(missing_ok=True)
        path.write_bytes(data)
        self.written.add(name)


Build.IMPORTED[83] = audio.imported
Build.IMPORTED[48] = shader_object.imported
Build.IMPORTED[21] = builtin_copies.material
imported.register(Build)  # textures, sprites, fonts, font materials, text assets


def compare(name, data, reference=paths.REFERENCE_MEDIA):
    ref = (reference / name).read_bytes()
    if ref == data:
        return 'identical'
    first = next((i for i, (a, b) in enumerate(zip(ref, data, strict=False)) if a != b), min(len(ref), len(data)))
    return f'differs at byte {first} (sizes {len(data)} vs reference {len(ref)})'


def write_streams(build, names, compare_files=False):
    """Writes the named streams of build.streams and drops them, so they don't stay in memory
    for the rest of the build."""
    for name in names:
        data = build.streams.pop(name, None)
        if data is None:
            continue
        build.write(name, data)
        progress.written(name, len(data), note=compare(name, data, build.target.reference) if compare_files else '')


def write_all(build, only=frozenset(), compare_files=False):
    """Writes every file of the player's data (or those named in `only`), with a line for each."""
    paths.builtin_shaders()
    ref = build.target.reference
    levels = [i for i in range(len(build.layout.scenes)) if not only or f'level{i}' in only]
    shared = [name for name in build.files if not only or name in only]
    extra, ggm = 'Resources/unity_builtin_extra', 'globalgamemanagers'
    rest = [name for name in (extra, ggm) if not only or name in only]
    # AssetBundles by their names (levels/1-1), or all of them with StreamingAssets
    names = bundles.bundle_names(build.layout.db) if paths.OPTIONS['asset_bundles'] else {}
    wanted = sorted(n for n in names if not only or n in only or 'StreamingAssets' in only)

    def done(name, data, start, missing=None):
        build.write(name, data)
        note = compare(name, data, ref) if compare_files else ''
        progress.written(name, len(data), time.time() - start, note, missing)
        files.advance()

    total = len(levels) + len(shared) + len(rest) + len(wanted)
    with progress.display(), progress.step('Data files', total=total, timed=True) as files:
        for i in levels:
            files.note(f'level{i}')
            start = time.time()
            done(f'level{i}', build.level(i), start)
            write_streams(build, [f'level{i}.resS'], compare_files)
        for name in shared:
            files.note(name)
            start = time.time()
            data, missing = build.shared(name)
            done(name, data, start, missing)
            # Only building a file appends to its streams, so they are complete.
            write_streams(build, [f'{name}.resS', audio.resource_name(name)], compare_files)
        if extra in rest:
            files.note(extra)
            start = time.time()
            if build.target.name == 'windows':
                from . import windows_builtin_extra

                data = windows_builtin_extra.build_extra(build)
            else:
                data = builtin_extra.build_extra(build)
            done(extra, data, start)
        if ggm in rest:
            files.note(ggm)
            start = time.time()
            done(ggm, build.globalgamemanagers(), start)
        write_streams(build, list(build.streams), compare_files)
        for name in wanted:
            files.note(name)
            start = time.time()
            inside, missing = bundles.Bundle(build, name, names[name]).files()
            path = f'StreamingAssets/{name}'
            build.write(path, bundles.unityfs(inside))
            note = compare_bundle(path, inside, ref) if compare_files else ''
            progress.written(path, sum(len(d) for _, d in inside), time.time() - start, note, missing)
            files.advance()
        if not only or 'StreamingAssets' in only:
            copy_streaming_files(build)
    use = textures.CACHE_USE
    if use['cache'] or use['encoded']:
        progress.console.print(
            f'Textures: {use["cache"]} of {use["cache"] + use["encoded"]} from the cache, {use["encoded"]} encoded'
        )


def compare_bundle(path, inside, reference=paths.REFERENCE_MEDIA):
    """How a bundle's files compare with the reference bundle's (the bytes inside: LZ4 differs)."""
    theirs = dict(bundles.read_unityfs((reference / path).read_bytes()))
    if [n for n, _ in inside] != list(theirs):
        return f'other files: {[n for n, _ in inside]} vs {list(theirs)}'
    differ = [n.rsplit('.', 1)[-1] if '.' in n else 'serialized' for n, d in inside if d != theirs[n]]
    return 'identical' if not differ else 'differs: ' + ', '.join(differ)


def copy_streaming_files(build):
    """The project's StreamingAssets files (SaveIcon.png), which the build copies as they are."""
    source = build.root / 'Assets' / 'StreamingAssets'
    for path in sorted(source.rglob('*')):
        if path.is_file() and path.suffix != '.meta':
            build.write(f'StreamingAssets/{path.relative_to(source).as_posix()}', path.read_bytes())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--platform', choices=sorted(TARGETS), default='vita')
    parser.add_argument(
        '--out', type=Path, help="default: the pipeline's builds/<slug>-<version>-vita, -builder for windows"
    )
    parser.add_argument('--only', default='')
    parser.add_argument('--compare', action='store_true')
    args = parser.parse_args(argv)
    hooks.load()
    only = set(filter(None, args.only.split(',')))
    if args.platform == 'windows':
        from . import windows_build

        windows_build.register(Build)
        out = args.out or paths.PORT.builds / f'{paths.SLUG}-{paths.TARGET}-builder'
        write_all(Build(out, args.platform), only, args.compare)
        return 0
    out = args.out or paths.OUT
    with paths.build_lock('builder: build.py, the data alone'):
        if paths.OPTIONS['incomplete_marker']:
            # The data alone: the code module may not match it until make.py builds the whole player again.
            marker = paths.build_incomplete(out)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                f'build.py (the data alone) started {time.strftime("%Y-%m-%d %H:%M:%S")}', encoding='utf-8'
            )
        with progress.step('Reading the project'):
            build = Build(out)
        write_all(build, only, args.compare)
    return 0


if __name__ == '__main__':
    sys.exit(main())
