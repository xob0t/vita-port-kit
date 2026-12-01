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
        ['compat/Clock.cs', 'compat/PowerWatch.cs', 'compat/Trophies.cs', 'patches/uscsandbox-swizzle.patch'],
        tmp_path,
        names,
    )
    clock_text = staged[0].read_text(encoding='utf-8')
    assert 'namespace DemoCompat' in clock_text
    assert 'DemoClockSetArm' in clock_text
    assert '-demo-cpu-mhz' in clock_text
    assert 'VITAKIT_CLOCK_NO_HOLD' in clock_text  # kit switches are never renamed
    assert 'PowerWatch.Epoch' in clock_text
    assert 'PowerWatch.Wall()' in clock_text
    power_text = staged[1].read_text(encoding='utf-8')
    assert 'DEMO_POWER watching' in power_text
    assert '-demo-clock-settle' in power_text
    assert 'sceRtcGetCurrentTick' in power_text
    assert 'Name = "DemoPower"' in power_text
    assert 'GameObject("DemoPowerWatch")' in power_text
    assert 'public static int Epoch' in power_text
    assert '[MethodImpl(MethodImplOptions.NoInlining)]' in power_text
    trophy_text = staged[2].read_text(encoding='utf-8')
    assert 'namespace DemoCompat' in trophy_text
    assert '[DllImport("DemoTrophy")]' in trophy_text
    assert 'DemoTrophyInit' in trophy_text
    assert '-demo-trophies' in trophy_text
    assert 'DEMO_TROPHY ' in trophy_text
    assert staged[3].read_bytes() == assets.path('patches/uscsandbox-swizzle.patch').read_bytes()


def test_render_tight_flag_and_single_pass():
    """assets.render() does not over-match hyphenated/quoted 'kit' and does not re-match substituted values."""
    names = assets.Names('Demo', 'Recovered.Demo')
    # Untouched strings that previously over-matched:
    for literal in ('"vita-port-kit"', 'vita-port-kit-tools', '"kit"', 'the kit', 'VITAKIT_FOO'):
        assert assets.render(literal, names) == literal
    # Real placeholders still match:
    assert assets.render('-kit-heartbeat "-kit-shot" -kitScenes ".kit-previous"', names) == (
        '-demo-heartbeat "-demo-shot" -demoScenes ".demo-previous"'
    )
    assert assets.render('"ux0:data/kit" ux0:data/kit/args.txt kit_helper', names) == (
        '"ux0:data/demo" ux0:data/demo/args.txt demo_helper'
    )
    # Single-pass: placeholders inside a substituted game_assembly are never re-matched.
    tricky = assets.Names('Demo', 'Recovered.KitKat')
    assert assets.render('Recovered.KitGame KitCompat', tricky) == 'Recovered.KitKat DemoCompat'
    tricky_env = assets.Names('Demo', 'KIT_Game.kit-v1')
    assert assets.render('Recovered.KitGame KIT_VITA -kit-log', tricky_env) == 'KIT_Game.kit-v1 DEMO_VITA -demo-log'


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
            Guard("Trophies", Trophies.Install);
            if (PowerWatch.Hold || PowerWatch.Settle < 0 || PowerWatch.Epoch < 0) PowerWatch.Resumed();
            if (Clock.Describe() != null) Trophies.Unlock("ACH_DEMO");
            Trophies.UnlockId(1);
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


def test_powerwatch_rtc_is_isolated_from_windows():
    """sceRtcGetCurrentTick is only called inside a NoInlining helper behind a Vita platform guard."""
    text = assets.path('compat/PowerWatch.cs').read_text(encoding='utf-8')
    assert '[DllImport("__Internal")] static extern int sceRtcGetCurrentTick(out ulong tick);' in text
    assert text.count('sceRtcGetCurrentTick(') == 2  # declaration + Rtc() body only
    assert '[MethodImpl(MethodImplOptions.NoInlining)]\n        static long Rtc()' in text
    assert 'if (onVita && !noRtc)' in text
    assert 'if (!KitFlags.Vita || started) return;' in text


