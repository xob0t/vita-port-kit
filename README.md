# vita-port-kit

A Python toolkit for porting PC Unity games to the PS Vita.

> [!NOTE]
> **No longer actively maintained.** Use **[Radical](https://github.com/xob0t/radical)** instead — an open-source Unity-compatible runtime for PS Vita and PC that runs shipped Unity games directly (including Unity 6) without downgrading to Unity 2018.2, without Unity's closed Vita player, and without the Sony SDK.

Unity dropped the PS Vita after 2018.2, and most PC games are built with something newer.
The kit takes a game's PC release, rebuilds it as a Unity 2018.2 project and builds that project into a PS Vita app.
It does this without the game's source code.

A port is a small repository that holds one game's rules and pins a commit of this kit.
The kit holds everything that is not about one game.

## What it does

The pipeline runs in stages.

1. `rip` exports the PC release with AssetRipper.
2. `code` rewrites the game's assemblies with Mono.Cecil so they load on Unity 2018.2. Calls to APIs that 2018.2 lacks go to a compat library the kit compiles for each port.
3. `link` runs UnityLinker and IL2CPP on the rewritten code.
4. `project` writes the Unity 2018.2 project. Rules convert the settings, shaders, sprites and textures the old engine reads differently.
5. `build` builds the PS Vita player. It can use the Unity editor with its PS Vita module, or the kit's own builder, which writes the player's data files, compiles shaders with psp2cgc and makes the code module with no editor at all.
6. `package` wraps the result in a VPK with LiveArea art made from the game's store images.

Console tools install, launch and quit the app on a PS Vita over the network, and pull its logs, screenshots and crash dumps.
A Windows player built from the same project lets you compare the port with the original game.

## Requirements

- Windows 10 or 11, Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).
- Your own copy of the game, from Steam or GOG. The kit only reads it.
- The PS Vita SDK and Unity 2018.2.19f1 with its PS Vita module. Setup downloads and checks both, but you need the rights to use them.
- A PS Vita running HENkaku, or the Vita3K emulator, to run the result.

## Making a port

A port has a `port.toml` at its root that names the game:

```toml
[game]
name = "Example"
slug = "example"              # folder names: work/example-2018.2.19f1-vita, builds/example-...
exe = "Example.exe"
steam_folder = "Example"
steam_app_id = "123456"
gog_folder = "Example"        # leave out if there is no GOG release
env_prefix = "EXAMPLE"        # EXAMPLE_GAME is the install folder, EXAMPLE_VITA_HOST the console's address
source_unity = "2021.3.45f1"  # the Unity the PC release was built with

[assets]
prefix = "Example"            # names the compat library ExampleCompat and the flags -example-...
game_assembly = "Recovered.Example"
```

Other tables set options for the builder, the downgrade stages, the console tools and the LiveArea art.
The game's rules live in the port's `tools/downgrade/pipeline.py`, which subclasses `vitakit.downgrade.pipeline.Pipeline`.
Rules that name the game's types, scenes or shaders belong there, and the kit never needs to know about them.
`docs/porting.md` walks through starting a new port from scratch, and `docs/downgrade.md` describes `Pipeline` and its hooks.

The port depends on one commit of the kit:

```toml
[tool.uv.sources]
vitakit = { git = "https://github.com/xob0t/vita-port-kit", rev = "<sha>" }
```

`uv add git+https://github.com/xob0t/vita-port-kit --rev <sha>` writes that entry, and running it again with a newer `<sha>` moves the pin.
To work against a local checkout of the kit without changing the pin, run the port's commands as `uv run --with-editable <kit checkout> ...`.

The app version the PS Vita shows comes from the port's latest `vMAJOR.MINOR.PATCH` tag, so v1.4.3 shows as 01.43.
Build from a checkout that has its tags (a shallow CI clone needs `fetch-depth: 0`), or add a `VERSION` file with `VERSION export-subst` in `.gitattributes` for release ZIPs built with `git archive`.
`[builder] app_version` in port.toml overrides it.

## Shared tools

A port's `uv run tools/setup.py` calls `vitakit.setup`, which installs the tools once per user in `%LOCALAPPDATA%\vita-port-kit`.
Every port then reads them from there.
Each tool gets a versioned folder: Unity 2018.2's extracted files, AssetRipper, the .NET SDK, Mono.Cecil, USCSandbox, vita-parse-core and, when a port enables it, vgmstream.
Setup checks every download against a pinned hash, and runs Unity's installers only if they carry Unity's signature.
`VITA_PORT_KIT_HOME` moves the folder.
An SDK that `SCE_PSP2_SDK_DIR` already names stays where it is.

`uv run tools/setup.py doctor` checks the machine and says what is missing.

## Docs

- `docs/porting.md` walks through starting a new port from scratch.
- `docs/downgrade.md` covers the stages, the `Pipeline` class, the rule hooks and the shared tools.
- `docs/builder.md` covers the editor-free PS Vita builder, its `[builder]` options and hooks, and the app version.
- `docs/assets.md` covers the C#, C and patches the kit compiles for each port, and the switches that select per-game behaviour.
- `docs/trophies.md` covers PS Vita trophy packs (`[trophies]` in `port.toml`), the native trophy plugin, runtime unlocking and NoTrpDrm.

## License

GPL-3.0 or later, see LICENSE.
A port that uses the kit must be released under the GPL too, with its source, when it is distributed.
The license covers the kit and the ports, not the games they read.
The HEVAG table comes from vgmstream; THIRD_PARTY_NOTICES has its terms.
