"""PS Vita LiveArea artwork, composed from the game's Steam store art.

    uv run -m vitakit.downgrade.livearea [--force]

The images come from Steam's public CDN (no Steam client, no game launch), downloaded once into work/livearea/store/
and read from there afterwards. Writes to work/livearea/ (the pipeline's vita_app_files puts them into the VPK):

  icon0.png     128x128   the bubble
  bg0.png       840x500   LiveArea background
  gate.png      280x158   LiveArea start gate
  pic0.png      960x544   shown while the app starts

The LiveArea images and pic0 are 8-bit indexed: the installer rejects a truecolor pic0 (promote error 0x8010113D),
and icon0 must not have an alpha channel. The outputs are remade when the cached
sources, the composition or this module change.

What goes into each image is the port's, in one of two ways:
- port.toml's [livearea] table, for a composition of crops:

    [livearea.sources]                 # cached name = [file under the app's CDN folder, SHA-256 the crops are for]
    "capsule.jpg" = ["capsule_616x353.jpg", "072f..."]
    [livearea.images]                  # output = {source, crop = [left, top, right, bottom], logo = width ratio}
    "icon0.png" = { source = "library.jpg", crop = [225, 240, 355, 370] }
    "gate.png" = { source = "logo_2x.png", logo = 0.92 }     # the logo alone, on transparency

- [livearea] module = "livearea": the port's tools/downgrade/livearea.py, whose SOURCES ({name: (URL, SHA-256)}) and
  compose(sources) -> {output: PIL image} are used instead. Its
  inputs() -> [Path], if it has one, names any extra files compose reads, which the stamp covers too.
"""

import argparse
import hashlib
import importlib
import importlib.util
import json
import sys
import urllib.request
from pathlib import Path

from vitakit import port
from vitakit.common import USER_AGENT, log

FILES = ['icon0.png', 'bg0.png', 'gate.png', 'pic0.png']
SIZES = {'icon0.png': (128, 128), 'bg0.png': (840, 500), 'gate.png': (280, 158), 'pic0.png': (960, 544)}
PALETTE_COLORS = 256  # 8-bit indexed
GATE_LOGO_WIDTH = 0.92  # of the gate's width, for a logo gate


def out_folder():
    return port.current().work / 'livearea'


def cdn():
    return f'https://cdn.akamai.steamstatic.com/steam/apps/{port.current().game.steam_app_id}/'


