"""Shaders: AssetRipper exports placeholders; the game's shaders are decompiled from their DX11 programs (USCSandbox,
patched with patches/uscsandbox-*.patch) and rewritten by the rules here for psp2cgc and Unity 2018.2.
A port's asset_rules() calls shader_overlay with its own choices (bundles, undecompiled allowlist, fix/finish hooks).

The macros the rules write into the shaders are named after the port: <PREFIX>_TEX3D, <PREFIX>_DECLARED_<name>,
<PREFIX>_Z_0_FAR_FROM_CLIPSPACE (port.toml's env_prefix).

USCSandbox is built once per patch set into the shared home: <HOME>/uscsandbox-<commit>-<patches>.
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

from vitakit import port
from vitakit.assets import USCSANDBOX_PATCHES
from vitakit.common import (
    DOTNET,
    SHADER_NAME,
    USCSANDBOX_COMMIT,
    USCSANDBOX_SHA256,
    apply_patch,
    editor_data,
    game_data,
    github_source,
    log,
    run,
    uscsandbox_folder,
)
from vitakit.downgrade import progress

# Shaders the target has built in. Materials that use them reference the built-in copy (AssetRipper exports no file
# for them), so a decompile failure there is no loss: USCSandbox stops at the end of Standard's data.
BUILTIN_SHADERS = frozenset({'Standard', 'Skybox/Procedural'})
# The decompiler's patches (patches/uscsandbox-<name>.patch, vitakit.assets.USCSANDBOX_PATCHES), in the order they
# apply: the others are written against the code swizzle leaves. A port applies the ones port.toml's
# [downgrade] uscsandbox_patches names (e.g. ["swizzle"]), else all of them.
PATCHES = tuple(Path(p).stem.removeprefix('uscsandbox-') for p in USCSANDBOX_PATCHES)
SHADER_LISTING = re.compile(r'^  (.+) \(path id (-?\d+)\)$', re.MULTILINE)
BUNDLE_FILE = re.compile(r'^  (.+)$', re.MULTILINE)  # a bundle's serialized files; names can have spaces


def prefix():
    """The port's macro prefix (port.toml's env_prefix)."""
    return port.current().game.env_prefix


def port_patches():
    """The decompiler's patches this port applies, by name: [downgrade] uscsandbox_patches, else PATCHES."""
    return tuple(port.current().section('downgrade').get('uscsandbox_patches', PATCHES))


def patch_files(patches=None):
    """The patches' files, in order (pipeline.source: the port's patches/, else the kit's, as they are)."""
    from vitakit.downgrade.pipeline import source

    return [source(f'patches/uscsandbox-{name}.patch') for name in (port_patches() if patches is None else patches)]


def uscsandbox(patches=None):
    """Build the pinned USCSandbox DX11 shader decompiler with the patches (default: port_patches()), using the shared
    .NET 8 SDK."""
    files = patch_files(patches)
    here = port.current().tools / 'downgrade' / 'patches'
    unlisted = {p.name for p in here.glob('uscsandbox-*.patch')} - {p.name for p in files}
    if unlisted:
        sys.exit(f"patches missing from the shader rules' patches: {', '.join(sorted(unlisted))}")
    digest = hashlib.sha256(USCSANDBOX_COMMIT.encode() + b''.join(p.read_bytes() for p in files)).hexdigest()
    repo = uscsandbox_folder(digest)
    exe = repo / 'USCSandbox' / 'bin' / 'Release' / 'net8.0' / 'USCSandbox.exe'
    stamp = repo / '.patches'
    if exe.exists() and stamp.exists() and stamp.read_text() == digest:
        return exe
    dotnet = DOTNET / 'dotnet.exe'
    if not dotnet.exists() or not (DOTNET / 'sdk').exists():
        sys.exit(f'No .NET 8 SDK in {DOTNET}: run tools/setup.py')
    github_source('nesrak1/USCSandbox', USCSANDBOX_COMMIT, USCSANDBOX_SHA256, repo)
    for patch in files:
        apply_patch(patch, repo)
    # No build servers left running: they would hold the SDK's files.
    run(
        'Building USCSandbox',
        [dotnet, 'build', '-c', 'Release', '--disable-build-servers', repo / 'USCSandbox' / 'USCSandbox.csproj'],
    )
    stamp.write_text(digest)
    return exe