@needs_tools
def test_downgrade_build_zero_hex_bytes_matches_unity_validator(tmp_path):
    """DowngradeBuild.ZeroHexBytes(160 / 128) renders comma-separated 0x00 strings that pass Unity's own
    VitaSDKTools.ValidateNPHexArray (when the PSP2 playback engine DLL is present) as well as the exact byte format."""
    import subprocess

    unity = compiling.unity_data()
    psp2_ext = unity / 'PlaybackEngines' / 'PSP2Player' / 'UnityEditor.PSP2.Extensions.dll'
    editor_refs = compiling.unity_editor_references(unity)
    driver = tmp_path / 'CheckHex.cs'
    driver.write_text(
        """
using System;
using System.Reflection;

class CheckHex
{
    static int Main(string[] args)
    {
        string sig = DowngradeBuild.ZeroHexBytes(160);
        string pass = DowngradeBuild.ZeroHexBytes(128);
        if (sig.Split(',').Length != 160 || pass.Split(',').Length != 128) return 2;
        foreach (string s in sig.Split(','))
            if (s.Trim() != "0x00") return 3;
        foreach (string s in pass.Split(','))
            if (s.Trim() != "0x00") return 4;
        if (args.Length > 0 && System.IO.File.Exists(args[0]))
        {
            Assembly asm = Assembly.LoadFrom(args[0]);
            Type tools = asm.GetType("UnityEditor.PSP2.VitaSDKTools", true);
            MethodInfo validate = tools.GetMethod(
                "ValidateNPHexArray",
                BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static);
            if (!(bool)validate.Invoke(null, new object[] { sig, 160 })) return 5;
            if (!(bool)validate.Invoke(null, new object[] { pass, 128 })) return 6;
            if ((bool)validate.Invoke(null, new object[] { "", 160 })) return 7;
        }
        Console.WriteLine("OK sig=" + sig.Split(',').Length + " pass=" + pass.Split(',').Length);
        return 0;
    }
}
""",
        encoding='utf-8',
    )
    exe = tmp_path / 'CheckHex.exe'
    compiling.run_csc(
        [
            '/target:exe',
            *(f'/r:{r}' for r in editor_refs),
            assets.path('unity/DowngradeBuild.cs'),
            assets.path('unity/BuildUtil.cs'),
            driver,
        ],
        exe,
    )
    cmd = [str(exe), str(psp2_ext)] if psp2_ext.is_file() else [str(exe)]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    assert 'OK sig=160 pass=128' in res.stdout


