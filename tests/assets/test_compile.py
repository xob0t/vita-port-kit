"""Compile checks for the kit's C# assets (docs/assets.md).

- The kit's files as written (KitCompat): compat library (all VITAKIT_* switches off and on, Windows and PS Vita,
  Unity 5 shims, and Clock without PowerWatch), rewriter, one-file tools, and editor scripts.
- Synthetic port rendering: kit files rendered with synthetic port names (DemoCompat) combined with partial-class
  remainders implementing the kit's Port* hooks.

Compile tests skip cleanly when csc.exe, Unity 2018.2 managed assemblies, or Mono.Cecil 0.10.0-beta6 are missing.
"""

import re

import compiling
import pytest

from vitakit import assets

MISSING_TOOLS = [
    reason
    for reason, ok in (
        ('no .NET Framework csc.exe', compiling.csc()),
        ('no Unity 2018.2 managed assemblies', compiling.unity_data()),
        ('no Mono.Cecil 0.10.0-beta6', compiling.cecil()),
    )
    if not ok
]
needs_tools = pytest.mark.skipif(bool(MISSING_TOOLS), reason='; '.join(MISSING_TOOLS))

# Every UnityEngine module the kit's compat library references.
ALL_MODULES = sorted(
    {
        'AIModule', 'AnimationModule', 'AssetBundleModule', 'AudioModule', 'DirectorModule', 'GridModule',
        'IMGUIModule', 'ImageConversionModule', 'JSONSerializeModule', 'ParticleSystemModule', 'ParticlesLegacyModule',
        'Physics2DModule', 'PhysicsModule', 'ScreenCaptureModule', 'TextRenderingModule', 'TilemapModule', 'UIModule',
        'UnityWebRequestAudioModule', 'UnityWebRequestModule', 'VideoModule', 'VRModule',
    }
)  # fmt: skip
SWITCH = re.compile(r'\bVITAKIT_[A-Z0-9_]+\b')


def kit_switches(relatives):
    found = set()
    for relative in relatives:
        found |= set(SWITCH.findall(assets.path(relative).read_text(encoding='utf-8')))
    return sorted(found)


def compat_files(unity5=False):
    files = ['Compat2018.cs', *assets.files('compat/*.cs')]
    drop = 'compat/ApiShims.cs' if unity5 else 'compat/ApiShimsUnity5.cs'
    return [f for f in files if f != drop]


def test_assets_inventory_and_rendering(tmp_path):
    for relative in (*assets.TOOLS, *assets.REWRITER, *assets.USCSANDBOX_PATCHES):
        assert assets.path(relative).is_file()
    names = assets.Names('Demo', 'Recovered.Demo')
    staged = assets.stage(
        ['compat/Clock.cs', 'compat/PowerWatch.cs', 'patches/uscsandbox-swizzle.patch'], tmp_path, names
    )
    clock_text = staged[0].read_text(encoding='utf-8')
    assert 'namespace DemoCompat' in clock_text
    assert 'DemoClockSetArm' in clock_text
    assert '-demo-cpu-mhz' in clock_text
    assert 'VITAKIT_CLOCK_NO_HOLD' in clock_text  # kit switches are never renamed
    power_text = staged[1].read_text(encoding='utf-8')
    assert 'DEMO_POWER watching' in power_text
    assert '-demo-clock-settle' in power_text
    assert staged[2].read_bytes() == assets.path('patches/uscsandbox-swizzle.patch').read_bytes()


@needs_tools
@pytest.mark.parametrize('switches', ['off', 'on'])
@pytest.mark.parametrize('vita', [False, True], ids=['windows', 'vita'])
def test_kit_compat_compiles(switches, vita):
    files = compat_files()
    defines = (['KIT_VITA'] if vita else []) + (kit_switches(files) if switches == 'on' else [])
    references = compiling.compat_references(compiling.unity_data(), ALL_MODULES, ['System.Xml.dll'])
    out = compiling.scratch() / 'kit' / f'KitCompat-{switches}-{int(vita)}.dll'
    compiling.compile_compat([assets.path(f) for f in files], out, references, defines)


@needs_tools
@pytest.mark.parametrize('vita', [False, True], ids=['windows', 'vita'])
def test_kit_compat_unity5_shims_compile(vita):
    files = compat_files(unity5=True)
    defines = ['KIT_VITA'] if vita else []
    references = compiling.compat_references(compiling.unity_data(), ALL_MODULES, ['System.Xml.dll'])
    out = compiling.scratch() / 'kit' / f'KitCompat-u5-{int(vita)}.dll'
    compiling.compile_compat([assets.path(f) for f in files], out, references, defines)


@needs_tools
def test_kit_compat_clock_without_powerwatch():
    files = [
        'Compat2018.cs',
        'compat/Helpers.cs',
        'compat/ProbeFiles.cs',
        'compat/Settings.cs',
        'compat/Saves.cs',
        'compat/Diag.cs',
        'compat/Clock.cs',
    ]
    references = compiling.compat_references(compiling.unity_data(), ALL_MODULES)
    out = compiling.scratch() / 'kit' / 'KitCompat-nohold.dll'
    compiling.compile_compat([assets.path(f) for f in files], out, references, ['KIT_VITA', 'VITAKIT_CLOCK_NO_HOLD'])