def decompile_shaders(game: Path, builtin=BUILTIN_SHADERS, undecompiled=frozenset(), patches=None, bundles=None):
    """Decompile every DX11 shader in the game's data files, one at a time, so a shader the decompiler cannot read
    stops only itself. Returns {shader name: ShaderLab source}. undecompiled: shaders that may fail (e.g.
    Hidden/PostProcessing/Uber); bundles: a glob below the game's data folder for AssetBundles to read too
    (e.g. 'StreamingAssets/*.assetbundle')."""
    exe = uscsandbox(patches)
    work = port.current().work / 'shaders'
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    shutil.copy2(exe.parents[4] / 'Files' / 'classdata.tpk', work)
    # USCSandbox.exe runs on the .NET 8 runtime of the shared SDK, which is not on PATH.
    env = {**os.environ, 'DOTNET_ROOT': str(DOTNET)}
    data = game_data(game)
    source_version = port.current().game.source_unity

    def listed(*source):
        result = subprocess.run(
            [str(exe), *map(str, source)], cwd=work, capture_output=True, text=True, env=env, check=False
        )
        return result.stdout

    # (bundle or 'null', assets file or its name in the bundle).
    sources = [('null', assets) for assets in sorted(data.glob('*.assets'))]
    for bundle in sorted(data.glob(bundles)) if bundles else []:
        sources += [(bundle, name) for name in BUNDLE_FILE.findall(listed(bundle))]
    jobs = []
    for bundle, assets in sources:
        jobs += [(bundle, assets, name, path_id) for name, path_id in SHADER_LISTING.findall(listed(bundle, assets))]
    failures = []
    for bundle, assets, name, path_id in progress.track(jobs, 'Decompiling shaders'):
        result = subprocess.run(
            [str(exe), str(bundle), str(assets), path_id, '--version', source_version],
            cwd=work,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if result.returncode != 0 and name not in builtin | set(undecompiled):
            message = [line for line in result.stderr.splitlines() + result.stdout.splitlines() if line.strip()]
            failure = message[0] if message else f'exit {result.returncode}'
            failures.append(f'{name} ({Path(str(assets)).name}): {failure}')
    shaders = {}
    for path in (work / 'out').rglob('*.shader'):
        text = path.read_text(encoding='utf-8')
        match = SHADER_NAME.match(text)
        if match:
            shaders[match.group(1)] = text
    if failures:
        sys.exit('USCSandbox failed on: ' + '; '.join(failures))
    log(f'Decompiled {len(shaders)} shaders')
    return shaders


# The types of a uniform's declaration (float, half4, int2x2, ...).
UNIFORM_TYPE = r'(?:float|half|fixed|int|uint|bool)\w*'


def for_each_program(text, function):
    """text with function's result in place of each CGPROGRAM line and body, given as a match: [1] the
    CGPROGRAM line, [2] the body up to its ENDCG."""
    return re.sub(r'(CGPROGRAM\n)(.*?)(?=ENDCG)', function, text, flags=re.DOTALL)


def builtin_uniforms(version):
    """Uniforms that the target editor declares in includes every CGPROGRAM gets."""
    includes = editor_data(version) / 'CGIncludes'
    declaration = re.compile(rf'^\s*(?:uniform\s+)?{UNIFORM_TYPE}\s+(\w+)\s*(?:\[[^\]]*\])?\s*;', re.MULTILINE)
    names = set()
    for name in ('HLSLSupport.cginc', 'UnityShaderVariables.cginc'):
        names.update(declaration.findall((includes / name).read_text(encoding='utf-8')))
    return names


# DX11 bytecode combines comparison masks (all bits set or clear) with bitwise
# and/or; the decompiler writes them as uint casts of the 0/1 floats it uses for
# masks. That truncates a value and-ed with a mask (an alpha becomes 0). The rule
# writes them as float arithmetic, with no integer casts or bitwise operations: and
# is a product (one operand is always a mask), or of two masks a maximum.
MASK_LOGIC = re.compile(r'uint([1-4])\(([^()]+)\) ([&|]) uint\1\(([^()]+)\)')


def mask_logic(text):
    return MASK_LOGIC.sub(lambda m: f'({m[2]}) * ({m[4]})' if m[3] == '&' else f'max({m[2]}, {m[4]})', text)


def strip_builtin_declarations(text, builtins):
    """The decompiler declares every uniform a program reads; drop those Unity already declares."""
    pattern = re.compile(rf'^[ \t]*{UNIFORM_TYPE}\s+(\w+)\s*(?:\[[^\]]*\])?\s*;[^\n]*\n', re.MULTILINE)
    return pattern.sub(lambda m: '' if m.group(1) in builtins else m.group(0), text)


CONDITION = re.compile(r'^\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b\s*(.*?)\s*(?://.*)?$')
CONDITIONAL_DECLARATION = re.compile(
    rf'^\s*(?:uniform\s+)?({UNIFORM_TYPE})\s+(\w+)\s*;|^\s*UNITY_DECLARE_TEX3D_FLOAT\((\w+)\)'
)


def conditional_uniforms(version):
    """{name: (condition, declaration)} for the uniforms the target's UnityShaderVariables.cginc
    declares only under a condition: the light probe proxy volume's, under
    UNITY_LIGHT_PROBE_PROXY_VOLUME, which is 0 on the PS Vita. The decompiler leaves Unity's own
    uniforms undeclared, so a program that reads one where the condition is false does not compile."""
    path = editor_data(version) / 'CGIncludes' / 'UnityShaderVariables.cginc'
    text = path.read_text(encoding='utf-8')
    # Only names declared once and never a macro: the others have a declaration or a #define in
    # every branch (_WorldSpaceLightPos0 is half4 or float4, _WorldSpaceCameraPos a stereo array).
    macros = set(re.findall(r'^\s*#\s*define\s+(\w+)', text, re.MULTILINE))
    declared = Counter()
    stack, found, guard = [], {}, True  # the first #ifndef is the include guard
    for line in text.splitlines():
        match = CONDITION.match(line)
        if match:
            kind, expression = match[1], match[2]
            if kind == 'ifndef' and guard:
                guard = False
                stack.append(None)
            elif kind in ('if', 'ifdef', 'ifndef'):
                opening = {'if': f'({expression})', 'ifdef': f'defined({expression})'}
                stack.append([opening.get(kind, f'!defined({expression})')])
            elif kind == 'elif':
                stack[-1].append(f'({expression})')
            elif kind == 'else':
                stack[-1].append('1')
            else:
                stack.pop()
            continue
        declaration = CONDITIONAL_DECLARATION.match(line)
        if declaration:
            declared[declaration[2] or declaration[3]] += 1
        levels = [level for level in stack if level is not None]
        if not declaration or not levels:
            continue
        parts = []
        for level in levels:
            *before, current = level
            parts += [f'!{c}' for c in before] + ([current] if current != '1' else [])
        condition = ' && '.join(parts) or '1'
        if declaration[3]:
            # Unity's own macro: a texture and a separate sampler on DX11, a sampler3D elsewhere.
            found[declaration[3]] = (condition, f'UNITY_DECLARE_TEX3D_FLOAT({declaration[3]});')
        else:
            found[declaration[2]] = (condition, f'{declaration[1]} {declaration[2]};')
    return {name: value for name, value in found.items() if declared[name] == 1 and name not in macros}


def declare_conditional_uniforms(text, conditional):
    """Declares, at the start of each CGPROGRAM that reads them, the conditional uniforms (see
    conditional_uniforms) where Unity's includes do not."""

    def program(match):
        body = match[2]
        used = [name for name in conditional if re.search(rf'\b{name}\b', body)]
        if not used:
            return match[0]
        lines = []
        for name in used:
            condition, declaration = conditional[name]
            lines += [f'#if !({condition})', declaration, '#endif']
        return match[1] + '\n'.join(lines) + '\n' + body

    return for_each_program(text, program)


GLOBAL_DECLARATION = re.compile(
    r'^\s*(?:uniform\s+)?(?:float|half|fixed|int|uint|bool|sampler)\w*\s+(\w+)\s*(?:\[[^\]]*\])?\s*;'
)


def guard_repeated_declarations(text):
    """The decompiler writes a program's vertex variants and then its fragment variants, each block
    with its own declarations, so one variant can compile two declarations of a uniform both stages
    read (SFBStandard's unity_WorldToLight). psp2cgc rejects that. Each global declaration of a name
    the program declares more than once gets a guard of its own, so only the first that the variant
    compiles counts (functions' locals are inside braces and stay as they are)."""

    def program(match):
        body = match[2].split('\n')
        globals_, depth = [], 0
        for index, line in enumerate(body):
            declaration = GLOBAL_DECLARATION.match(line) if depth == 0 else None
            if declaration:
                globals_.append((index, declaration[1]))
            depth += line.count('{') - line.count('}')
        repeated = {name for name in {n for _, n in globals_} if sum(n == name for _, n in globals_) > 1}
        for index, name in reversed(globals_):
            if name in repeated:
                guard = f'{prefix()}_DECLARED_{name}'
                body[index] = f'#ifndef {guard}\n#define {guard}\n{body[index]}\n#endif'
        return match[1] + '\n'.join(body)

    return for_each_program(text, program)


SAMPLER_3D = re.compile(r'^(\s*)(?:sampler3D\w*\s+(\w+)\s*;|UNITY_DECLARE_TEX3D\w*\((\w+)\);).*$', re.MULTILINE)
NO_3D_SAMPLERS = """#if defined(SHADER_API_PSP2)
#define {P}_TEX3D(s, c) float4(1, 1, 1, 1)
#define {P}_SAMPLE_TEX3D_SAMPLER(t, s, c) float4(0, 0, 0, 0)
#else
#define {P}_TEX3D(s, c) tex3D(s, c)
#define {P}_SAMPLE_TEX3D_SAMPLER(t, s, c) UNITY_SAMPLE_TEX3D_SAMPLER(t, s, c)
#endif"""


def no_3d_samplers_on_psp2(text):
    """psp2cgc has no 3D samplers: a program that declares or reads one does not compile, even where
    the read never runs. Two kinds of read: the light probe proxy volume (UNITY_SAMPLE_TEX3D_SAMPLER,
    behind a branch on unity_ProbeVolumeParams that is never taken where the volume is off, as it is
    on the PS Vita), read as zero there; and _DitherMaskLOD, the dither for semi-transparent shadows
    (Particles/Standard Surface's shadow caster; Unity's own shaders don't use it on the Vita), read as
    one, so those shadows are solid. Other platforms keep the reads."""

    p = prefix()

    def program(match):
        body = match[2]
        if 'tex3D(' not in body and 'UNITY_SAMPLE_TEX3D_SAMPLER(' not in body and 'sampler3D' not in body:
            return match[0]
        body = body.replace('UNITY_SAMPLE_TEX3D_SAMPLER(', f'{p}_SAMPLE_TEX3D_SAMPLER(')
        body = re.sub(r'\btex3D\(', f'{p}_TEX3D(', body)
        body = SAMPLER_3D.sub(lambda m: f'#if !defined(SHADER_API_PSP2)\n{m[0]}\n#endif', body)
        return match[1] + NO_3D_SAMPLERS.replace('{P}', p) + '\n' + body

    return for_each_program(text, program)


# Linear fog. The decompiler writes the fog keyword as a shader_feature, so a build keeps the FOG_LINEAR
# variant only where a material has the keyword on, which no material does: such a shader would draw
# with no fog on every platform (the game's own build has the variant). FOG_LINEAR is a global keyword that Unity sets
# from the scene's fog, so it becomes a multi_compile (the build still strips it where no scene uses linear
# fog). The fog coordinate came out as DX11 computes it from the clip-space z (reversed z: from near at
# the near plane to 0 at the far one): (1 - z / near) * far. On the PS Vita the clip-space z runs from
# -near to far as in OpenGL, where that is below 0 past about three times the near plane, so a restored
# variant would still draw no fog there. Each such line is rewritten to give UnityCG.cginc's
# UNITY_Z_0_FAR_FROM_CLIPSPACE (copied, as these programs don't include UnityCG.cginc), so the next three
# lines of the program, 1 - x, times far and max(x, 0), end at Unity's fog coordinate for the platform:
# the same value as before on Direct3D, the clip-space z on the PS Vita and OpenGL (as Unity's own shaders
# have it).
FOG_FEATURE = re.compile(r'^([ \t]*)#pragma shader_feature FOG_LINEAR[ \t]*$', re.MULTILINE)
FOG_COORDINATE = re.compile(r'^([ \t]*)(\w+\.[xyzw]) = ([\w.]+) / _ProjectionParams\.y;$')
FOG_DEPTH = """#ifndef {P}_Z_0_FAR_FROM_CLIPSPACE
#if defined(UNITY_REVERSED_Z) && UNITY_REVERSED_Z == 1
#define {P}_Z_0_FAR_FROM_CLIPSPACE(coord) max(((1.0 - (coord) / _ProjectionParams.y) * _ProjectionParams.z), 0)
#elif defined(UNITY_REVERSED_Z)
#define {P}_Z_0_FAR_FROM_CLIPSPACE(coord) max(-(coord), 0)
#else
#define {P}_Z_0_FAR_FROM_CLIPSPACE(coord) (coord)
#endif
#endif"""


def linear_fog(name, text):
    """Returns the text with linear fog as above, how many FOG_LINEAR pragmas and fog coordinates changed."""
    p = prefix()
    text, features = FOG_FEATURE.subn(r'\1#pragma multi_compile __ FOG_LINEAR', text)
    lines = text.split('\n')
    rewritten = 0
    for index, line in enumerate(lines):
        match = FOG_COORDINATE.match(line)
        if not match:
            continue
        indent, target, depth = match[1], match[2], match[3]
        # The decompiled sequence: x = z / near; y = 1.0 - x; y = y * far; y = max(y, 0.0); then y with
        # unity_FogParams. A z / near the rule doesn't know stops the conversion.
        after = '\n'.join(lines[index + 1 : index + 12])
        step = re.search(rf'^\s*(\w+\.[xyzw]) = 1\.0 - {re.escape(target)};$', after, re.MULTILINE)
        far = step and re.search(
            rf'^\s*{re.escape(step[1])} = {re.escape(step[1])} \* _ProjectionParams\.z;$', after, re.MULTILINE
        )
        if not far or 'unity_FogParams' not in after:
            sys.exit(
                f'{name}: the z / _ProjectionParams.y in line {index + 1} is not the fog sequence linear_fog knows'
            )
        lines[index] = f'{indent}{target} = 1.0 - {p}_Z_0_FAR_FROM_CLIPSPACE({depth}) * _ProjectionParams.w;'
        rewritten += 1
    text = '\n'.join(lines)
    if '/ _ProjectionParams.y' in text:
        sys.exit(f'{name}: a / _ProjectionParams.y that linear_fog did not rewrite')
    if rewritten and not features:
        sys.exit(f'{name}: fog coordinates without a FOG_LINEAR keyword')

    def program(match):
        if f'{p}_Z_0_FAR_FROM_CLIPSPACE(' not in match[2]:
            return match[0]
        return match[1] + FOG_DEPTH.replace('{P}', p) + '\n' + match[2]

    return for_each_program(text, program), features, rewritten


# dot() of a vector literal wider than the swizzle it is dotted with: the decompiler writes DX11's dp3 with a
# float4 literal, dot(float4(1.1644, -0.2133, -0.5329, 0.0), tmp2.xyz) (FMVTexture, the logo videos' YUV shader).
# Windows' HLSL compiler drops the extra component; the PS Vita's shader compiler stops on it ("incompatible
# argument list for call to 'dot'"). The literal keeps as many components as the swizzle has.
DOT_LITERAL = re.compile(r'dot\(float([234])\(([^()]*)\), ([\w.]+?)\.([xyzw]{1,4})\)')


def narrow_dot_literals(text):
    """(text, number of dot() literals narrowed)."""
    count = 0

    def narrow(match):
        nonlocal count
        width, values, operand, swizzle = int(match[1]), [v.strip() for v in match[2].split(',')], match[3], match[4]
        if len(values) != width or len(swizzle) >= width:
            return match[0]
        count += 1
        kept = ', '.join(values[: len(swizzle)])
        return (
            f'dot(float{len(swizzle)}({kept}), {operand}.{swizzle})'
            if len(swizzle) > 1
            else f'dot({kept}, {operand}.{swizzle})'
        )

    return DOT_LITERAL.sub(narrow, text), count


def shader_overlay(
    exported: Path,
    game: Path,
    version: str,
    builtin=BUILTIN_SHADERS,
    undecompiled=frozenset(),
    patches=None,
    bundles=None,
    fix=None,
    finish=None,
):
    """Replace AssetRipper's dummy shaders with decompiled source, keeping their .meta GUIDs. Shaders with the same
    name in several files get the same source. builtin, undecompiled, patches, bundles: decompile_shaders'. fix(name,
    text) -> (text, note) runs first on each decompiled shader, finish(name, text) -> text last (for port-specific
    decompiler workarounds or platform exclusions)."""
    decompiled = decompile_shaders(game, builtin, undecompiled, patches, bundles)
    builtins = builtin_uniforms(version)
    conditional = conditional_uniforms(version)
    overlay, missing, fog, dots, fixed = {}, [], {}, {}, {}
    for path in (exported / 'Assets').rglob('*.shader'):
        text = path.read_text(encoding='utf-8', errors='replace')
        match = SHADER_NAME.match(text)
        if not match or 'DummyShaderTextExporter' not in text:
            continue
        name = match.group(1)
        if name not in decompiled:
            if name not in undecompiled:
                missing.append(name)
            continue
        text = decompiled[name]
        if fix:
            text, note = fix(name, text)
            if note:
                fixed[name] = note
        text, features, rewritten = linear_fog(name, text)
        if features or rewritten:
            fog[name] = f'{name} ({features} programs, {rewritten} fog coordinates)'
        text = mask_logic(strip_builtin_declarations(text, builtins))
        text = declare_conditional_uniforms(guard_repeated_declarations(text), conditional)
        text, narrowed = narrow_dot_literals(text)
        if narrowed:
            dots[name] = narrowed
        if finish:
            text = finish(name, text)
        overlay[path.relative_to(exported)] = no_3d_samplers_on_psp2(text).encode()
    if missing:
        sys.exit(f'No decompiled source for the exported shaders {sorted(set(missing))}')
    log(f'Replaced {len(overlay)} dummy shaders')
    if fixed:
        log('Decompiler output fixed: ' + ', '.join(f'{name} ({fixed[name]})' for name in sorted(fixed)))
    log('Linear fog: ' + ', '.join(fog[name] for name in sorted(fog)))
    log('dot() literals narrowed: ' + ', '.join(f'{name} ({dots[name]})' for name in sorted(dots)))
    return overlay
