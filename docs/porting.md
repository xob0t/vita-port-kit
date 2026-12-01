# Starting a new port

This guide walks through creating a new port repository from scratch on top of `vita-port-kit`.
Everything generic lives in the kit; the port repository holds only `port.toml`, thin entry-point shims and the rules specific to your game.

## 1. Repository layout

A minimal port repository looks like this:

```
my-game-vita/
  .gitattributes
  .gitignore
  VERSION
  pyproject.toml
  port.toml
  build.py
  tools/
    setup.py
    builder/
      port_hooks.py        # optional: builder hooks and shader shorthands
    downgrade/
      pipeline.py          # subclasses vitakit.downgrade.pipeline.Pipeline
      asset_rules.py       # game-specific asset and link.xml rules
      DowngradeAssemblies.cs   # partial class: PortPasses and game passes
      compat/
        Saves.cs           # partial class: PortVitaFolder
        ProbeFiles.cs      # partial class: PortTitle
        Diag.cs            # partial class: PortModules
      unity/
        DowngradeBuild.cs  # partial class: PortConfigure (needed for editor builds)
      vita.py              # optional shim: from vitakit.downgrade.vita import main; main()
      drive.py             # optional shim: from vitakit.downgrade.drive import main; main()
      lock.py              # optional shim: from vitakit.downgrade.lock import main; main()
      run_player.py        # optional shim: from vitakit.downgrade.run_player import main; main()
```

Add `work/`, `builds/` and `artifacts/` to `.gitignore`.

## 2. Pin the kit in `pyproject.toml`

Create `pyproject.toml` and pin one commit of `vita-port-kit`:

```toml
[project]
name = "example-vita"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["vitakit"]

[tool.uv.sources]
vitakit = { git = "https://github.com/xob0t/vita-port-kit", rev = "<sha>" }
```

Running `uv add git+https://github.com/xob0t/vita-port-kit --rev <sha>` writes or updates that pin automatically.
To test against a local checkout of the kit without editing the pin, pass `--with-editable <kit-path>` to `uv run`.

## 3. Configure `VERSION` and `.gitattributes`

The PS Vita app version (`APP_VER` in `param.sfo`) comes from the latest `vMAJOR.MINOR.PATCH` git tag reachable from `HEAD` (`v1.4.3` becomes `01.43`).
Release ZIPs built with `git archive` have no `.git` directory, so add a `VERSION` file that git expands on export.

1. Add one line to `.gitattributes`:
   ```
   VERSION export-subst
   ```
2. Add `VERSION` at the repository root:
   ```
   $Format:%(describe:tags=true,match=v[0-9]*)$
   ```

In a normal git checkout, `vitakit.version` reads git tags directly; in an extracted archive without `.git`, it reads `VERSION`.
To force a fixed version regardless of tags, set `[builder] app_version = "01.00"` in `port.toml`.

## 4. Write `port.toml`

`port.toml` at the repository root gives the kit your game's identity and options:

```toml
[game]
name = "Example"
slug = "example"                  # folder names: work/example-2018.2.19f1-vita, builds/example-...
exe = "Example.exe"
steam_folder = "Example"
steam_app_id = "123456"
gog_folder = "Example"            # omit if there is no GOG release
env_prefix = "EXAMPLE"            # EXAMPLE_GAME, EXAMPLE_VITA_HOST, EXAMPLE_GFX_JOBS
source_unity = "2021.3.45f1"      # Unity version the PC release was built with

[target]
unity = "2018.2.19f1"

[assets]
prefix = "Example"                # ExampleCompat, -example-..., EXAMPLE_...
game_assembly = "Recovered.Example"

[builder]
content_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"
short_title = "Example"
hooks = "tools/builder/port_hooks.py"

[vita]
title_id = "EXMP00001"
saves_folder = "Example"

[setup]
vita = "builder"                  # use "editor" if building the Vita player through Unity
# targets = ["vita"]              # uncomment for a Vita-only port
# vgmstream = true                # uncomment if your audio rules decode banks with vgmstream

[doctor]
# extra_python_modules = { av = "PyAV" }  # add port-specific Python dependencies here

[doctor.game_code]
"<sha256-of-Assembly-CSharp.dll>" = "Steam build 1"

[livearea.sources]
"library.jpg" = ["library_600x900_2x.jpg", "<sha256>"]
"logo.png" = ["logo_2x.png", "<sha256>"]

[livearea.images]
"icon0.png" = { source = "library.jpg", crop = [0, 0, 600, 600] }
"bg0.png" = { source = "library.jpg" }
"gate.png" = { source = "logo.png", logo = 0.92 }
"pic0.png" = { source = "library.jpg" }
```

