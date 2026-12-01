"""The generic asset rules: what every port's rules did the same way, with the game's choices as arguments.

- project: the project's settings (settings_overlay, product_guid), link.xml, native plugins, texture compression.
- shaders: USCSandbox and the fixes its decompiled shaders need for psp2cgc and 2018.2 (shader_overlay).
- sprites: sprite sheets in the game's order with the game's meshes (sprite_overlay).

A rule reads the files the rules before it changed through current_bytes and current_text. The port lists its rules,
these and its own, in its Pipeline subclass's asset_rules() (docs/downgrade.md).
"""

from pathlib import Path


def current_bytes(exported: Path, overlay: dict, relative: Path):
    """A file as the rules before left it: its overlay entry, else the export's file. An overlay entry is the file's
    bytes, or the Path of a file to copy; every rule reads entries through this, or current_text, so it takes either."""
    content = overlay.get(relative)
    if content is None:
        return (exported / relative).read_bytes()
    return content.read_bytes() if isinstance(content, Path) else content


def current_text(exported: Path, overlay: dict, relative: Path):
    return current_bytes(exported, overlay, relative).decode('utf-8')
