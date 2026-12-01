"""Project settings, link.xml, Windows native plugins and texture compression rules.

A port calls these from its asset_rules() with its own tables, or provides a custom rule where a game needs extra
handling (preloaded assets, custom PlayerSettings templates, etc.)."""

import re
import sys
from pathlib import Path

from vitakit.common import expect, folder_meta, game_data, guid_for, listing, log, meta_of
from vitakit.downgrade.rules import current_text

# ---------------------------------------------------------------- link.xml


def link_xml(assemblies: list, platform: str, preserve: dict | None = None, linked: dict | None = None):
    """The linker's link.xml for the platform; assemblies: the game's and the plugins' DLLs, kept whole. preserve:
    {platform: {engine assembly: [types only reflection reaches]}} (e.g.
    {'vita': {'UnityEngine.PSVitaModule': ['UnityEngine.PSVita.Diagnostics']}}); linked: {platform: {plugin
    assemblies left to the linker}} (e.g. {'vita': {'Rewired_Windows'}})."""
    kept = (preserve or {}).get(platform, {})
    left = (linked or {}).get(platform, set())
    lines = ['<linker>']
    lines += [
        f'  <assembly fullname="{dll.stem}" preserve="all"/>' for dll in sorted(assemblies) if dll.stem not in left
    ]
    for assembly, types in sorted(kept.items()):
        lines.append(f'  <assembly fullname="{assembly}">')
        lines += [f'    <type fullname="{t}" preserve="all"/>' for t in sorted(types)]
        lines.append('  </assembly>')
    return '\n'.join([*lines, '</linker>', ''])


# ---------------------------------------------------------------- settings

# The export writes the game's productGUID as Unity 2022 does, a mapping of its four 32-bit words, which 2018.2
# doesn't read: the editor then made a new random one at every build, so no two builds were the same. Written in
# 2018's form, 32 hex digits, each word's from its lowest four bits up.
PRODUCT_GUID = re.compile(r'^  productGUID:\n((?:    data\[\d\]: \d+\n){4})', re.MULTILINE)


def product_guid(text: str):
    match = PRODUCT_GUID.search(text)
    if not match:
        sys.exit('ProjectSettings has no productGUID in the form the export writes (four data[] words)')
    words = [int(word) for word in re.findall(r': (\d+)', match[1])]
    digits = ''.join(f'{(word >> (4 * i)) & 15:x}' for word in words for i in range(8))
    return text[: match.start()] + f'  productGUID: {digits}\n' + text[match.end() :]


def set_keys(text: str, rules: dict, what: str, indent='  ', missing='stop', repeated='stop'):
    """text with each key of rules set to its value, at that indent. missing: 'stop' or 'append' (a key the source
    version no longer has goes at the end of the file's one mapping); repeated: 'stop' (exactly one entry each) or
    'all' (every entry: one per quality level)."""
    for key, value in rules.items():
        text, count = re.subn(rf'^({indent}{key}:).*$', rf'\g<1> {value}', text, flags=re.MULTILINE)
        if count == 0 and missing == 'append':
            text = text.rstrip('\n') + f'\n{indent}{key}: {value}\n'
        elif count == 0:
            sys.exit(f'{what} has no {key}')
        elif count > 1 and repeated == 'stop':
            sys.exit(f'{what} has {count} entries for {key}')
    return text


# Player settings whose 2018 defaults differ from the newer versions' behaviour (every port's).
SETTING_RULES = {
    # Unity 2019.3 removed the launch-time resolution dialog; 2018 shows it unless disabled.
    'displayResolutionDialog': '0',
    # Games ship without a player log (boot.config nolog); the port's test tools read it.
    'usePlayerLog': '1',
}
# Physics: newer Unity says when physics steps with m_SimulationMode, where 2018 has m_AutoSimulation, which the export
# writes as 0: physics would never step.
PHYSICS_RULES = {'m_AutoSimulation': '1'}


