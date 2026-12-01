# The kit's non-Python files

`src/vitakit/assets/` holds the generic non-Python files a port compiles or applies: the C# sources (the compat library, the assembly rewriter, the one-file tools, the Unity editor scripts), the native clock helper and its build script, the USCSandbox patches and two helper scripts.
`vitakit.assets` locates them inside the installed package and renders them for a port.

```python
from vitakit import assets, port

assets.path('rewriter/Patches.cs')  # the kit's file
names = assets.Names.of(port.current())  # the port's names, from port.toml [assets]
assets.stage(['compat/Diag.cs'], folder, names)  # rendered copies for csc or the Unity project
```

## Placeholders

Each port names its compat assembly, flags, log tags and native plugin after itself (`ExampleCompat`, `ExampleFlags`, `-example-heartbeat`, `EXAMPLE_PROF`, `ExampleClock`, `ux0:data/example`).
The kit's files keep those names as placeholders, which `assets.render` (and `assets.stage`) replace with the port's names:

| In the kit's file | Rendered | Example (`prefix = "Example"`) |
| --- | --- | --- |
| `Kit` + capital | `prefix` | `KitCompat`, `KitFlags`, `KitClock` -> `ExampleCompat`, `ExampleFlags`, `ExampleClock` |
| `kit` + `-`, `/`, `"`, `_` or capital | `flag` | `-kit-heartbeat`, `-kitScenes`, `ux0:data/kit` -> `-example-heartbeat`, `-exampleScenes`, `ux0:data/example` |
| `KIT_` | `env` | `KIT_PROF`, `#if KIT_VITA` -> `EXAMPLE_PROF`, `#if EXAMPLE_VITA` |
| `Recovered.KitGame` | `game_assembly` | the game's renamed `Assembly-CSharp` -> `Recovered.Example` |

A placeholder matches only at the start of a word, so the kit's own switches (`VITAKIT_...`) and prose stay as written.
The files compile as written (namespace `KitCompat`), which is how `tests/assets` compiles them without a port.
Patches are copied byte for byte; `.cs`, `.c`, `.h`, `.ps1`, `.sh`, `.js` and `.in` files are rendered.

A port declares its names in `port.toml` (`flag` and `env` default to `prefix` in lower and upper case):

```toml
[assets]
prefix = "Example"
game_assembly = "Recovered.Example"
```

## File map

