# The downgrade pipeline, setup and the shared tools

The kit holds the generic part of a port's downgrade pipeline, setup installer, requirement checks, build wrapper and console tools.
A port keeps its game's rules, its C# remainders and its `port.toml`, and calls the kit.
This page maps the modules, the shared home, the `port.toml` tables and the `Pipeline` extension API.

## Modules

| Module | What it does |
| --- | --- |
| `vitakit.common` | Environment (`env`, `setting`, `registry_env`, `effective_env`, `powershell_env`), `log`, `run`, downloads (`download`, `fetch`, `file_hash`, `github_source`, `apply_patch`), file removal (`remove_tree`, `delete`, `finish_deleting`, `replace_path`), Unity's folders (`editor_folder`, `editor_data`, `editor_exe`, `unity_files`), path limits (`MAX_ROOT`, `max_root`, `root_too_long`, `il2cpp_paths_too_long`), the PS Vita SDK (`vita_sdk`: `SCE_PSP2_SDK_DIR`, else `<HOME>/psp2-sdk/sdk`), optional audio decoder (`vgmstream`), a build's `build_incomplete` marker, export helpers (`walk`, `listing`, `scan`, `code_fingerprint`, `code_digest`, `meta_of`, `guid_for`, `stable_meta`, `folder_meta`, `game_data`, `expect`, `require`), build switches (`Switch`, `BUILD_SWITCHES`, `add_switches`, `build_switches`, `describe_switches`), output folders (`vita_suffix`, `rewritten_folder`, `project_folder`, `build_folder`) and the port's identity (`default_game`, `vita_host`, `player_exe`). |
| `vitakit.downgrade.pipeline` | The stage engine: `Pipeline` (rip, code, link, loadcheck, project, build, package, quickcode, the stage lock and the command line), `Rule`, `RuleContext`, `link_xml_rule`, and the module functions the console tools use (`title_id`, `vita_app_files`, `package_vita`, `require_complete`). |
| `vitakit.downgrade.rules` | `current_bytes`, `current_text`; `rules.project` (settings, `product_guid`, `link_xml`, native plugins, texture compression), `rules.shaders` (USCSandbox and the decompiler fixes), `rules.sprites` (sprite sheets in the game's order with its meshes). |
| `vitakit.downgrade.doctor` | The requirement checks, `preflight` (stage-specific checks with stale-shell SDK adoption) and every download pin (Unity's installers, AssetRipper, .NET, 7-Zip, vgmstream, the PS Vita SDK and its patches). Reports the shared home. |
| `vitakit.setup` | The installer (`uv run tools/setup.py`), `doctor` and `download` subcommands, and `adopt`, which seeds the shared home from a port's `tools/external`. |
| `vitakit.build` | The root `build.py`: setup, then the stages under one build lock. |
| `vitakit.downgrade.lock` | `lock.py`: the `vita-device`, `vita-build` and `pc-build` locks; the device lock is one shared file in the kit home (`VITA_DEVICE_LOCK` overrides it), with an arrival-order contender queue (`<lock>.queue/*.wait`) and protected user holds (`user\b` / `USER`). |
| `vitakit.downgrade.vita` | `vita.py`: sync, seed, install, launch, quit, logs, flags, screenshots and crash dumps on the console. |
| `vitakit.downgrade.drive` | `drive.py`: one scripted console session under the device lock (`wait`, `press`, `until`, `dark`, `do`). |
| `vitakit.downgrade.run_player` | `run_player.py`: a Windows player on a desktop of its own, muted (`mute_players.ps1`), and `player_copy`. |
| `vitakit.downgrade.livearea` | `livearea.py`: the LiveArea art from Steam's store images or a port's custom module. |
| `vitakit.downgrade.progress` | The bars, steps and lines every tool prints. |
| `vitakit.downgrade.winapi` | Job objects, Authenticode (with Organization OID and optional revocation checks), elevated runs, System32 program resolution and command lines through ctypes. |
| `vitakit.version` | The PS Vita app version (`param.sfo`'s `APP_VER`) from the port's latest `vM.m.p` tag or `VERSION` file; `[builder] app_version` overrides it. |

### The kit's C#, C and scripts

The C# sources, patches, editor scripts, the clock plugin and `mute_players.ps1` come from `vitakit.assets` (`docs/assets.md`), rendered with the port's names from `port.toml [assets]`:

- `pipeline.source('rewriter/Patches.cs')` is the port's own copy under `tools/downgrade` when it has one, else the kit's, rendered into `work/kit-assets/rewriter/Patches.cs`.
  `source('kit:rewriter/Patches.cs')` is always the kit's, for a port whose file at that path is the remainder of a split file: its parts list both, the kit's first.
  Patches are the kit's own files, never rendered.
- The compat library, the rewriter, `StubAssembly`, `SerializedLayout` and `LoadCheck` compile their parts through `source()`; `compat_defines` and `rewriter_defines` add the kit's `VITAKIT_*` switches.
  The rewriter's passes are registered by the port's `PortPasses` partial method (in its `DowngradeAssemblies.cs` remainder).
- The editor scripts: the port's `unity/*.cs` go to `Assets/Editor/Downgrade/` with stable GUIDs; the kit's go to `Assets/Editor/Downgrade/Kit/`, rendered, with GUIDs from `kit/<name>`.
  By default the project gets the kit's scripts the port has no file of the same name for (the port's copy wins); `kit_editor_scripts` lists them explicitly for a port whose files are remainders (`()` for none).
- `quickcode`'s input record covers the kit's editor scripts and decompiler patches as `kit:<path>`.
- The clock plugin: `native_plugins_built = {'clock': []}` runs the kit's `native/clock/build.py` with the port's names into `work/native/clock` (`native_clock_sources` picks its C files) and copies `<Prefix>Clock.suprx` and its bootstrap; a port's own `native/<name>/build.py` wins.
- `stubbed_libraries` runs `StubAssembly --libraries` on every other rewritten assembly to stub specific native P/Invoke DLLs.
- The `code` stage stops when the kit's compat files would go into a library named other than `<prefix>Compat`.

## The shared home

Tools are installed once per user into `vitakit.home.HOME` (`%LOCALAPPDATA%\vita-port-kit`, `VITA_PORT_KIT_HOME` overrides it), each in a versioned folder:

| Folder | What | Pinned by |
| --- | --- | --- |
| `unity-2018.2.19f1` | What setup extracts from Unity's editor and PS Vita module installers | the installers' SHA-256 and Unity's signature; adopt checks the files and the 2018.2.19f1 player |
| `assetripper-2.0.0` | AssetRipper | its zip's SHA-256 |
| `dotnet-8.0.425` | The .NET 8 SDK | Microsoft's SHA-512 |
| `mono.cecil-0.10.0-beta6` | `Mono.Cecil.dll` | the NuGet package's SHA-256 |
| `uscsandbox-563391b84911-<patches>` | USCSandbox built with a set of patches | its GitHub zip's SHA-256 and the patches' hash |
| `vita-parse-core-644b5f081c5f` | vita-parse-core | its GitHub zip's SHA-256 |
| `unigate-e16b3b08915d` | `unigate.py` | its SHA-256 |
| `7-zip-26.04` | 7-Zip, when none is installed | SHA-256 |
| `vgmstream-r2117` | `vgmstream-cli.exe` and its DLLs, when `[setup] vgmstream = true` or `common.vgmstream()` is called | its zip's SHA-256 and CLI binary SHA-256 |
| `psp2-sdk` | The PS Vita SDK in its `sdk` folder (`common.vita_sdk()`'s default), only when the machine has none (an existing `SCE_PSP2_SDK_DIR` is used where it is) | archive.org's SHA-1 |
| `downloads` | Installers while setup runs | |
| `license-check.ok` | Passed editor license checks | |
| `vita-device.lock` | The shared PS Vita console device lock (`VITA_DEVICE_LOCK` overrides it) | |
| `adopted.json` | What `adopt` copied, from where | |

Unity editors stay in `%LOCALAPPDATA%\Unity\Editors`.
`common.EXTERNAL` is `HOME`, for code that still says `EXTERNAL / '<tool>'`; prefer the versioned constants and helpers (`DOTNET`, `CECIL`, `ASSETRIPPER`, `PARSE_CORE`, `UNIGATE_SCRIPT`, `SEVEN_ZIP`, `VGMSTREAM`, `vgmstream()`, `unity_files()`, `uscsandbox_folder()`).

`uv run -m vitakit.setup adopt <port folder>` copies (never moves) a port's `tools/external/<tool>` into the home when the home lacks that version, after checking it is the pinned one; `--dry-run` reports only.
It leaves a game's own tools in the port (such as custom AssetRipper builds or native toolchains) and unpinned helpers.

## The port's `port.toml`

`[game]` and `[target]` are `vitakit.port`'s, `[assets]` is `vitakit.assets`' (`docs/assets.md`) and `[builder]` the builder's (`docs/builder.md`).
The tables below are optional; omit any key whose default already fits.

```toml
[assets]
prefix = "Example"                   # needed once the port compiles any kit file: ExampleCompat, -example-..., EXAMPLE_...
game_assembly = "Recovered.Example"

[vita]
title_id = "EXMP00001"               # required: the app's title ID
data_folder = "example"              # ux0:data/<data_folder>: args.txt, log.txt (default: the slug)
saves_folder = "Example"             # the game's saves (default: data_folder)
test_saves = false                   # true: scripted launches save to <data_folder>/test
shot_style = "folder"                # drive.py's screenshots: "folder" or "prefix"
shot_flags = ["-example-shots"]      # with "prefix"
host_fallbacks = []                  # extra env vars checked after <PREFIX>_VITA_HOST and VITA_HOST

[setup]
vita = "builder"                     # "editor": the PS Vita player is built with the Unity editor
targets = ["windows", "il2cpp", "vita"]  # targets setup and doctor cover (e.g. ["vita"] for Vita-only ports)
vgmstream = false                    # true: setup installs pinned vgmstream and doctor checks it
command = "uv run tools/setup.py"
module = "setup_steps"               # tools/downgrade/setup_steps.py: steps(setup), the port's own installs

[downgrade]
compat_name = "ExampleCompat"        # default <[assets] prefix>Compat, else <Slug>Compat
compat_guid = "..."                  # default guid_for('plugin', compat_name)
player_exe = "Example.exe"           # the Windows player, when not the game's exe
scenes_option = "-exampleScenes"     # default -<[assets] flag>Scenes, else -<slug>Scenes
uscsandbox_patches = ["swizzle", "staterefs", "tiers"]  # subset of USCSandbox patches to apply
assemblies_suffix = true             # false: work/assemblies-<version> for the PS Vita too
vita_data_switch = "EXAMPLE_VITA_DATA"  # optional switch giving a Windows build the PS Vita's defaults
desktop = "example-runs"             # run_player's desktop (default <slug>-runs)
patcher_usse = true                  # false: eboot.bin keeps Unity's 512 KB shader patcher USSE memory (default true: 1 MB)

[paths]
longest = { vita = 137 }             # the deepest file a build writes below the repository, per target
long_paths_off = 188                 # the game's deepest export file, while Windows' long paths are off
assetripper = "tools/external/assetripper-custom/AssetRipper.GUI.Free.exe"  # optional: port's own AssetRipper (relative to port root, or absolute); doctor checks it, setup skips the stock copy and Pipeline.assetripper() defaults to it

[doctor]
gog_id = "1234567890"
game_code_file = "Managed/Assembly-CSharp.dll"  # or "GameAssembly.dll" for IL2CPP PC releases
first_build_gb = { windows = 13, il2cpp = 14, vita = 13 }
rebuild_gb = { windows = 4, il2cpp = 5, vita = 4 }
rip_gb = 3
# python_modules = { ... }           # replaces doctor.PYTHON_MODULES (defaults to the kit's dependencies)
extra_python_modules = { av = "PyAV" }  # adds port-only Python packages on top of the defaults
module = "doctor_checks"             # tools/downgrade/doctor_checks.py: checks(targets, game) -> [Check]
[doctor.game_code]
"<sha256>" = "Steam build 1"

[livearea]                           # either a module of the port's ...
module = "livearea"                  # tools/downgrade/livearea.py: SOURCES and compose(paths)
[livearea.sources]                   # ... or crops of the store art
"library.jpg" = ["library_600x900_2x.jpg", "<SHA-256>"]
[livearea.images]
"icon0.png" = { source = "library.jpg", crop = [225, 240, 355, 370] }
"gate.png" = { source = "logo_2x.png", logo = 0.92 }
```

## Adding a game's rules: the extension API

A port's `tools/downgrade/pipeline.py` subclasses `Pipeline` and names one instance `PIPELINE` (`vitakit.build` reads it):

```python
from vitakit import common
from vitakit.downgrade.pipeline import Pipeline, Rule, link_xml_rule
from vitakit.downgrade.rules import project, shaders, sprites

import asset_rules  # the port's own rules

common.add_switches({'EXAMPLE_PROF': common.Switch('code', '0 1', '0', '0')}, before='EXAMPLE_GFX_JOBS')


class Example(Pipeline):
    compat_parts = ['kit:Compat2018.cs', 'kit:compat/ApiShims.cs', 'kit:compat/Saves.cs', 'compat/Saves.cs']
    compat_defines = ('VITAKIT_GC_SMALL_CAP',)
    rewriter_parts = ['kit:DowngradeAssemblies.cs', 'DowngradeAssemblies.cs', 'kit:rewriter/Redirect.cs']
    kit_editor_scripts = ['unity/BuildUtil.cs', 'unity/DowngradeBuild.cs']
    compat_modules = ['UIModule', 'AssetBundleModule']
    roots = ['Assembly-CSharp', 'Assembly-CSharp-firstpass']
    optional_roots = {'Assembly-CSharp-firstpass'}
    optional_stubs = {'Recovered.Firstpass': 'Assembly-CSharp-firstpass'}
    stubbed_on = {'vita': ['Recovered.Firstpass'], 'windows': ['Recovered.Firstpass']}
    assembly_names = {'Recovered.Example': 'Assembly-CSharp', 'Recovered.Firstpass': 'Assembly-CSharp-firstpass'}
    native_plugins_built = {'clock': []}  # builds ExampleClock.suprx and ExampleClock.suprx.b.suprx

    def link_xml(self, assemblies, platform):
        return project.link_xml(assemblies, platform, asset_rules.PLATFORM_LINK_PRESERVE, asset_rules.PLATFORM_LINKED)

    def asset_rules(self):
        return [
            Rule('shader', lambda c: shaders.shader_overlay(c.exported, c.game, c.version)),
            Rule('settings', lambda c: asset_rules.settings_overlay(c.exported, c.platform)),
            Rule('native plugin', lambda c: project.native_plugin_overlay(c.game), platforms=('windows',)),
            Rule('texture compression', lambda c: project.texture_compression_overlay(c.exported, c.overlay, 200)),
            Rule('sprite', lambda c: sprites.sprite_overlay(c.exported, c.game, c.overlay, (50, 1000, 40))),
            link_xml_rule(self.link_xml),
        ]


PIPELINE = Example()

if __name__ == '__main__':
    PIPELINE.main()
```

A rule is `Rule(name, function, platforms=None)`; `function(ctx)` receives a `RuleContext` (`exported`, `game`, `version`, `platform`, `assemblies`, and `overlay` and `excluded` as earlier rules left them) and returns an overlay dict, a set of exported paths to exclude, or both as a tuple.
Rules run in the list's order, each on one progress line.

### Hooks a subclass can override

| Hook | Default | Purpose |
| --- | --- | --- |
| `managed(game)` | `<exe>_Data/Managed` | Point to prepared or recovered managed assemblies (for example after IL2CPP recovery). |
| `check_game(game)` | Verifies a Mono build (`Managed/Assembly-CSharp.dll`) | Custom game install check (for example IL2CPP PC releases). |
| `assetripper()` | `common.assetripper()` (`[paths] assetripper`, else `common.ASSETRIPPER`) | Use a custom AssetRipper binary (its hash is included in the rip stamp). |
| `rip_input(game)` | The game's install folder | Stage modified input files before running AssetRipper. |
| `compat_extra_sources(version)` | Empty list | Add generated C# files to the compat compile unit. |
| `rewriter_env(version, platform)` | `{<PREFIX>_API_VERSION: version}` | Pass extra environment variables to `DowngradeAssemblies.exe`. |
| `after_rewrite(out, version, platform, code)` | Nothing | Post-process rewritten assemblies (compile stand-ins, serializers, or trim assemblies). |
| `asset_rules()` | Empty list | Return the list of `Rule` objects that produce the project overlay. |
| `link_xml(assemblies, platform)` | Stops (required) | Generate `Assets/link.xml` for UnityLinker. |
| `after_build(output, platform)` | Nothing | Run extra steps after the build stage finishes. |
| `before_il2cpp(managed)` | Nothing | Adjust managed assemblies before `link` runs UnityLinker and IL2CPP. |
| `build_editor_free(version, out=None)` | The port's `tools/builder/make.py` if present, else `vitakit.builder.make` | Custom editor-free build entry point. |
| `run_stage(args)` | Runs the standard stages | Add port-specific stages before or alongside the standard ones. |

### Attributes on `Pipeline`

`compat_parts`, `compat_defines`, `compat_modules`, `compat_bcl`, `rewriter_parts`, `rewriter_defines`, `kit_editor_scripts`, `part_folders`, `roots`, `optional_roots`, `optional_stubs`, `stubbed_on` (a list per platform, or `{name: [types]}`), `native_stubbed_on`, `native_redirects`, `stubbed_libraries`, `assembly_names`, `required_outputs`, `rip_settings`, `rip_version` (`'target'` or `'source'`), `native_plugins_built`, `native_clock_sources`, `project_sources`, `build_sources`, `log_keys`, `editor_only_errors`, `stages`, `take_lock`, `il2cpp_checks`.

### Switches, doctor preflight and console shims

Build switches: the kit registers `<PREFIX>_GFX_JOBS` (`boot.config`); a port adds its own with `common.add_switches`.
Doctor preflight: custom pipelines that don't inherit `Pipeline.main` can call `vitakit.downgrade.doctor.preflight(stage, platform, backend, game, version=..., unity=...)` to check requirements before running a stage and adopt `SCE_PSP2_SDK_DIR` / `SCE_ROOT_DIR` from the registry when the shell predates setup.
Console tools: a port's `tools/downgrade/vita.py` (or `drive.py`, `lock.py`, `run_player.py`, `livearea.py`) only needs `from vitakit.downgrade.vita import main; main()`.