def fetch(sources: dict):
    """The cached store images ({name: (URL, SHA-256 the composition was made for)}), downloading the missing ones. A
    changed file is only reported: Valve can replace store art at the same URL."""
    store = out_folder() / 'store'
    store.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name, (url, digest) in sources.items():
        path = store / name
        if not path.exists():
            log(f'Downloading {url}')
            request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    data = response.read()
            except OSError as error:
                raise RuntimeError(f'cannot download {url} ({error}); the LiveArea art needs it once') from error
            part = path.with_name(path.name + '.part')
            part.write_bytes(data)
            part.replace(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            log(f'warning: {path.name} differs from the store image the crops were made for; check {store.parent}')
        paths[name] = path
    return paths


def cover(image, size, box=None):
    """image (or its box) scaled to fill size, centred, the overflow cut off."""
    from PIL import Image

    if box:
        image = image.crop(tuple(box))
    width, height = size
    scale = max(width / image.width, height / image.height)
    scaled = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
    left, top = (scaled.width - width) // 2, (scaled.height - height) // 2
    return scaled.crop((left, top, left + width, top + height))


def logo_gate(logo, size, width_ratio=GATE_LOGO_WIDTH):
    """The logo (cut to what isn't transparent) centred on a transparent image of size, 8-bit indexed with its
    transparent pixels as one palette entry (tRNS)."""
    from PIL import Image

    logo = logo.crop(logo.getbbox())
    width = round(size[0] * width_ratio)
    logo = logo.resize((width, round(logo.height * width / logo.width)), Image.LANCZOS)
    out = Image.new('RGBA', size, (0, 0, 0, 0))
    out.alpha_composite(logo, ((size[0] - logo.width) // 2, (size[1] - logo.height) // 2))
    # Edges blended against black, then cut at half coverage: an indexed image has one transparent entry.
    rgb = Image.new('RGB', size, (0, 0, 0))
    rgb.paste(out, mask=out.getchannel('A'))
    image = rgb.quantize(PALETTE_COLORS - 1, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    clear = PALETTE_COLORS - 1
    palette = [*image.getpalette()[: 3 * clear], 0, 0, 0]
    alpha = out.getchannel('A').point(lambda a: 255 if a >= 128 else 0)
    image.paste(clear, mask=alpha.point(lambda a: 255 - a))
    image.putpalette(palette)
    image.info['transparency'] = clear
    return image


def indexed(image):
    from PIL import Image

    return image.convert('RGB').quantize(PALETTE_COLORS, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)


def table():
    return port.current().section('livearea')


def custom():
    """The port's own livearea module ([livearea] module), or None."""
    name = table().get('module')
    if not name:
        return None
    here = (port.current().tools / 'downgrade').resolve()
    existing = sys.modules.get(name)
    mod_file = here / f'{name}.py'
    if existing is not None:
        existing_file = getattr(existing, '__file__', None)
        if existing_file and Path(existing_file).resolve().is_relative_to(here):
            return existing
        if mod_file.is_file():
            spec = importlib.util.spec_from_file_location(name, mod_file)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
    here_str = str(here)
    if here_str not in sys.path:
        sys.path.insert(0, here_str)
    return importlib.import_module(name)


def sources():
    """{cached name: (URL, SHA-256)}: the port module's SOURCES, or port.toml's [livearea.sources] under the CDN."""
    if module := custom():
        return module.SOURCES
    return {name: (cdn() + file, digest) for name, (file, digest) in table().get('sources', {}).items()}


def compose(paths):
    """{output name: image}: the port module's compose(paths), or port.toml's [livearea.images]."""
    if module := custom():
        return module.compose(paths)
    from PIL import Image

    images = table().get('images', {})
    missing = [name for name in FILES if name not in images]
    if missing:
        sys.exit(f'{port.current().root / port.FILE}: [livearea.images] lacks {", ".join(missing)}')
    composed = {}
    for name, spec in images.items():
        size = SIZES.get(name) or tuple(spec['size'])
        if 'logo' in spec:
            logo = Image.open(paths[spec['source']]).convert('RGBA')
            composed[name] = logo_gate(logo, size, spec['logo'])
        else:
            image = Image.open(paths[spec['source']]).convert('RGB')
            composed[name] = indexed(cover(image, size, spec.get('crop')))
    return composed


def stamp(paths):
    """What the images are made from: this module, the port's module or table, the sources, and the other files the
    port's module reads (its inputs(), when it has one)."""
    digest = hashlib.sha256(Path(__file__).read_bytes())
    inputs = []
    if module := custom():
        digest.update(Path(module.__file__).read_bytes())
        inputs = list(module.inputs()) if hasattr(module, 'inputs') else []
    else:
        digest.update(json.dumps(table(), sort_keys=True).encode())
    for path in [*paths.values(), *inputs]:
        digest.update(path.read_bytes())
    return digest.hexdigest()


def generate(force=False):
    """The artwork folder, made if missing or out of date."""
    out = out_folder()
    paths = fetch(sources())
    marker = out / 'stamp.txt'
    current = stamp(paths)
    expected = getattr(custom(), 'FILES', FILES)
    if not force and marker.exists() and marker.read_text() == current and all((out / f).exists() for f in expected):
        return out
    out.mkdir(parents=True, exist_ok=True)
    for name, image in compose(paths).items():
        image.save(out / name, optimize=True)
    marker.write_text(current)
    log(f'LiveArea art in {out}')
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--force', action='store_true')
    generate(parser.parse_args(argv).force)


if __name__ == '__main__':
    main()