See `docs/downgrade.md` and `docs/builder.md` for every optional key in `[downgrade]`, `[builder]`, `[vita]`, `[setup]`, `[paths]`, `[doctor]` and `[livearea]`.
To add PS Vita trophies, add a `[trophies]` table (`np_comm_id`, `policy`, optional `[trophies.platinum]`, and optional `[trophies.overrides.<key>]` entries) and commit the generated `trophies.lock` ID table; achievement names, descriptions, and icons are fetched from Steam on the user's machine at build time and are never committed in the port (see `docs/trophies.md`).

## 5. Add the entry-point shims

`tools/setup.py`:

```python
from vitakit.setup import main

if __name__ == '__main__':
    main()
```

`build.py`:

```python
from vitakit.build import main

if __name__ == '__main__':
    main()
```

Run `uv run tools/setup.py doctor` to inspect your machine, and `uv run tools/setup.py --vita` to install the shared tools into `%LOCALAPPDATA%\vita-port-kit`.
If you already had tools under `tools/external/` in an older checkout, `uv run -m vitakit.setup adopt .` copies any matching pinned versions into the shared home.

## 6. Subclass `Pipeline`

Create `tools/downgrade/pipeline.py` with a `Pipeline` subclass and expose one instance named `PIPELINE`:

```python
from vitakit.downgrade.pipeline import Pipeline, Rule, link_xml_rule
from vitakit.downgrade.rules import project, shaders, sprites

import asset_rules


class Example(Pipeline):
    compat_parts = [
        'kit:Compat2018.cs',
        'kit:compat/ApiShims.cs',
        'kit:compat/Helpers.cs',
        'kit:compat/ProbeFiles.cs',
        'compat/ProbeFiles.cs',
        'kit:compat/Diag.cs',
        'compat/Diag.cs',
        'kit:compat/Saves.cs',
        'compat/Saves.cs',
        'kit:compat/Settings.cs',
        'kit:compat/Window.cs',
        'kit:compat/RewriterRuntime.cs',
        'kit:compat/Clock.cs',
        'kit:compat/PowerWatch.cs',
        'kit:compat/Gc.cs',
    ]
    compat_modules = ['UIModule', 'AssetBundleModule', 'AudioModule', 'Physics2DModule']
    rewriter_parts = [
        'kit:DowngradeAssemblies.cs',
        'DowngradeAssemblies.cs',
        'kit:rewriter/Redirect.cs',
        'kit:rewriter/Runtime.cs',
        'kit:rewriter/Patches.cs',
        'kit:rewriter/Stack.cs',
    ]
    kit_editor_scripts = ['unity/BuildUtil.cs', 'unity/DowngradeBuild.cs']
    roots = ['Assembly-CSharp']
    assembly_names = {'Recovered.Example': 'Assembly-CSharp'}
    native_plugins_built = {'clock': []}

    def link_xml(self, assemblies, platform):
        return project.link_xml(assemblies, platform, asset_rules.PLATFORM_LINK_PRESERVE, asset_rules.PLATFORM_LINKED)

    def asset_rules(self):
        return [
            Rule('shader', lambda c: shaders.shader_overlay(c.exported, c.game, c.version)),
            Rule('settings', lambda c: asset_rules.settings_overlay(c.exported, c.platform)),
            Rule('native plugin', lambda c: project.native_plugin_overlay(c.game), platforms=('windows',)),
            Rule('texture compression', lambda c: project.texture_compression_overlay(c.exported, c.overlay)),
            Rule('sprite', lambda c: sprites.sprite_overlay(c.exported, c.game, c.overlay)),
            link_xml_rule(self.link_xml),
        ]


PIPELINE = Example()

if __name__ == '__main__':
    PIPELINE.main()
```

