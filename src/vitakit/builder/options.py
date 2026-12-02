"""The builder's per-port options: the [builder] table of the port's port.toml.

Every key is optional but content_id; a key the builder doesn't know stops it (a typo would otherwise
leave a port on the default without a word). docs/builder.md lists them.

    [builder]
    content_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"    # param.sfo's CONTENT_ID (DowngradeBuild.cs sets it)
    short_title = "Example"                               # STITLE; default: [game] name
    hooks = "tools/builder/port_hooks.py"                 # a Python file that registers hooks (hooks.py)
"""

from vitakit import port

DEFAULTS = {
    # PlayerSettings that the port's build script (DowngradeBuild.cs) sets before a PS Vita build.
    'content_id': None,  # required for package.py and editor_settings.player_settings()
    'short_title': None,  # default: the game's name
    'memory_expansion_mode': '3',  # ExpandBy109MB
    # psp2AppVersion, param.sfo's APP_VER ("XX.YY"); default: the port's latest vM.m.p tag (vitakit.version).
    'app_version': None,
    # <player_name>.self and .bat in the build folder; default '<slug>-<major>.<minor>' of the target Unity.
    'player_name': None,
    # BuildSettings' m_BuildGUID is uuid5(URL, '<build_guid_seed>:' + the scenes); default '<slug>-vita'.
    'build_guid_seed': None,
    # Script execution orders the editor gives types with no attribute or plugin meta: {"Namespace.Type": order}.
    'execution_order': {},
    # Imported files' objects (sprites, textures) inside a serialized file: 'fileid' (by fileID, then GUID: a
    # texture's single sprite before every sheet's) or 'guid' (by GUID, then fileID).
    'imported_order': 'fileid',
    # A MonoBehaviour whose m_Script resolves to no script: 'error' stops the build; 'empty' writes it as Unity
    # writes a missing script's (no script, its base fields only), for components the port leaves out.
    'missing_scripts': 'error',
    # AnimatorControllers taken from the game's own files when one of the same name plays the same clips
    # (animation.from_game): for games whose editor (Unity 6) baked controllers this builder can't.
    'game_controllers': False,
    # Textures stored at the importer's maxTextureSize: false refuses what 2018.2 would downscale; 'importer'
    # applies maxTextureSize and nPOTScale as Unity 2018.2's TextureImporter does (leaving nPOTScale=0 sprites at
    # their own size); true also scales any compressed texture to powers of two.
    'texture_resize': False,
    # Mipmaps built as the importer does (textures.mip_levels); false stores one level whatever the importer says.
    'texture_mipmaps': True,
    # DXT1 asked for an image with alpha: one-bit alpha (bc1a.py) rather than DXT1's opaque colours, and RGBA32
    # rather than RGB24 for such a texture at a size the PS Vita can't compress.
    'dxt1_punch_alpha': False,
    # AssetBundles declared by assetBundleName in .meta files; false skips them (e.g. Addressables moved to a scene).
    'asset_bundles': True,
    # make.py builds the code module on a thread beside the data pass (--serial turns it off for one build).
    'code_module_beside_data': False,
    # make.py removes the data files an older build left in the folder that this one didn't write.
    'remove_stale': False,
    # <out>.incomplete beside the build folder while make.py (or build.py alone) writes it.
    'incomplete_marker': False,
    # Hold a lock while build.py and make.py write a build folder (the 'lock' hook takes it), waiting this long.
    'build_lock': False,
    'build_lock_wait': 1800,
    # work/ with its junctions resolved (a worktree's or a build snapshot's work/ is a junction to the main
    # checkout's): the caches that key on paths then match from every checkout.
    'shared_work': False,
    # A Python file, relative to the port's root, that registers hooks (hooks.py); loaded once per process.
    'hooks': None,
}


class OptionError(ValueError):
    pass


def load(table):
    """DEFAULTS updated with table; unknown keys raise OptionError."""
    unknown = sorted(set(table) - set(DEFAULTS))
    if unknown:
        raise OptionError(f'port.toml [builder]: unknown key(s) {", ".join(unknown)} (known: {", ".join(DEFAULTS)})')
    values = {**DEFAULTS, **table}
    if values['imported_order'] not in ('fileid', 'guid'):
        raise OptionError("port.toml [builder] imported_order: 'fileid' or 'guid'")
    if values['missing_scripts'] not in ('error', 'empty'):
        raise OptionError("port.toml [builder] missing_scripts: 'error' or 'empty'")
    if values['texture_resize'] not in (False, True, 'importer'):
        raise OptionError("port.toml [builder] texture_resize: false, true or 'importer'")
    return values


def current():
    return load(port.current().extra.get('builder', {}))