@needs_tools
@pytest.mark.parametrize('switches', ['off', 'on'])
def test_kit_rewriter_compiles(switches):
    files = ['DowngradeAssemblies.cs', *assets.files('rewriter/*.cs')]
    defines = kit_switches(files) if switches == 'on' else []
    out = compiling.scratch() / 'kit' / f'DowngradeAssemblies-{switches}.exe'
    compiling.run_csc(
        ['/target:exe', *(f'/define:{d}' for d in defines), f'/r:{compiling.cecil()}', *map(assets.path, files)], out
    )


@needs_tools
@pytest.mark.parametrize('tool', sorted(assets.TOOLS))
def test_kit_tool_compiles(tool):
    references = [f'/r:{compiling.cecil()}'] if 'Mono.Cecil' in assets.TOOLS[tool] else []
    out = compiling.scratch() / 'kit' / tool.replace('.cs', '.exe')
    compiling.run_csc(['/target:exe', *references, assets.path(tool)], out)


@needs_tools
@pytest.mark.parametrize('switches', ['off', 'on'])
def test_kit_editor_scripts_compile(switches):
    files = assets.files('unity/*.cs')
    defines = kit_switches(files) if switches == 'on' else []
    references = compiling.unity_editor_references(compiling.unity_data())
    out = compiling.scratch() / 'kit' / f'Editor-{switches}.dll'
    compiling.compile_editor([assets.path(f) for f in files], out, references, defines)


@needs_tools
@pytest.mark.parametrize('vita', [False, True], ids=['windows', 'vita'])
def test_synthetic_port_rendered_compat_compiles(tmp_path, vita):
    names = assets.Names('Demo', 'Recovered.Demo')
    staged = assets.stage(compat_files(), tmp_path / 'kit', names)
    remainder = tmp_path / 'PortHooks.cs'
    remainder.write_text(
        """
namespace DemoCompat
{
    public partial class Diag
    {
        static partial void PortModules()
        {
            Guard("PowerWatch", PowerWatch.Install);
            Guard("Clock", Clock.Install);
        }
    }

    public static partial class ProbeFiles
    {
        static partial void PortTitle(ref string title) { title = "Demo"; }
    }

    public static partial class Saves
    {
        static partial void PortVitaFolder(ref string folder) { folder = "ux0:data/Demo"; }
    }
}
""",
        encoding='utf-8',
    )
    references = compiling.compat_references(compiling.unity_data(), ALL_MODULES, ['System.Xml.dll'])
    defines = [names.vita_define] if vita else []
    compiling.compile_compat([*staged, remainder], tmp_path / f'DemoCompat-{int(vita)}.dll', references, defines)


@needs_tools
def test_synthetic_port_rendered_rewriter_and_editor_compile(tmp_path):
    names = assets.Names('Demo', 'Recovered.Demo')
    rewriter_staged = assets.stage(['DowngradeAssemblies.cs', *assets.files('rewriter/*.cs')], tmp_path / 'rw', names)
    rewriter_rem = tmp_path / 'PortRewriter.cs'
    rewriter_rem.write_text(
        """
using System.Collections.Generic;

partial class DowngradeAssemblies
{
    static partial void PortPasses(List<Pass> passes)
    {
        passes.Add(new Pass("Resources", Scope.Game, RouteResourceLoads));
    }
}
""",
        encoding='utf-8',
    )
    compiling.run_csc(
        ['/target:exe', f'/r:{compiling.cecil()}', *rewriter_staged, rewriter_rem],
        tmp_path / 'DowngradeAssemblies.exe',
    )

    editor_staged = assets.stage(assets.files('unity/*.cs'), tmp_path / 'ed', names)
    editor_rem = tmp_path / 'PortEditor.cs'
    editor_rem.write_text(
        """
public static partial class DowngradeBuild
{
    static partial void PortConfigure()
    {
        ContentId = "IV0000-DEMO00001_00-DEMOVITA00000000";
        ShortTitle = "Demo";
    }
}
""",
        encoding='utf-8',
    )
    references = compiling.unity_editor_references(compiling.unity_data())
    compiling.compile_editor([*editor_staged, editor_rem], tmp_path / 'DemoEditor.dll', references)


def test_missing_nested_types_are_deferred():
    """Missing nested types go through RecordMissingType/ReportMissingTypes just like top-level ones, so an unused
    TypeRef left over after a pass removed its callers is not reported as UNRESOLVED."""
    text = assets.path('DowngradeAssemblies.cs').read_text(encoding='utf-8')
    assert 'if (target.ContainsKey(type.DeclaringType.FullName))' in text
    block = text.split('if (target.ContainsKey(type.DeclaringType.FullName))', 1)[1].split('}', 1)[0]
    assert 'RecordMissingType(module.Name, type.FullName)' in block
    assert 'problems.Add' not in block