@pytest.mark.skipif(not compiling.csc(), reason='no .NET Framework csc.exe')
def test_trophies_buffers_pre_install_keys_and_clears_on_disable(tmp_path):
    """Trophies.Unlock(key) called before LoadMap buffers keys and replays them once the map loads;
    disabling with -kit-trophies off calls Disable(...) so buffered keys and queued ids are discarded;
    ErrorPlatinumCannotUnlock (0x80551610) marks ID 0 so it is attempted and logged only once."""
    import subprocess

    harness = tmp_path / 'TrophiesHarness.cs'
    harness.write_text(
        """
using System;
using System.Collections.Generic;
using System.Reflection;

namespace UnityEngine
{
    public enum RuntimePlatform { WindowsPlayer, PSP2 }
    [Flags] public enum HideFlags { None = 0, HideAndDontSave = 61 }
    public class Object { public static void DontDestroyOnLoad(Object o) {} public static void Destroy(Object o) {} }
    public class Component : Object { public GameObject gameObject; }
    public class Behaviour : Component {}
    public class MonoBehaviour : Behaviour {}
    public class GameObject : Object
    {
        public HideFlags hideFlags;
        public GameObject(string name) {}
        public T AddComponent<T>() where T : Component, new() { return new T { gameObject = this }; }
    }
    public static class Application
    {
        public static RuntimePlatform platform = RuntimePlatform.PSP2;
        public static event Action quitting;
        public static void ClearQuitting() { quitting = null; }
    }
    public static class Debug
    {
        public static readonly List<string> Logs = new List<string>();
        public static void Log(object msg) { Logs.Add(msg == null ? "" : msg.ToString()); }
    }
}

namespace KitCompat
{
    static class ProbeFiles { public static string[] Args = new string[0]; }
    static class PowerWatch { public static bool Hold = false; }
    static class KitFlags
    {
        public static bool On(string[] args, string flag)
        {
            for (int i = 0; i + 1 < args.Length; i++)
                if (args[i] == flag) return args[i + 1] != "off";
            return true;
        }
    }

    static class Harness
    {
        static FieldInfo Field(string name)
        {
            return typeof(Trophies).GetField(name, BindingFlags.Static | BindingFlags.NonPublic);
        }

        static int Main(string[] args)
        {
            string mode = args[0];
            var queue = (Queue<int>)Field("queue").GetValue(null);
            var pendingKeys = (List<string>)Field("pendingKeys").GetValue(null);
            var queuedMask = (uint[])Field("queuedMask").GetValue(null);

            if (mode == "replay")
            {
                Trophies.Unlock("ACH_EARLY_1");
                Trophies.Unlock("ACH_EARLY_1");
                Trophies.Unlock("ACH_UNKNOWN");
                Trophies.Unlock("ACH_EARLY_2");
                if (queue.Count != 0) return 10;
                if (pendingKeys.Count != 3) return 11;
                bool ok = Trophies.LoadMapLines(
                    new[] { "np_comm_id\\tDEMO00001_00", "1\\tACH_EARLY_1", "2\\tACH_EARLY_2" }, "test");
                if (!ok) return 12;
                if (pendingKeys.Count != 0) return 13;
                int[] ids = queue.ToArray();
                if (ids.Length != 2 || ids[0] != 1 || ids[1] != 2) return 14;
                if (!UnityEngine.Debug.Logs.Contains("KIT_TROPHY unknown achievement key: ACH_UNKNOWN")) return 15;
                return 0;
            }
            if (mode == "disable")
            {
                Trophies.Unlock("ACH_EARLY_1");
                Trophies.UnlockId(3);
                if (pendingKeys.Count != 1 || queue.Count != 1) return 20;
                ProbeFiles.Args = new[] { "-kit-trophies", "off" };
                Trophies.Install();
                if (pendingKeys.Count != 0 || queue.Count != 0) return 21;
                foreach (uint word in queuedMask) if (word != 0) return 22;
                if (!UnityEngine.Debug.Logs.Contains("KIT_TROPHY disabled: -kit-trophies off")) return 23;
                Trophies.Unlock("ACH_AFTER");
                Trophies.UnlockId(4);
                if (pendingKeys.Count != 0 || queue.Count != 0) return 24;
                return 0;
            }
            if (mode == "platinum")
            {
                const int ErrorPlatinumCannotUnlock = unchecked((int)0x80551610);
                Trophies.UnlockId(0);
                if (queue.Count != 1 || queue.Dequeue() != 0) return 30;
                if (!Trophies.ApplyUnlockResult(0, ErrorPlatinumCannotUnlock)) return 31;
                if (UnityEngine.Debug.Logs.Count != 1 ||
                    UnityEngine.Debug.Logs[0] != "KIT_TROPHY #000 is platinum (unlocked automatically)") return 32;
                Trophies.UnlockId(0);
                Trophies.UnlockId(0);
                if (queue.Count != 0) return 33;
                if (UnityEngine.Debug.Logs.Count != 1) return 34;
                Trophies.UnlockId(1);
                if (queue.Count != 1 || queue.Dequeue() != 1) return 35;
                return 0;
            }
            return 99;
        }
    }
}
""",
        encoding='utf-8',
    )
    exe = tmp_path / 'TrophiesHarness.exe'
    compiling.run_csc(['/target:exe', assets.path('compat/Trophies.cs'), harness], exe)
    for mode in ('replay', 'disable', 'platinum'):
        res = subprocess.run([str(exe), mode], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f'mode={mode} rc={res.returncode}\n{res.stdout}{res.stderr}'


@needs_tools
def test_docs_trophies_rewriter_example_compiles(tmp_path):
    """Extract the RouteAchievements rewriter example straight from docs/trophies.md and compile it
    inside a synthetic port's DowngradeAssemblies so the documentation example cannot rot."""
    import textwrap
    from pathlib import Path

    doc = (Path(__file__).resolve().parents[2] / 'docs' / 'trophies.md').read_text(encoding='utf-8')
    blocks = re.findall(r'```csharp\r?\n(.*?)\r?\n[ \t]*```', doc, flags=re.DOTALL)
    matches = [textwrap.dedent(b) for b in blocks if 'RouteAchievements' in b]
    assert len(matches) == 1, 'Expected one RouteAchievements csharp block in docs/trophies.md'
    snippet = matches[0]

    names = assets.Names('Demo', 'Recovered.Demo')
    rewriter_staged = assets.stage(['DowngradeAssemblies.cs', *assets.files('rewriter/*.cs')], tmp_path / 'rw', names)
    rewriter_rem = tmp_path / 'PortTrophiesRewriter.cs'
    rewriter_rem.write_text(
        'using System.Collections.Generic;\n'
        'using System.Linq;\n'
        'using Mono.Cecil;\n'
        'using Mono.Cecil.Cil;\n\n'
        'partial class DowngradeAssemblies\n'
        '{\n'
        '    static partial void PortPasses(List<Pass> passes)\n'
        '    {\n'
        '        passes.Add(new Pass("Trophies", Scope.Game, RouteAchievements));\n'
        '    }\n\n' + textwrap.indent(snippet, '    ') + '\n}\n',
        encoding='utf-8',
    )
    compiling.run_csc(
        ['/target:exe', f'/r:{compiling.cecil()}', *rewriter_staged, rewriter_rem],
        tmp_path / 'DemoDowngradeAssemblies.exe',
    )


def test_missing_nested_types_are_deferred():
    """Missing nested types go through RecordMissingType/ReportMissingTypes just like top-level ones, so an unused
    TypeRef left over after a pass removed its callers is not reported as UNRESOLVED."""
    text = assets.path('DowngradeAssemblies.cs').read_text(encoding='utf-8')
    assert 'if (target.ContainsKey(type.DeclaringType.FullName))' in text
    block = text.split('if (target.ContainsKey(type.DeclaringType.FullName))', 1)[1].split('}', 1)[0]
    assert 'RecordMissingType(module.Name, type.FullName)' in block
    assert 'problems.Add' not in block
