"""The project settings as the editor holds them when it builds the PS Vita player.

The project's ProjectSettings folder is the AssetRipper export of the game's project (typically Unity
2019+). When Unity 2018.2 first opens it, it adds the PlayerSettings fields of its own version the export lacks, with
their defaults, and drops a shader from GraphicsSettings' Always Included Shaders; the pipeline's
build script (tools/downgrade/unity/DowngradeBuild.cs) then sets the PS Vita title.
player_settings() and graphics_settings_text() do the same, so a project the editor never opened
builds like one it saved.
"""

import functools

from vitakit import common, trophies, version

from . import unityyaml
from .paths import OPTIONS, PORT, PROJECT

BUILTIN_EXTRA = '0000000000000000f000000000000000'
# The editor takes Hidden/VideoDecodeOSX out of Always Included Shaders when it loads the settings the
# Unity 2020 export wrote (they list it after Hidden/VideoDecode); the cause is not known.
EDITOR_DROPS = {16001}

# Unity 2018.2.19f1's values for PlayerSettings fields the export lacks, as the editor saves them:
# the editor-only PS Vita fields the build reads, and the player's fields whose default is not zero.
EDITOR_DEFAULTS = {
    'n3dsEnableSharedListOpt': '1',
    'psp2AcquireBGM': '1',
    'vrSettings': {
        'cardboard': {'depthFormat': '0', 'enableTransitionView': '0'},
        'daydream': {
            'depthFormat': '0',
            'useSustainedPerformanceMode': '0',
            'enableVideoLayer': '0',
            'useProtectedVideoMemory': '0',
            'minimumSupportedHeadTracking': '0',
            'maximumSupportedHeadTracking': '1',
        },
        'hololens': {'depthFormat': '1', 'depthBufferSharingEnabled': '0'},
        'oculus': {'sharedDepthBuffer': '0', 'dashSupport': '0'},
    },
    'psp2NPAgeRating': '12',
    'psp2NPCommsID': '',
    'psp2NPCommsPassphrase': '',
    'psp2NPCommsSig': '',
    'psp2NPTrophyPackPath': '',
    'psp2MemoryExpansionMode': '0',
    'psp2SaveDataQuota': '10240',
    'psp2ParentalLevel': '1',
    'psp2ShortTitle': 'Not Set',
    'psp2ContentID': 'IV0000-ABCD12345_00-0123456789ABCDEF',
    'psp2Category': '0',
    'psp2MasterVersion': '01.00',
    'psp2AppVersion': '01.00',
    'psp2EnterButtonAssignment': '2',
}


@functools.cache
def app_version():
    """psp2AppVersion (param.sfo's APP_VER): [builder] app_version, else the port's latest release tag
    (vitakit.version), logged once per run."""
    found = version.app_version(PORT.root, OPTIONS['app_version'])
    common.log(str(found))
    return found.version


def build_script():
    """What the port's DowngradeBuild.cs sets before a PS Vita build (the IL2CPP arguments it adds are il2cpp.py's):
    port.toml's [builder] content_id, short_title (default: the game's name) and memory_expansion_mode, the app
    version (app_version; the pipeline passes the editor the same value as -vitaAppVersion), and the [trophies] NP
    communications ID and trophy pack path when configured."""
    content_id = OPTIONS['content_id']
    if not content_id:
        raise RuntimeError('port.toml [builder] content_id is not set (e.g. "IV0000-ABCD00001_00-GAMEVITA00000000")')
    values = {
        'psp2ContentID': content_id,
        'psp2ShortTitle': OPTIONS['short_title'] or PORT.game.name,
        'psp2MemoryExpansionMode': str(OPTIONS['memory_expansion_mode']),
        'psp2AppVersion': app_version(),
    }
    if trophies.configured(PORT):
        trophy_set = trophies.load(PORT)
        values['psp2NPCommsID'] = trophy_set.np_comm_id
        values['psp2NPTrophyPackPath'] = trophies.trp_relpath(trophy_set.np_comm_id).as_posix()
    return values


def with_defaults(fields, defaults):
    """fields with every key of defaults it lacks, nested mappings included."""
    out = dict(fields)
    for key, value in defaults.items():
        if key not in out:
            out[key] = value
        elif isinstance(value, dict) and isinstance(out[key], dict):
            out[key] = with_defaults(out[key], value)
    return out


def graphics_settings_text(project=PROJECT):
    """GraphicsSettings.asset as the editor holds it: without the Always Included Shaders it drops."""
    text = (project / 'ProjectSettings' / 'GraphicsSettings.asset').read_text(encoding='utf-8')
    head, rest = text.split('m_AlwaysIncludedShaders:', 1)
    block, tail = rest.split('m_PreloadedShaders', 1)
    dropped = {f'  - {{fileID: {fid}, guid: {BUILTIN_EXTRA}, type: 0}}' for fid in EDITOR_DROPS}
    block = ''.join(line for line in block.splitlines(keepends=True) if line.rstrip('\r\n') not in dropped)
    return head + 'm_AlwaysIncludedShaders:' + block + 'm_PreloadedShaders' + tail


def graphics_settings(project=PROJECT):
    """The GraphicsSettings fields as the editor holds them."""
    return unityyaml.documents(graphics_settings_text(project))[0].fields


def player_settings(project=PROJECT):
    """The PlayerSettings fields of ProjectSettings.asset as the editor builds with them."""
    (doc,) = unityyaml.load(project / 'ProjectSettings' / 'ProjectSettings.asset')
    return {**with_defaults(doc.fields, EDITOR_DEFAULTS), **build_script()}
