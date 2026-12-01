"""Every module of the builder imports under a port with no game files (nothing runs at import that needs them)."""

import importlib
import pkgutil

import pytest

import vitakit.builder

MODULES = sorted(m.name for m in pkgutil.iter_modules(vitakit.builder.__path__))


@pytest.mark.parametrize('name', MODULES)
def test_imports(name):
    importlib.import_module(f'vitakit.builder.{name}')


def test_entry_points_have_main():
    for name in ('make', 'build', 'package', 'il2cpp', 'windows', 'check_audio', 'check_textures'):
        module = importlib.import_module(f'vitakit.builder.{name}')
        assert callable(module.main), name


def test_non_python_files_ship_in_the_package():
    folder = vitakit.builder.__path__[0]
    from pathlib import Path

    for rel in ('typemodel/Program.cs', 'typemodel/Gen.csproj', 'texture_reference/TexRefBuild.cs'):
        assert (Path(folder) / rel).is_file(), rel