### Partial remainders

Kit C# files declare `partial` classes and `partial` methods so your port only writes what differs for the game:

- `tools/downgrade/DowngradeAssemblies.cs`: implements `PortPasses(List<Pass> passes)` to register the kit's generic passes (`RouteResourceLoads`, `RouteVSync`, `TraceExceptions`, `PatchRewiredPlatform`) and any game-specific Cecil IL passes.
- `tools/downgrade/compat/Saves.cs`: implements `PortVitaFolder` to set the console save folder name.
- `tools/downgrade/compat/ProbeFiles.cs`: implements `PortTitle` to set the log banner.
- `tools/downgrade/compat/Diag.cs`: implements `PortModules` to install optional compat modules (such as `Clock.Install` and `PowerWatch.Install`).
- `tools/downgrade/unity/DowngradeBuild.cs`: implements `PortConfigure` when using Unity editor builds.

Add `VITAKIT_*` symbols to `compat_defines` or `rewriter_defines` on your `Pipeline` subclass when your game needs an optional kit behaviour (`docs/assets.md`).

### Builder hooks

When using the editor-free PS Vita builder (`[setup] vita = "builder"`), point `[builder] hooks` at `tools/builder/port_hooks.py` to wire `finish` and `package`:

```python
from vitakit.builder import hooks
from vitakit.downgrade import pipeline as kit_pipeline


def finish(out):
    kit_pipeline.reproducible_player_data(out / 'Media')
    kit_pipeline.boot_config(out)


hooks.register('finish', finish)
hooks.register('package', kit_pipeline.package_vita)
```

Import your port's `PIPELINE` inside `finish` if you also want `PIPELINE.native_plugins(out)` to build and copy `<Prefix>Clock.suprx` (and `<Prefix>Trophy.suprx` when `[trophies]` is set).

## 7. Build and iterate

1. Run `uv run tools/downgrade/pipeline.py rip` to export the PC release into `work/export-<version>`.
2. Run `uv run tools/downgrade/pipeline.py code --platform windows` and fix any missing types or API calls reported by `DowngradeAssemblies.exe` in your compat shims and rewriter passes.
3. Run `uv run tools/downgrade/pipeline.py link --platform windows` and `loadcheck --platform windows` to verify UnityLinker and IL2CPP accept the rewritten assemblies.
4. Run `uv run tools/downgrade/pipeline.py project --platform windows` and `build --platform windows`, then test the Windows player against the original PC game (`uv run tools/downgrade/run_player.py`).
5. Run `uv run build.py --vita` to produce the PS Vita build folder and VPK.

For fast C#-only iterations after a full PS Vita build, run `uv run tools/downgrade/pipeline.py quickcode`.

## 8. Test on console or Vita3K

Set `VITA_HOST` (or `<PREFIX>_VITA_HOST`) to your PS Vita's IP address with VitaShell FTP and vitacompanion running.
Install the VPK once, then push incremental builds and run scripted checks:

```
uv run -m vitakit.downgrade.vita sync
uv run -m vitakit.downgrade.drive smoke "-example-heartbeat 5 -example-shot 10 title" "wait 15"
```

`drive` accepts `;`-separated steps: `wait <s>`, `press <button>[+<button>...] [ms]`, `until <regex> <timeout s>`, `dark <s>` (display off for `s` seconds for suspend/resume tests, then back on) and `do <command>` (one raw vitacompanion command, with any `press` released automatically when the session ends).
Without `--sync`, `drive` quits this app first if it is still running (falling back to an unconditional quit only when `perf` cannot tell) so the launch never resumes an earlier run with stale flags.

`vitakit.downgrade.lock` serialises console access across all ports through one shared device lock in the kit home (`%LOCALAPPDATA%\vita-port-kit\vita-device.lock`, or `VITA_DEVICE_LOCK`).
`vitakit.downgrade.vita` pulls logs, screenshots and crash dumps (`vita-parse-core`) into `artifacts/vita/`.
