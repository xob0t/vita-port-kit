"""The kit's non-Python files (src/vitakit/assets): the C# the pipeline compiles, the decompiler's patches, the native
helpers' sources and the scripts the ports run.

    from vitakit import assets
    assets.path('rewriter/Patches.cs')        # the file as the kit ships it
    assets.render(text, names)                # its text for one port
    assets.stage(['compat/Diag.cs'], folder, names)   # rendered copies, for csc or the Unity project

The C#, C and PowerShell files are written for no game in particular. Each port names its compat assembly, its
flags, its log tags and its native plugin after itself (ExampleCompat, ExampleFlags, -example-heartbeat, EXAMPLE_PROF,
ExampleClock, ux0:data/example), and its tools and logs depend on those names, so the kit's files use placeholders that
render replaces with the port's names:

    Kit<Upper>...      -> <prefix><Upper>...      KitCompat, KitFlags, KitClockGetArm -> ExampleCompat, ...
    kit<Upper|-|/|"|_> -> <flag>...               -kit-heartbeat, -kitScenes, ux0:data/kit -> -example-heartbeat, ...
    KIT_...            -> <env>_...               KIT_PROF, #if KIT_VITA -> EXAMPLE_PROF, EXAMPLE_VITA
    Recovered.KitGame  -> <game_assembly>         the game's renamed Assembly-CSharp (Recovered.Example)

A placeholder only counts at the start of a word, so VITAKIT_<FEATURE>, the kit's own compile-time switches, stay as
they are. The files compile as written (namespace KitCompat), which is how tests/assets checks them without a port.

A port gives its names in port.toml:

    [assets]
    prefix = "Example"                # flag and env default to its lower and upper case
    game_assembly = "Recovered.Example"

docs/assets.md lists the files, the switches and the partial hooks.
"""

import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).with_name('assets')

# The compile units (docs/assets.md). The compat library has no fixed list: each port picks the kit's compat files it
# uses, in its own compile order.
# The assembly rewriter (csc against Mono.Cecil 0.10.0-beta6), DowngradeAssemblies.exe: these, then the port's own
# rewriter files. DowngradeAssemblies.cs, Redirect.cs and Stack.cs are the core; Runtime.cs and Patches.cs hold passes
# that run only when the port lists them (PortPasses).
REWRITER = [
    'DowngradeAssemblies.cs',
    'rewriter/Redirect.cs',
    'rewriter/Runtime.cs',
    'rewriter/Patches.cs',
    'rewriter/Stack.cs',
]
# One-file tools, each compiled on its own (csc, with Mono.Cecil where it says /r).
TOOLS = {
    'StubAssembly.cs': ['Mono.Cecil'],
    'SerializedLayout.cs': ['Mono.Cecil'],
    'LoadCheck.cs': [],
}
# The editor scripts the pipeline copies into the Unity project, in Assets/Editor/Downgrade/Kit (the port's own
# files, among them the other halves of these partial classes, keep Assets/Editor/Downgrade).
UNITY = ['unity/BuildUtil.cs', 'unity/DowngradeBuild.cs']
# The decompiler's (USCSandbox's) patches, in the order they apply ([downgrade] uscsandbox_patches can pick a subset).
USCSANDBOX_PATCHES = ['patches/uscsandbox-swizzle.patch', 'patches/uscsandbox-staterefs.patch',
                      'patches/uscsandbox-tiers.patch']  # fmt: skip

# Placeholders, matched in a single pass only at the start of a word (see the module's doc).
# The kit-flag branch matches either a path segment (/kit/ or /kit") or a standalone flag/identifier prefix
# (-kit-..., -kitScenes, .kit-..., kit_...) without matching hyphenated words like "vita-port-kit" or quoted '"kit"'.
_START = r'(?<![A-Za-z0-9_])'
_PLACEHOLDER = re.compile(
    rf'(?P<game_assembly>{_START}Recovered\.KitGame(?![A-Za-z0-9_]))'
    rf'|(?P<prefix>{_START}Kit(?=[A-Z]))'
    rf'|(?P<flag>(?:(?<=/)kit(?=[/"])|{_START}(?<![A-Za-z0-9_]-)kit(?=[A-Z_-])))'
    rf'|(?P<env>{_START}KIT(?=_))'
)
# The files render rewrites; others (the patches) are copied as they are.
TEXT_SUFFIXES = {'.cs', '.c', '.h', '.ps1', '.sh', '.js', '.in'}


