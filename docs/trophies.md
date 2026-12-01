# PS Vita trophies

`vita-port-kit` can pack a PS Vita trophy set (`TROPHY.TRP`), build the native trophy plugin (`<Prefix>Trophy.suprx`), and unlock trophies at runtime from a game's achievement calls.
Ports without a `[trophies]` table in `port.toml` are unaffected and produce byte-identical builds.

Achievement names, descriptions, hidden flags, global unlock percentages, and icons are fetched from Steam on the user's machine at build time into `work/trophies/` and are not redistributed by the kit or by ports.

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
  Commit `trophies.lock` with the port so existing IDs stay frozen even if Steam adds or reorders achievements later.
- **Local-only trophies and PSN sync caution.**
  Homebrew trophy sets are not registered on Sony's servers.
  Treat homebrew trophies as local-only and do not sync a console containing homebrew trophy databases with a live PlayStation Network account.

## Configuring `port.toml`

`port.toml` holds only trophy structure and optional overrides, with no committed icons or inline achievement text.
Add a `[trophies]` table to `port.toml` (the game's `[game] steam_app_id` selects which Steam app to fetch from):

```toml
[trophies]
# np_comm_id = "EXMP00001_00"        # optional; defaults to "<[vita] title_id>_00"
policy = "large"                     # "large" (with platinum), "small" (no platinum), or "freemium"
# version = "01.00"                  # optional; default "01.00" (XX.YY)
# parental_level = 0                 # optional; 0..11, default 0
# title = "Example"                  # optional; defaults to [game] name (max 127 UTF-8 bytes)
# detail = "Trophies for Example."   # optional; defaults to "Trophies for <title>." (max 1023 UTF-8 bytes)
# language = "english"               # optional; Steam l= language for TROP.SFM (default "english")
# languages = ["french", "german"]   # optional; extra Steam languages for localized TROP_xx.SFM
# lock_file = "trophies.lock"        # optional; committed plain-text ID lock table (default "trophies.lock")
# icon_source = "capsule.jpg"        # optional; LiveArea store/output image for ICON0.PNG (auto-detected if omitted)
# icon_crop = [0, 0, 616, 353]       # optional; crop box [left, top, right, bottom] for icon_source

[trophies.platinum]                  # optional for policy = "large"; forbidden for "small" and "freemium"
name = "Completionist"               # optional; defaults to "<title> Platinum"
detail = "Unlock every trophy in Example."

# Optional per-trophy overrides keyed by Steam API name (or display name when API name is unavailable):
[trophies.overrides.ACH_FIRST_WIN]
grade = "B"                          # B/bronze (15 pts), S/silver (30 pts), G/gold (90 pts)
# hidden = false                     # override Steam's hidden flag
# name = "First Win"                 # override Steam's display name
# detail = "Win your first match."   # override Steam's description
# key = "GAME_FIRST_WIN"             # override runtime key written to trophies.tsv (defaults to steam_name table key or Steam API name)
# steam_name = "First Win"           # match a Steam achievement by display name (table name also sets the runtime key unless key is set)
# exclude = true                     # omit a Steam achievement (e.g. DLC or to fit point budget)
```

### Limits and validation

- At most 128 trophies in total (`id` values `0` through `127`, contiguous with no gaps).
- At most one platinum trophy, configured under `[trophies.platinum]` (`id = 0`, `pid = -1`, never hidden); all other trophies link to it (`pid = 000`).
- `policy = "small"` and `policy = "freemium"` omit `[trophies.platinum]` and start unlockable IDs at `id = 0` (`pid = -1`).
- Titles and trophy names are limited to 127 UTF-8 bytes (128 bytes with the NUL terminator); details are limited to 1023 UTF-8 bytes (1024 bytes with NUL).
  Control characters (`0x00`-`0x1F`) other than line breaks are rejected in `port.toml` (`\r\n` and `\r` are normalized to `\n`), titles allow at most 3 lines, and platinum/item trophy names must be a single line.
  Steam-fetched strings are sanitized and UTF-8 truncated if needed so upstream formatting quirks never break a build.

## Steam fetch, cache, and offline fallback

At build time, `vitakit.trophies` fetches achievement metadata and unlocked icons for `[game] steam_app_id` into `work/trophies/cache/` using public, keyless Steam endpoints:

1. **Steam Community stats page** (`https://steamcommunity.com/stats/<appid>/achievements?l=<lang>` with `Cookie: Steam_Language=<lang>`):
   Valve's modern SSR payload (`<script type="application/json" id="valve-ssr-data">`) provides `api_name`, localized `name` and `description` (including for hidden achievements), `hidden`, unlocked `icon_achieved` filename, and `globalpercentages`.
   If a page serves the legacy `<div class="achieveRow">` HTML instead, the fallback parser extracts display name, description, unlock percentage, and icon URL without `api_name`; ports can map those entries explicitly via `[trophies.overrides.<game_key>] steam_name = "<display name>"` or `[trophies.overrides."<display name>"] key = "<game_key>"` (runtime-key precedence is explicit `key`, then the `steam_name` override table key, then Steam `api_name`, then the lock key). When `trophies.lock` is keyed by API names and legacy HTML returns no API names, the build refuses to double the lock unless every entry maps through explicit `steam_name`/`key` overrides, and warns whenever display names become runtime keys.
2. **Keyless global percentages API** (`ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/?gameid=<appid>`):
   Returns `api_name -> percent` JSON without an API key and supplies or confirms unlock rarity.
3. **Optional Web API schema** (`ISteamUserStats/GetSchemaForGame/v2`):
   Used only when the `STEAM_WEB_API_KEY` environment variable is set; adds authoritative `api_name`, `displayName`, `hidden`, and icon URL (and supplements hidden descriptions from the community page when `GetSchemaForGame` omits them).
   The API key is redacted and never written to cache manifests, stamps, or logs.

Every raw response and downloaded icon is cached under `work/trophies/cache/` (`raw/`, `icons/`, `manifest.json`, and `stamp.txt`) with its SHA-256 hash so builds are reproducible and work completely offline once cached.
If Steam is unreachable and no cache exists yet, `build` and the pipeline log a clear fallback line and build using generated placeholder icons and `port.toml`/`trophies.lock` text rather than crashing.

## Icons

No trophy PNGs are committed in a port repository; resolved icons are written only to `work/trophies/resolved/`:

- **Achievement icons (`TROP001.PNG`..`TROPnnn.PNG`, `240x240` RGBA)**: Steam serves unlocked achievement icons as `64x64` or `256x256` JPEGs.
  The kit resizes them to `240x240` RGBA PNG with Lanczos resampling (`Image.Resampling.LANCZOS`), chosen over nearest-neighbour because `64 -> 240` is a non-integer `3.75x` scale (which causes uneven 3px/4px bands under nearest-neighbour) and `256 -> 240` is a `0.9375x` downscale (which drops arbitrary rows and columns under nearest-neighbour).
- **Set banner (`ICON0.PNG`, `320x176` RGBA)**: composed by cover-cropping the game's already-fetched LiveArea or store art (`work/livearea/store/` or `work/livearea/`), optionally guided by `[trophies] icon_source` and `icon_crop`.
  When no LiveArea art is available, the kit draws a deterministic `320x176` banner placeholder at build time.
- **Platinum and offline fallbacks (`TROP000.PNG` and missing icons)**: Steam has no platinum achievement, so the kit draws a deterministic grade-tinted `240x240` RGBA medallion placeholder at build time for platinum and for any trophy whose Steam icon is unavailable offline.

## Rarity-based grade fitting

Steam achievements have no Bronze/Silver/Gold grades, so the kit derives grades deterministically from Steam's global unlock percentages:

- Rarest achievements (lowest global unlock percentage) receive Gold (`G = 90` pts), then Silver (`S = 30` pts), then Bronze (`B = 15` pts), with Platinum at `0` pts.
- Policy point budgets follow Sony's verifier:
  - `"large"`: `950-1050` points plus Platinum (`id = 0`) and at least one Gold trophy (feasible for `11..65` unlockable achievements).
  - `"small"`: `285-315` points with no Platinum (feasible for `4..21` achievements).
  - `"freemium"`: `15-315` points with no Platinum (feasible for `1..21` achievements).
- Any achievement with an explicit `grade` under `[trophies.overrides.<key>]` keeps its fixed grade first.
- For the remaining `M` achievements, `fit_grades` enumerates all `(g, s, b)` triples (`g + s + b = M`, respecting the `large` Gold requirement) whose total points fall inside the policy budget, and picks the triple minimizing the pure-integer objective:
  `((100*G - 15*N)^2 + (100*S - 30*N)^2 + (100*B - 55*N)^2, abs(points - target_points), -G, -S)`.
  This steers the total set toward PlayStation's ~15% Gold / 30% Silver / 55% Bronze balance while staying inside budget.
- Free achievements are then sorted by `(global_percent_asc, key_asc, index_asc)` (missing percentages sort at `100.0`) and assigned the first `g` to Gold, next `s` to Silver, and the rest to Bronze.
- When the achievement count (or fixed overrides) cannot meet the policy's point budget, the kit still assigns the closest valid grades and emits a warning suggesting `"small"`, `"freemium"`, `"large"`, `exclude = true`, or grade overrides (PS Vita firmware does not enforce point totals, though `psp2pubcmd file_verify` checks them).

## ID lock (`trophies.lock`)

Trophy IDs are assigned deterministically and persisted in a committed plain-text TSV file (`trophies.lock` at the port root, configurable via `[trophies] lock_file`):

```tsv
# PS Vita trophy ID lock (do not renumber shipped IDs).
# Columns: <id>\t<steam_id>
1	ACH_FIRST_WIN
2	ACH_SECOND_WIN
```

- Existing entries always keep their locked integer ID, even if Steam reorders achievements or inserts new ones earlier in the list (if a locked achievement disappears from Steam, its ID is kept with fallback text and a warning).
- Any newly discovered non-excluded Steam achievement is appended with the next free ID (`max_id + 1`).
- Marking an already-locked achievement `exclude = true` is always rejected (online or offline) so shipped IDs cannot develop gaps or shift.
- `trophies.lock` contains only IDs and keys (Steam API names or configured override keys; display names only in unmapped legacy HTML fallback), with no descriptions or assets.

## CLI

```
uv run python -m vitakit.trophies fetch [--port DIR] [--force]
uv run python -m vitakit.trophies build [--out DIR] [--port DIR] [--offline] [--force]
uv run python -m vitakit.trophies verify [TROPHY.TRP] [--port DIR] [--no-pubcmd]
uv run python -m vitakit.trophies dump TROPHY.TRP [--extract DIR]
```

- `fetch` downloads Steam achievement metadata and icons into `work/trophies/cache/`, verifies and records their SHA-256 hashes, and appends any new achievements to `trophies.lock`.
- `build` runs `fetch` (reusing the cache if valid, or falling back gracefully to placeholders and `port.toml`/`trophies.lock` text when offline with no cache), resolves icons into `work/trophies/resolved/`, packs an unencrypted v2 `TROPHY.TRP` (including any `TROP_xx.SFM` extra languages) with its SHA-1 header digest, writes `trophies.tsv`, and stamps `work/trophies/stamp.txt`.
- `verify` checks `port.toml` + `trophies.lock` + cache (without mutating the lock or contacting Steam) when no TRP path is given, or checks a `TROPHY.TRP` file's header, SHA-1, XML, and PNG dimensions.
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

When `[trophies]` is present in `port.toml`, both the editor-free builder and the editor pipeline run `fetch` + `build` automatically:

- **TROPHY.TRP** is written to `sce_sys/trophy/<np_comm_id>/TROPHY.TRP`.
- **Key map** (`trophies.tsv`: line 1 `np_comm_id\t<ID>`, then `<id>\t<key>`) is written to `Media/Plugins/trophies.tsv`.
- **Native plugin** (`<Prefix>Trophy.suprx` and `<Prefix>Trophy.suprx.b.suprx`) is built automatically by `Pipeline.native_plugins(out)` into `work/native/trophy` and copied into `Media/Plugins/`.
- **ApplicationInfo globals**: the editor-free builder sets `g_PSP2TitleNPCommsId` and `g_PSP2TitleNPHasTrophyPack = true` in `ApplicationInfo.cpp`.
  The editor build passes `-vitaNpCommId` and `-vitaTrophyPack` to `DowngradeBuild.cs`, which sets `PlayerSettings.PSVita.npCommunicationsID`, zeroed `npCommsSig` (160 bytes) and `npCommsPassphrase` (128 bytes), and `npTrophyPackPath` (and clears all four fields when trophy arguments are absent).
- **`param.sfo` and `NP_COMMUNICATION_ID`**: `NP_COMMUNICATION_ID` is intentionally omitted from `sce_sys/param.sfo`.
  The PS Vita trophy runtime locates `app0:sce_sys/trophy/<NPCOMMID>/TROPHY.TRP` from the `SceNpCommunicationId` passed to `sceNpTrophyCreateContext`, not from `param.sfo`.
  Unity 2018.2's own `PostProcessPSP2Player` likewise removes `NP_COMMUNICATION_ID` from `param.sfo` unless `PlayerSettings.PSVita.npSupportGBMorGJP` (PSN Game Base Metadata / Joinable Party) is enabled.