def settings_overlay(
    exported: Path,
    platform: str,
    player: dict | None = None,
    platform_player: dict | None = None,
    platform_quality: dict | None = None,
    physics: dict | None = None,
    platform_audio: dict | None = None,
    one_quality_level=False,
):
    """ProjectSettings with 2018's productGUID and the player settings (player: SETTING_RULES and the port's;
    platform_player: {platform: {key: value}}, e.g. {'vita': {'psp2PowerMode': '2'}}); QualitySettings with
    platform_quality (every level; one_quality_level: require exactly one quality level); DynamicsManager with physics
    (PHYSICS_RULES; {} leaves it); AudioManager with platform_audio (e.g. PS Vita voice count)."""
    settings = Path('ProjectSettings')
    relative = settings / 'ProjectSettings.asset'
    text = product_guid((exported / relative).read_text(encoding='utf-8'))
    rules = {**SETTING_RULES, **(player or {}), **(platform_player or {}).get(platform, {})}
    overlay = {relative: set_keys(text, rules, 'ProjectSettings', missing='append').encode('utf-8')}
    quality = (platform_quality or {}).get(platform, {})
    if quality:
        relative = settings / 'QualitySettings.asset'
        text = (exported / relative).read_text(encoding='utf-8')
        repeated = 'stop' if one_quality_level else 'all'
        overlay[relative] = set_keys(text, quality, 'QualitySettings', '    ', repeated=repeated).encode('utf-8')
    physics = PHYSICS_RULES if physics is None else physics
    if physics:
        relative = settings / 'DynamicsManager.asset'
        text = (exported / relative).read_text(encoding='utf-8')
        overlay[relative] = set_keys(text, physics, 'DynamicsManager').encode('utf-8')
    audio = (platform_audio or {}).get(platform, {})
    if audio:
        relative = settings / 'AudioManager.asset'
        text = (exported / relative).read_text(encoding='utf-8')
        overlay[relative] = set_keys(text, audio, 'AudioManager').encode('utf-8')
    return overlay


# ---------------------------------------------------------------- the Windows player's native plugins

NATIVE_PLUGIN_META = """fileFormatVersion: 2
guid: {guid}
PluginImporter:
  serializedVersion: 2
  iconMap: {{}}
  executionOrder: {{}}
  isPreloaded: 0
  isOverridable: 0
  platformData:
  - first:
      Any:
    second:
      enabled: 0
      settings: {{}}
  - first:
      Editor: Editor
    second:
      enabled: 1
      settings:
        CPU: x86_64
        OS: Windows
  - first:
      Standalone: Win64
    second:
      enabled: 1
      settings:
        CPU: AnyCPU
  userData:
  assetBundleName:
  assetBundleVariant:
"""


def native_plugin_overlay(game: Path, skipped=('steam_api',)):
    """AssetRipper exports managed code only; carry the game's 64-bit native plugins over for Windows players, but
    those whose name starts with one of skipped (Steam's: the stubbed Steamworks never loads it)."""
    source = game_data(game) / 'Plugins' / 'x86_64'
    folder = Path('Assets') / 'Plugins' / 'x86_64'
    overlay = folder_meta(folder)
    for dll in sorted(source.glob('*.dll')):
        if dll.stem.startswith(tuple(skipped)):
            continue
        overlay[folder / dll.name] = dll.read_bytes()
        overlay[meta_of(folder / dll.name)] = NATIVE_PLUGIN_META.format(guid=guid_for('native', dll.name)).encode()
    log('Native plugins: ' + ', '.join(p.name for p in overlay if p.suffix == '.dll'))
    return overlay


# ---------------------------------------------------------------- textures

# The export writes each texture's format in its .meta (textureFormat) but imports it compressed ("automatic",
# textureCompression 2). A game that draws its text by copying glyphs on the GPU (Graphics.CopyTexture) between
# textures needs them in the format it shipped (compressed copies render blank). These formats are the
# uncompressed ones.
UNCOMPRESSED_TEXTURE_FORMATS = {1, 2, 3, 4, 5, 7, 9, 13, 14, 15, 16, 17, 18, 19, 20}
TEXTURE_FORMAT = re.compile(r'^  textureFormat: (-?\d+)$', re.MULTILINE)
TEXTURE_COMPRESSION = re.compile(r'^(    textureCompression: )\d+$', re.MULTILINE)


def texture_compression_overlay(exported: Path, overlay: dict, minimum=0):
    """The textures the game shipped uncompressed, imported uncompressed on every platform; minimum: how many there
    must be (common.expect)."""
    result, kept = {}, 0
    for relative, stat in listing(exported / 'Assets').items():
        if stat is None or relative.suffix != '.meta' or relative.suffixes[-2:-1] != ['.png']:
            continue
        path = Path('Assets') / relative
        text = current_text(exported, overlay, path)
        match = TEXTURE_FORMAT.search(text)
        if not match or 'TextureImporter:' not in text:
            continue
        if int(match[1]) not in UNCOMPRESSED_TEXTURE_FORMATS:
            kept += 1
            continue
        new, count = TEXTURE_COMPRESSION.subn(r'\g<1>0', text)
        if not count:
            sys.exit(f'{path}: a TextureImporter without textureCompression, which texture_compression_overlay sets')
        if new != text:
            result[path] = new.encode('utf-8')
    expect(len(result), minimum, 'textures imported uncompressed, as the game shipped them')
    log(f'Textures: {len(result)} imported uncompressed as the game shipped them; {kept} kept compressed')
    return result