@dataclass(frozen=True)
class Names:
    """A port's names for the placeholders."""

    prefix: str  # Example: ExampleCompat (namespace and assembly), ExampleFlags, ExampleClock
    game_assembly: str  # Recovered.Example: what the rewriter renames Assembly-CSharp to
    flag: str = ''  # example: -example-<flag>, ux0:data/example (default: prefix in lower case)
    env: str = ''  # EXAMPLE: EXAMPLE_PROF, EXAMPLE_VITA (default: prefix in upper case)

    def __post_init__(self):
        if not re.fullmatch(r'[A-Z][A-Za-z0-9]*', self.prefix):
            raise ValueError(f'prefix {self.prefix!r}: a C# identifier starting with a capital, e.g. "Example"')
        if not self.flag:
            object.__setattr__(self, 'flag', self.prefix.lower())
        if not self.env:
            object.__setattr__(self, 'env', self.prefix.upper())

    @property
    def compat(self):
        """The compat assembly's name and namespace, e.g. ExampleCompat."""
        return f'{self.prefix}Compat'

    @property
    def vita_define(self):
        """The define the compat library is compiled with for the PS Vita's player, e.g. EXAMPLE_VITA."""
        return f'{self.env}_VITA'

    @classmethod
    def of(cls, port):
        """The names in a port's port.toml ([assets] prefix, game_assembly, flag, env)."""
        table = port.extra.get('assets')
        if not table or 'prefix' not in table or 'game_assembly' not in table:
            raise KeyError(f'{port.root / "port.toml"}: [assets] needs prefix and game_assembly (see vitakit.assets)')
        return cls(**table)


# The kit's own names: rendering with them changes nothing.
KIT = Names('Kit', 'Recovered.KitGame', 'kit', 'KIT')


def path(relative):
    """The kit's copy of a file, by its path below src/vitakit/assets (e.g. 'rewriter/Patches.cs')."""
    file = ROOT / relative
    if not file.is_file():
        raise FileNotFoundError(f'vitakit has no asset {relative} (in {ROOT})')
    return file


def render(text, names):
    """The text with the placeholders replaced by a port's names, in a single pass."""
    replacements = {
        'game_assembly': names.game_assembly,
        'prefix': names.prefix,
        'flag': names.flag,
        'env': names.env,
    }
    return _PLACEHOLDER.sub(lambda m: replacements[m.lastgroup], text)


def read(relative, names=None):
    """A text asset's contents, rendered for names when given."""
    text = path(relative).read_text(encoding='utf-8')
    return render(text, names) if names else text


def rendered(relative, names):
    """A file's bytes for a port: a text file (TEXT_SUFFIXES) with the placeholders replaced, others as they are."""
    source = path(relative)
    data = source.read_bytes()
    return render(data.decode('utf-8'), names).encode('utf-8') if source.suffix in TEXT_SUFFIXES else data


def stage(relatives, folder, names):
    """Rendered copies of the assets in folder, at their relative paths; a file whose contents are already the same is
    left alone (its time stamp too). Returns the copies' paths, in order."""
    folder = Path(folder)
    staged = []
    for relative in relatives:
        data = rendered(relative, names)
        target = folder / relative
        if not target.is_file() or target.read_bytes() != data:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        staged.append(target)
    return staged


def files(pattern='**/*'):
    """The kit's assets matching a glob, as paths relative to ROOT (forward slashes), sorted."""
    found = (p.relative_to(ROOT).as_posix() for p in ROOT.glob(pattern) if p.is_file())
    return sorted(p for p in found if '__pycache__' not in p)


def module(relative):
    """A Python file of the assets (native/clock/build.py) imported as a module, without writing bytecode into the
    package."""
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(f'vitakit_assets_{Path(relative).stem}', path(relative))
    loaded = importlib.util.module_from_spec(spec)
    written = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(loaded)
    finally:
        sys.dont_write_bytecode = written
    return loaded