Paths are relative to `src/vitakit/assets/` (and match a port's `tools/downgrade/` layout).

### The compat library (`<Prefix>Compat.dll`)

Compiled by `Pipeline.compile_tools` (`csc /target:library /nostdlib+ /unsafe` against Unity 2018.2's `unityaot` `mscorlib`, `System`, `System.Core`, the UnityEngine modules the port lists, `UnityEngine.dll` and `UnityEngine.UI.dll`, plus any `compat_bcl` entries), with `<ENV>_VITA` defined for the PS Vita.
There is no fixed kit list: each port lists the kit files it uses (`kit:...`) alongside its own files and remainders in `compat_parts`.

| File | What |
| --- | --- |
| `Compat2018.cs` | Naming convention, `AssemblyAliases`, `TypeNames` (save binder), `MainThread` |
| `compat/ApiShims.cs` | Unity 2020–2022 members 2018.2 lacks; `UnityEngine_Component`, `UnityEngine_GameObject`, `Unity_Profiling_ProfilerMarker` are partial |
| `compat/ApiShimsUnity5.cs` | Opt-in shims for Unity 5.5 games (use instead of `ApiShims.cs`) |
| `compat/Helpers.cs` | `KitFlags`, `Hierarchy`, caches |
| `compat/ProbeFiles.cs` | Flags from `ux0:data/<flag>/args.txt`, the player's log file and its writer thread with bounded retries and flush guarantees |
| `compat/Diag.cs` | `KitCompat`'s startup and diagnostic probe (heartbeat, screenshots, stall dump, hierarchy find); optional modules install via partial hooks |
| `compat/Saves.cs` | `persistentDataPath` and `streamingAssetsPath` on the PS Vita, `File.Replace`, clock hook, `-kit-data` |
| `compat/Settings.cs` | Culture override (`-kit-culture`); partial |
| `compat/Window.cs` | Fullscreen, resolution and cursor shims; `-kit-windowed` |
| `compat/RewriterRuntime.cs` | Runtime helpers called by rewritten IL |
| `compat/Video.cs` | `UnityEngine.Video` shims on clip assets |
| `compat/TextCore.cs` | `UnityEngine.TextCore` font data shims |
| `compat/RewiredPlatform.cs` | Rewired platform detection on the PS Vita |
| `compat/Clock.cs` | CPU, GPU, bus and crossbar clocks through `KitClock`; keeper thread with RTC wake/stale/`Epoch` guards, per-clock settle and failure tracking |
| `compat/PowerWatch.cs` | Suspend/resume hold for the clock keeper and trophy queue combining `sceRtcGetCurrentTick` jump detection, `Epoch`, Unity's `OnApplicationPause` / `OnApplicationFocus` and a `Stopwatch` settle timer (avoids Vita's frozen `DateTime.UtcNow`; RTC import is guarded off Windows) |
| `compat/Trophies.cs` | PS Vita trophies through `KitTrophy` (`-kit-trophies`, setup polling, 128-bit unlocked cache, background queue respecting `PowerWatch.Hold`, no-op on Windows) |
| `compat/Gc.cs` | GC hold and scene-change collection on the PS Vita |
| `compat/Prof.cs` | `KIT_PROF=1` frame method timing (`-kit-prof-long`, `-kit-prof-top`) |
| `compat/Phases.cs` | `-kit-phases`: player-loop step timing |
| `compat/LoadTimer.cs` | Resources load timing (`KIT_LOADTIME`, `-kit-load-begin`) |
| `compat/SpriteBench.cs` | `-kit-sprite-bench` |
| `compat/Census.cs`, `GpuBisect.cs`, `Trace.cs`, `VSync.cs` | Opt-in probes and vsync rule |
| `compat/Clips.cs`, `Fades.cs`, `Offline.cs`, `RewiredInput.cs`, `RewiredTrim.cs`, `TouchInput.cs` | Opt-in runtime companions for corresponding rewriter passes |

The combined RTC jump detection and `Stopwatch` suspend/resume hold in `compat/PowerWatch.cs` and `compat/Clock.cs` still needs a console sleep/resume test on PS Vita hardware.

### The assembly rewriter (`DowngradeAssemblies.exe`)

Compiled with the .NET Framework's `csc` against Mono.Cecil 0.10.0-beta6: `assets.REWRITER` (all five), plus the port's rewriter files and remainders.
`DowngradeAssemblies` is one partial class across them.

| File | What |
| --- | --- |
| `DowngradeAssemblies.cs` | `Main`, `Rewrite`, `Verify`, tables, `--corlib` and `--ui`; the pass list comes from the port (`PortPasses`) |
| `rewriter/Redirect.cs` | Redirects missing types and members to `KitCompat`, strips unsupported attributes, fixes references, IL helpers |
| `rewriter/Runtime.cs` | Fixes type layouts that Unity 2018.2's Mono rejects (interfaces) |
| `rewriter/Patches.cs` | Generic passes: `RouteResourceLoads`, `RouteVSync`, `TraceExceptions`, `PatchRewiredPlatform` |
| `rewriter/Stack.cs` | Stack depth tracking before each instruction for IL verification |

### One-file tools

| File | Compiled |
| --- | --- |
| `StubAssembly.cs` | `csc` + Mono.Cecil; `--native-only`, `--redirect`, `--libraries a,b`, namespace filter |
| `SerializedLayout.cs` | `csc` + Mono.Cecil |
| `LoadCheck.cs` | `csc` alone |

### Unity editor scripts

| File | What |
| --- | --- |
| `unity/DowngradeBuild.cs` | Build entry point (`-executeMethod DowngradeBuild.Build`), AssetBundles, `-kitScenes`, code stage, app version (`-vitaAppVersion`), trophies (`-vitaNpCommId`, `-vitaTrophyPack`); partial |
| `unity/BuildUtil.cs` | Scenes, meshes and messages shared by build steps; partial |

The pipeline stages the kit's editor scripts (those the port has no file of the same name for, or those listed in `kit_editor_scripts`) into `Assets/Editor/Downgrade/Kit/` (with a folder meta and GUIDs seeded from `kit/<name>`).
The port's own editor scripts, including remainders, stay in `Assets/Editor/Downgrade/`.
`quickcode`'s input record covers the staged kit files as `kit:unity/<name>`.

### Native helpers

| File | What |
| --- | --- |
| `native/clock/clock.c` | `KitClock*` (ARM, GPU, bus, crossbar clocks), `KitExit` |
| `native/clock/threads.c` | `KitThread*` (thread and core probe), `KitWatchStart` / `KitWatchFrame` (native stall watchdog) |
| `native/clock/build.py` | Builds `<Prefix>Clock.suprx` and `<Prefix>Clock.suprx.b.suprx` |
| `native/trophy/trophy.c` | `KitTrophyInit`, `KitTrophyPollSetup`, `KitTrophyUnlockedMask`, `KitTrophyUnlock`, `KitTrophyTerm` |
| `native/trophy/build.py` | Builds `<Prefix>Trophy.suprx` and `<Prefix>Trophy.suprx.b.suprx` |

The build script renders the C sources with the port's names into `<out>/src` and compiles them there with the PS Vita SDK's `psp2snc`:

- SDK: `--sdk`, else `SCE_PSP2_SDK_DIR` (process, user or machine registry), else `vitakit.home.HOME / 'psp2-sdk' / 'sdk'`.
- Unity data (`Il2CppAssemblies_stub_weak.a`): `--unity-data`, else `VITAKIT_UNITY_DATA`, else the port's target editor in `vitakit.home.EDITORS`, else `HOME/unity-<version>`.
- Output: `--out`, else `VITAKIT_NATIVE_OUT`, else `vitakit.port.current().work / 'native' / 'clock'`; refuses a folder inside the package.
- Names: `--prefix`, else `port.toml [assets]`.

```
python <assets>/native/clock/build.py [--prefix Example] [--out D] [--sdk D] [--unity-data D] [--sources clock.c [threads.c]] [--force]
```

From Python, `build(names, out=...)` returns the output folder and `outputs(names)` returns the two files the pipeline copies into `Media/Plugins`.

### Other files

| File | What |
| --- | --- |
| `patches/uscsandbox-swizzle.patch` | USCSandbox: swizzled component masks |
| `patches/uscsandbox-staterefs.patch` | USCSandbox: Unity 2022 state references |
| `patches/uscsandbox-tiers.patch` | USCSandbox: last non-empty tier list |
| `mute_players.ps1` | Mutes a test player's audio sessions (`-Name` is required; `run_player.py` passes it) |
| `node_util_compat.js` | Node `util` compatibility shim |

The patches apply in `assets.USCSANDBOX_PATCHES` order; `[downgrade] uscsandbox_patches` selects a subset when needed.
The patches are GPL-3.0; `THIRD_PARTY_NOTICES` carries their terms and lists all other third-party notices.

## Compile-time switches

A `VITAKIT_<FEATURE>` define enables an optional behaviour in a compile unit.
The pipeline passes `compat_defines` and `rewriter_defines` with `/define:`.
The PS Vita define (`<ENV>_VITA`, `KIT_VITA` in the kit's files) is added automatically for PS Vita targets.

| Define | Unit | With it |
| --- | --- | --- |
| `VITAKIT_ARGS_ONCE` | compat | Launch renames `args.txt` to `args.used.txt` so flags apply once |
| `VITAKIT_HEARTBEAT_PERCENTILES` | compat | Heartbeat logs `p50`, `p90` and `over33` frame-time fields |
| `VITAKIT_STALL_LOG_DIRECT` | compat | Stall dump writes directly through `ProbeFiles.Direct` |
| `VITAKIT_TEXTCORE_FLOAT_POINT_SIZE` | compat | TextCore's `m_PointSize` is a `float` |
| `VITAKIT_CURSOR_UNLOCK_WINDOWED` | compat | `Cursor.lockState` writes become `None` under `-kit-windowed` |
| `VITAKIT_CLOCK_NO_HOLD` | compat | Clock keeper runs without the suspend/resume `PowerWatch` hold |
| `VITAKIT_GC_SMALL_CAP` | compat | Held collector cap is 8 MB instead of 24 MB |
| `VITAKIT_GC_HOLD_OPT_IN` | compat | Collector is held only when `-kit-gc held` is passed |
| `VITAKIT_PHASES_SKIP_MOUSE` | compat | `Phases` omits `SendMouseEvents` from the PS Vita player loop |
| `VITAKIT_OBSOLETE_AS_MISSING` | rewriter | Members marked `[Obsolete("(UnityUpgradable)")]` count as missing |
| `VITAKIT_STREAMING_ASSETS_PATH` | rewriter | `Application.streamingAssetsPath` redirects to `Saves.StreamingAssetsPath` |
| `VITAKIT_FILE_REPLACE` | rewriter | `File.Replace` redirects to `Saves.Replace` |
| `VITAKIT_SHIM_OWNER_MAPPED` | rewriter | Uses mapped generic-owner shims |
| `VITAKIT_GENERIC_INTERFACE_BY_NAME` | rewriter | Skips generic interface methods by name instead of forwarding them |

## Hooks a port's remainder implements

Partial methods that a port leaves unimplemented compile away completely:

- `DowngradeAssemblies`: `PortTables`, `PortPasses(passes)`, `PortReplacedNamespaces`, `PortCursorCalls`, `PortRedirect`, `PortBeforeRename`, `PortBeforeRetarget`, `PortSkipPass`.
- `Diag`: `PortModules`, `PortFlags`, `PortHelp`, `PortAllocated`, `PortStart`, `PortSceneLoaded`, `PortSceneLogged`, `PortFrameMarked`, `PortInputLogged`, `PortSceneReady`, `PortLoadScene`, `PortFrame`, `PortHeartbeatChecked`, `PortUpdate`, `PortUpdateLate`, `PortQuit`, `PortQuitting`, `PortFound`, `PortInputStart`, `PortInput`, `PortBeat`, `PortBeatLogged`, `PortBeatReports` (and `Diag.StallFromStart`).
- `ProbeFiles`: `PortTitle`, `PortLogOpen`, `PortInstalled`.
- `Saves`: `PortVitaFolder`.
- `Gc`: `PortCheckCap`.
- `Prof`, `Settings`, and `ApiShims`'s three partial classes: add port-specific members directly.
- `DowngradeBuild`: `PortConfigure` (content ID, short title, bundles, bundle suffix), `PortPrepare(ref scenes, ref failed)`.

## Compile checks

`uv run pytest tests/assets` verifies the kit's C# and native build logic using synthetic fixtures (skipping cleanly when `csc.exe`, Unity 2018.2's managed assemblies or Mono.Cecil 0.10.0-beta6 are not installed; `VITAKIT_UNITY_DATA` and `VITAKIT_CECIL` override their paths):

- `test_compile.py`: compiles the kit's files as written (`KitCompat`, all `VITAKIT_*` switches off and on, Windows and PS Vita, Unity 5 shims, rewriter, tools and editor scripts) and rendered with a synthetic port (`DemoCompat` / `Recovered.Demo`) alongside partial remainders.
- `test_native.py`: tests `native/clock/build.py`'s SDK, Unity data and output path resolution, rendering and bootstrap generation without requiring the PS Vita SDK.
