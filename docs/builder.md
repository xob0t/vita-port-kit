# The PS Vita builder (`vitakit.builder`)

The builder makes the PS Vita player from a port's translated Unity 2018.2 project without running Unity: the serialized data, the streams, the AssetBundles, the IL2CPP code module, and the build folder around them.
A port can run it directly or through a thin shim in `tools/builder/`:

```
python -m vitakit.builder.make [--out dir] [--vpk] [--serial]
python -m vitakit.builder.build [--platform vita|windows] [--out dir] [--only level0,...] [--compare]
python -m vitakit.builder.il2cpp [--out dir] [--file-count N] [--force] [--compare] [--list-unity-files]
python -m vitakit.builder.package [--out dir] [--compare]
python -m vitakit.builder.windows [--out dir] [--data dir | --own-data] [--compare] [--run seconds]
python -m vitakit.builder.check_<name> ...
```

The port is found from the working directory or `VITAKIT_PORT_ROOT` (`vitakit.port`).

## Where it reads and writes

`paths.py` derives everything from the port's `port.toml` (`vitakit.port`) and the shared tools folder (`vitakit.home`):

| Name | Path |
| --- | --- |
| `PROJECT` | `work/<slug>-<target>-vita`, the translated project |
| `OUT` | `builds/<slug>-<target>-vita[-diag]`, the pipeline's build folder |
| `REFERENCE` | `builds/<slug>-<target>-vita-unity[-diag]`, the editor's build the checks compare with |
| `WORK` | `work/builder`, the builder's caches and scratch files |
| `EDITOR_DATA` | `<HOME>/unity-<target>/Editor/Data` (setup's extracted files), else `<EDITORS>/<target>/Editor/Data` |
| `INSTALLED_EDITOR_DATA` | `<EDITORS>/<target>/Editor/Data` (the Windows target's player) |
| `SDK` | `common.vita_sdk()`: `SCE_PSP2_SDK_DIR` (this process's, else the user's or the machine's), else `<HOME>/psp2-sdk/sdk`, where setup puts the SDK it downloads |

`<HOME>` is `%LOCALAPPDATA%\vita-port-kit` (`VITA_PORT_KIT_HOME`), `<EDITORS>` is `%LOCALAPPDATA%\Unity\Editors`.
The builder never reads a port's `tools/external` or `tools/downgrade/common.py`.
The .NET SDK that builds TypeModelGen is `vitakit.common.DOTNET`.
Unity's built-in shader source is downloaded once into `WORK/builtin_shaders`, pinned by hash.

## Module map

Entry points:

- `make.py`: the whole player in one go (`package`, `build`, `il2cpp`, the port's `finish` hook); `--vpk` invokes the port's `package` hook.
- `build.py`: the data files (levels, sharedassets, resources, globalgamemanagers, `unity_builtin_extra`, streams, AssetBundles, StreamingAssets); `--platform windows` builds Windows x64 Mono data.
- `il2cpp.py`: UnityLinker and `il2cpp.exe` without the editor, the code module and its object cache.
- `package.py`: the build folder around the data (player, modules, `sce_sys`, `param.sfo`).
- `windows.py`: a runnable Windows player around the Windows data.

Data:

- `layout.py`: which file each asset goes to, and the order of objects in it.
- `placement.py`, `references.py`, `preload.py`: path IDs, references between files, `PreloadData`.
- `assets.py`: the project's asset index (cached in `WORK/assetdb-<version>.pickle`).
- `scene.py`, `scene_edit.py`, `mesh_ops.py`, `classes.py`, `convert.py`, `unityyaml.py`: YAML objects into release type trees, plus generic scene-graph editing, mesh combining and atlas texture helpers for `process_scene` hooks.
- `scripts.py`, `typemodel.py` (+ `typemodel/Program.cs`, `Gen.csproj`), `typehash.py`, `clrmeta.py`: MonoBehaviour field models, their type trees and hashes.
- `managers.py`, `editor_settings.py`: `globalgamemanagers` and the settings the editor builds with.
- `animation.py`, `mixer.py`: AnimationClips, AnimatorControllers, AudioMixers.
- `imported.py`, `textures.py`, `bc1a.py`, `sprite_tiling.py`, `fonts.py`: imported textures, sprites, fonts, text assets.
- `audio.py`, `audio_kernel.py`, `hevag.py`, `fsb5.py`: AudioClips, the importer's mono mix and resampler, HEVAG, FSB5 banks.
- `shader_object.py`, `shaderlab.py`, `psp2cgc.py`, `gxp.py`, `shader_bindings.py`, `shader_blob.py`, `builtin_extra.py`, `builtin_copies.py`: Shader objects compiled with `psp2cgc`, `unity_builtin_extra`, built-in material copies.
- `writer.py`, `container.py`, `bundles.py`, `lz4unity.py`: serialized files, UnityFS bundles, Unity's LZ4 r131.
- `windows_build.py`, `windows_managers.py`, `windows_builtin_extra.py`, `windows_shaders.py`, `windows_audio.py`, `dx11.py`: the Windows target.

Kit plumbing:

- `paths.py`: the paths above, the build lock, the incomplete marker.
- `options.py`: the `[builder]` table of `port.toml`.
- `hooks.py`: the port's hooks.
- `ui.py`: the progress display (`vitakit.downgrade.progress`), imported by the modules as `paths.progress`.

Verification checks (each compares against an editor reference build; none needs to run for a normal build): `check_animation`, `check_assets`, `check_audio`, `check_builtin_extra`, `check_imported`, `check_layout`, `check_levels`, `check_managers`, `check_mixer`, `check_shader_compile`, `check_shader_objects`, `check_shaders`, `check_textures` (+ `texture_reference/TexRefBuild.cs`), `check_typehash`, `check_dx11`, `check_windows`, `check_windows_shaders`; `reference.py` is their shared helper.

The non-Python files (`typemodel/Program.cs`, `typemodel/Gen.csproj`, `texture_reference/TexRefBuild.cs`) ship inside the package.

## Options: `port.toml [builder]`

Every key is optional except `content_id`.
An unknown key stops the builder.

| Key | Default | What it does |
| --- | --- | --- |
| `content_id` | (required) | PlayerSettings' `psp2ContentID` (`param.sfo`, `ApplicationInfo`'s title ID) |
| `short_title` | `[game] name` | `psp2ShortTitle` (`param.sfo`'s `STITLE`) |
| `memory_expansion_mode` | `"3"` | `psp2MemoryExpansionMode` (`ExpandBy109MB`) |
| `app_version` | the port's latest release tag | `psp2AppVersion`, `param.sfo`'s `APP_VER` (`"XX.YY"`); see App version below |
| `player_name` | `<slug>-<major>.<minor>` | the player's `.self` and `.bat` names in the build folder |
| `build_guid_seed` | `<slug>-vita` | `BuildSettings`'s `m_BuildGUID` is `uuid5(URL, seed + ':' + the scenes)` |
| `execution_order` | `{}` | `{"Namespace.Type" = order}`: script orders the editor gives types with no attribute or plugin meta (`EventSystem`'s `-1000` is always present) |
| `imported_order` | `"fileid"` | imported files' objects in a serialized file by fileID then GUID; `"guid"` by GUID then fileID |
| `missing_scripts` | `"error"` | a MonoBehaviour whose script doesn't resolve stops the build; `"empty"` writes it as Unity writes a missing script |
| `game_controllers` | `false` | AnimatorControllers taken from the game's own files when one of the same name plays the same clips (for newer controllers the builder cannot bake) |
| `texture_resize` | `false` | `false` refuses what 2018.2 would downscale; `"importer"` applies `maxTextureSize` and `nPOTScale` as Unity 2018.2's importer does (leaving `nPOTScale=0` sprites at their own size); `true` also scales every compressed texture to powers of two |
| `texture_mipmaps` | `true` | `false` stores one level whatever the importer says |
| `dxt1_punch_alpha` | `false` | DXT1 asked for an image with alpha: one-bit alpha (`bc1a.py`), and RGBA32 instead of RGB24 where the PS Vita cannot compress |
| `asset_bundles` | `true` | `false` skips building AssetBundles declared via `assetBundleName` in `.meta` files |
| `code_module_beside_data` | `false` | `make.py` builds the code module on a thread beside the data pass (`--serial` turns it off for one run) |
| `remove_stale` | `false` | `make.py` removes data files an older build left in the folder that this one did not write |
| `incomplete_marker` | `false` | `<out>.incomplete` beside the folder while `make.py` (or `build.py` alone) writes it |
| `build_lock` | `false` | `build.py` and `make.py`, run on their own, hold the `vita-build` lock while they write |
| `build_lock_wait` | `1800` | seconds they wait for it |
| `shared_work` | `false` | `work/` and `EDITOR_DATA` with their junctions resolved, so worktrees and build snapshots share the caches |
| `hooks` | none | a Python file, relative to the port's root, that registers hooks |

## App version

The version the PS Vita shows for the app (`param.sfo`'s `APP_VER`, `PlayerSettings`'s `psp2AppVersion`) comes from `vitakit.version`:

- In a git checkout, the latest tag matching `v[0-9]*` reachable from `HEAD` (`git describe --tags --abbrev=0 --match "v[0-9]*"`).
- Outside git (for example a release ZIP created with `git archive`), a `VERSION` file at the port's root.
- `vMAJOR.MINOR.PATCH` becomes `0M.mp` and `vMAJOR.MINOR` becomes `0M.m0` (`v1.4.3` is `01.43`, `v1.2` is `01.20`).
- No such tag, or a part that is not a single digit (`v1.10`, `v1.2.3-rc`), falls back to `01.00`, and the log explains why.

`[builder] app_version = "01.23"` overrides it.
The build logs `App version 01.43 (tag v1.4.3)`; the pipeline passes the same value to editor PS Vita builds (`-vitaAppVersion`, which the kit's `DowngradeBuild.cs` writes to `PlayerSettings.PSVita.appVersion`).
`psp2MasterVersion` (`param.sfo`'s `VERSION`) stays `01.00`.

Build from a checkout that has its tags (a shallow CI clone needs `fetch-depth: 0` or `fetch-tags: true`).
For release ZIPs created with `git archive`, add a two-line setup to the port repository:

1. Add one line to `.gitattributes`:
   ```
   VERSION export-subst
   ```
2. Commit a `VERSION` file at the port's root containing:
   ```
   $Format:%(describe:tags=true,match=v[0-9]*)$
   ```

When `git archive` exports a tag (or any commit reachable from a tag), git substitutes the tag name into `VERSION`, and `vitakit.version` strips any `-N-g<sha>` describe suffix before formatting `XX.YY`.

## Hooks

The file named by `[builder] hooks` runs once, before the builder reads any hook or extension table (never during `paths`'s own import, so a hooks file can safely import and update `shader_object`, `animation`, `build` or `managers`), as a module of its own (not on `sys.path`).
It registers what it provides with `vitakit.builder.hooks.register(name, value)` (or `add` for `il2cpp_patch`, which accepts multiple entries):

| Hook | Called | With |
| --- | --- | --- |
| `finish` | `make.make`, after the data and the code module | `finish(out)`: post-build steps on the folder (such as `reproducible_player_data(out / 'Media')`, `native_plugins(out)`, `boot_config(out)`) |
| `package` | `make.py --vpk` | `package(out)`: the port's `package_vita` |
| `record` | the end of `make.make` | `record(out, {'data_files', 'data_seconds', 'code_times', 'code_seconds', 'code_runs'})`; `record.data_files(out)`, if present, gives the file count the parallel code module starts with |
| `lock` | `paths.build_lock` | a module with `ours(name)`, `take(name, holder, wait, process=True)`, `release(name, holder)`; default `vitakit.downgrade.lock` |
| `texture_repack` | `textures.texture`, `textures.sprite` | a module with `marked(settings)`, `layout(asset_path, settings, (w, h))` and `compose(rgba, layout)` |
| `ui_sprite_guids` | `textures.uniform_scale` (`texture_resize` only) | `ui_sprite_guids()` -> the GUIDs of the textures UGUI draws |
| `extra_scenes` | `layout.build_scenes` | `extra_scenes(project)` -> scene paths or `EditorBuildSettings` scene dicts appended after the project's enabled scenes |
| `process_scene` | `layout.Layout`, `build.Build` | `process_scene(scene, info)`: transforms a loaded `scene.Scene` (editing YAML docs and attaching `scene.SyntheticObject` scene-local assets) in build order before layout, preload and serialization |
| `il2cpp_patch` | `il2cpp.build` | objects with `patch()`, `compiler_flags()` and `stamp()` to patch `libil2cpp` sources |

The hooks file may also extend the builder's tables before they are read:

- `shader_object.SHORTHANDS`: variant shorthand directives and the keyword sets they stand for.
- `animation.CUSTOM_BINDINGS`: `(classID, property)` pairs bound by the engine.
- `build.Build.IMPORTED`: the class builders by class ID.
- `managers.EXECUTION_ORDER`: also set from `[builder] execution_order`.
