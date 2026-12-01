# PS Vita trophies

`vita-port-kit` can pack a PS Vita trophy set (`TROPHY.TRP`), build the native trophy plugin (`<Prefix>Trophy.suprx`), and unlock trophies at runtime from a game's achievement calls.
Ports without a `[trophies]` table in `port.toml` are unaffected and produce byte-identical builds.

## What players need

- **PS Vita on retail firmware (HENkaku / Enso)**: install the [NoTrpDrm](https://github.com/Rinnegatamante/NoTrpDrm) taiHEN plugin under `*main` in `ur0:tai/config.txt`.
  NoTrpDrm disables the firmware's NP communication-signature check and TRP signature check so unsigned homebrew trophy packs work.
  NoNpDrm does not touch trophies and is not a substitute.
  Without NoTrpDrm, trophy setup fails with `0x8055160c` or `0x80551617`; the runtime logs one line and disables trophies so gameplay carries on unaffected.
- **Vita3K**: accepts unsigned trophy packs directly with no plugin required.

## Risks and rules

- **Never reuse a retail `np_comm_id`.**
  Retail PlayStation communication IDs begin with `NPWR`; the packer refuses any `NPWR...` ID.
  Using a retail ID collides with that retail game's trophy database on the console and can corrupt or overwrite its trophies.
  Leave `np_comm_id` unset to default to `<TITLE_ID>_00` from `[vita] title_id` (or `[builder] content_id`).
  Suffixes `_08` and `_09` are also refused because Unity 2018.2's editor writes the two-digit suffix verbatim into `ApplicationInfo.cpp` as a C++ integer literal, where `08` and `09` are invalid octal.
- **Keep trophy IDs stable once shipped.**
  The console's trophy database indexes unlocked trophies by integer `id` (`0..127`), not by achievement `key`.
  Reordering or renumbering IDs after a release shifts previously unlocked trophies onto different entries in existing trophy databases.
- **Local-only trophies and PSN sync caution.**
  Homebrew trophy sets are not registered on Sony's servers.
  Treat homebrew trophies as local-only and do not sync a console containing homebrew trophy databases with a live PlayStation Network account.

## Configuring `port.toml`

Add a `[trophies]` table to `port.toml`:

```toml
[trophies]
# np_comm_id = "EXMP00001_00"        # optional; defaults to "<[vita] title_id>_00"
policy = "large"                     # "large" (with platinum) or "small" (no platinum)
version = "01.00"                    # optional; default "01.00" (XX.YY)
parental_level = 0                   # optional; 0..11, default 0
title = "Example"                    # optional; defaults to [game] name (max 127 UTF-8 bytes)
detail = "Trophies for Example."     # required (max 1023 UTF-8 bytes)
icon = "trophies/icon0.png"          # resized to 320x176 RGBA PNG

[trophies.platinum]                  # required for policy = "large"; forbidden for "small"
name = "Completionist"               # max 127 UTF-8 bytes
detail = "Unlock every other trophy."
icon = "trophies/platinum.png"       # resized to 240x240 RGBA PNG

[[trophies.items]]
id = 1                               # contiguous 0..N-1 (start at 1 when platinum is present)
key = "ACH_FIRST_WIN"                # the game's achievement key passed to Trophies.Unlock
grade = "B"                          # B/bronze (15 pts), S/silver (30 pts), G/gold (90 pts)
hidden = false                       # optional; default false
name = "First Win"
detail = "Win your first match."
icon = "trophies/first_win.png"      # resized to 240x240 RGBA PNG
```

### Limits and validation

- At most 128 trophies in total (`id` values `0` through `127`, contiguous with no gaps).
- At most one platinum trophy, declared under `[trophies.platinum]` (`id = 0`, `pid = -1`, never hidden); all other trophies link to it (`pid = 000`).
- `policy = "small"` omits `[trophies.platinum]` and starts `[[trophies.items]]` at `id = 0` (`pid = -1`).
- Titles and trophy names are limited to 127 UTF-8 bytes (128 bytes with the NUL terminator); details are limited to 1023 UTF-8 bytes (1024 bytes with NUL).
  Control characters (`0x00`-`0x1F`) other than line breaks are rejected (`\r\n` and `\r` are normalized to `\n`), titles allow at most 3 lines, and platinum/item trophy names must be a single line.
- Trophy points are `B = 15`, `S = 30`, `G = 90` (`P = 0`).
  Sony's verifier expects `950-1050` points for `"large"` and `285-315` for `"small"`.
  The PS Vita firmware does not enforce point totals, so out-of-range totals emit a warning rather than failing the build.
- Icon paths are resolved relative to the port root and converted to RGBA PNG with Pillow (`320x176` for `ICON0.PNG`, `240x240` for `TROP000.PNG`..`TROPnnn.PNG`).

## CLI

```
uv run python -m vitakit.trophies build [--out DIR] [--port DIR]
uv run python -m vitakit.trophies verify [TROPHY.TRP] [--port DIR] [--no-pubcmd]
uv run python -m vitakit.trophies dump TROPHY.TRP [--extract DIR]
```

- `build` validates `[trophies]`, converts icons, packs an unencrypted v2 `TROPHY.TRP` with its SHA-1 header digest, and writes the runtime key map `trophies.tsv`.
- `verify` checks `port.toml` (when no TRP path is given) or checks a `TROPHY.TRP` file's header, SHA-1, XML, and PNG dimensions.
  When Sony's Publishing Tools (`psp2pubcmd.exe`) are installed, `verify` also runs `psp2pubcmd file_verify --iformat psp2_trp` and succeeds only when no errors other than `Not signed.` are reported.
  Packing never requires Sony's Publishing Tools.
- `dump` prints the header, entry table, SFM metadata, and trophy list of any v2 `TROPHY.TRP`, and optionally extracts its entries.

## Wiring a port

1. **Compat library (`compat_parts`)**: add `'kit:compat/Trophies.cs'` (alongside `'kit:compat/PowerWatch.cs'`, which its worker thread uses to pause unlocks across suspend/resume).
2. **Startup (`tools/downgrade/compat/Diag.cs`)**: install trophies in `PortModules` after `PowerWatch`:

   ```csharp
   static partial void PortModules()
   {
       Guard("PowerWatch", PowerWatch.Install);
       Guard("Clock", Clock.Install);
       Guard("Trophies", Trophies.Install);
   }
   ```

   Pass `-<flag>-trophies off` in `ux0:data/<flag>/args.txt` to disable trophies for a test run.
3. **Rewriter pass (`tools/downgrade/DowngradeAssemblies.cs`)**: redirect the game's achievement unlock method to `ExampleCompat.Trophies.Unlock(string)` (or `UnlockId(int)`).
   For example, a Cecil pass that intercepts `Example.Achievements::Award(System.String)` inserts a call to `Trophies.Unlock` right before the original body or replaces the stubbed platform call:

   ```csharp
   static int RouteAchievements(ModuleDefinition module)
   {
       TypeDefinition type = GameType(module, "Example.Achievements");
       if (type == null) return 0;
       MethodDefinition award = type.Methods.FirstOrDefault(m => m.Name == "Award" && m.HasBody);
       if (award == null) return 0;
       MethodReference unlock = CompatMethod(module, "Trophies", "Unlock");
       WidenBranches(award.Body);
       // For a static method Award(string key), key is arg 0; for an instance method, arg 1.
       Prepend(award, Instruction.Create(OpCodes.Ldarg_0), Instruction.Create(OpCodes.Call, unlock));
       return 1;
   }
   ```

   Register it in `PortPasses` with `passes.Add(new Pass("Trophies", Scope.Game, RouteAchievements));`.
   On Windows builds, `Trophies.Unlock` and `Trophies.UnlockId` are no-ops, so the same pass can run on both platforms without breaking the Windows player.

## Build layout and `param.sfo`

When `[trophies]` is present in `port.toml`:

- **TROPHY.TRP** is written to `sce_sys/trophy/<np_comm_id>/TROPHY.TRP`.
- **Key map** (`trophies.tsv`: line 1 `np_comm_id\t<ID>`, then `<id>\t<key>`) is written to `Media/Plugins/trophies.tsv`.
- **Native plugin** (`<Prefix>Trophy.suprx` and `<Prefix>Trophy.suprx.b.suprx`) is built automatically by `Pipeline.native_plugins(out)` into `work/native/trophy` and copied into `Media/Plugins/`.
- **ApplicationInfo globals**: the editor-free builder sets `g_PSP2TitleNPCommsId` and `g_PSP2TitleNPHasTrophyPack = true` in `ApplicationInfo.cpp`.
  The editor build passes `-vitaNpCommId` and `-vitaTrophyPack` to `DowngradeBuild.cs`, which sets `PlayerSettings.PSVita.npCommunicationsID`, zeroed `npCommsSig` (160 bytes) and `npCommsPassphrase` (128 bytes), and `npTrophyPackPath` (and clears all four fields when trophy arguments are absent).
- **`param.sfo` and `NP_COMMUNICATION_ID`**: `NP_COMMUNICATION_ID` is intentionally omitted from `sce_sys/param.sfo`.
  The PS Vita trophy runtime locates `app0:sce_sys/trophy/<NPCOMMID>/TROPHY.TRP` from the `SceNpCommunicationId` passed to `sceNpTrophyCreateContext`, not from `param.sfo`.
  Unity 2018.2's own `PostProcessPSP2Player` likewise removes `NP_COMMUNICATION_ID` from `param.sfo` unless `PlayerSettings.PSVita.npSupportGBMorGJP` (PSN Game Base Metadata / Joinable Party) is enabled.
