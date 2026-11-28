"""Shared test helpers.

Test data is generated during the test run: plain files are created directly,
images are generated with ImageMagick and given EXIF metadata with exiv2.
Tests that need those tools are marked 'tools' and skipped when the tools are
not installed (run only the other tests with: uv run pytest -m "not tools").
"""

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_DIR = Path(__file__).resolve().parent.parent


def load_script(file_name: str) -> ModuleType:
    """Import a script; its hyphenated file name prevents a plain 'import'"""
    path = REPO_DIR / file_name
    module_name = path.stem.replace("-", "_")
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def requires_tools(*tools: str) -> pytest.MarkDecorator:
    missing = [t for t in tools if shutil.which(t) is None]
    return pytest.mark.skipif(
        bool(missing), reason=f"not installed: {', '.join(missing)}"
    )


def make_image(path: Path, width: int, height: int, color: str = "black") -> Path:
    """Solid colour image; the format follows the file extension"""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["magick", "-size", f"{width}x{height}", f"xc:{color}", "-depth", "8"]
        + (["-compress", "lzw"] if path.suffix.lower() in (".tif", ".tiff") else [])
        + [str(path)],
        check=True,
    )
    return path


def set_exif(path: Path, tags: dict[str, str]) -> Path:
    """Set Ascii EXIF tags, e.g. {"Exif.Photo.DateTimeOriginal": "..."}"""
    commands = [arg for k, v in tags.items() for arg in ("-M", f"set {k} Ascii {v}")]
    subprocess.run(["exiv2", *commands, str(path)], check=True)
    return path


def read_exif(path: Path, key: str) -> str | None:
    """Value of one EXIF tag, or None if the file does not have it"""
    process = subprocess.run(
        ["exiv2", "-Pv", "-K", key, str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    value = process.stdout.strip()
    return value or None


def image_size(path: Path) -> tuple[int, int]:
    output = subprocess.run(
        ["magick", "identify", "-format", "%w %h", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    width, height = output.split()
    return int(width), int(height)


def grey_levels(path: Path, row: int, count: int) -> list[int]:
    """Grey levels (0-255) of the first 'count' pixels of a row, left to right"""
    command = [
        "magick", str(path),
        "-crop", f"{count}x1+0+{row}", "+repage",
        "-colorspace", "gray", "-depth", "8", "-compress", "none", "pgm:-",
    ]  # fmt: skip
    output = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # plain PGM: "P2", width and height, maximum value, then pixel values
    return [int(v) for v in output.split()[4:]]


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty project directory, made the current directory"""
    project = tmp_path / "2024-05-01 Test project"
    (project / "0_RAW").mkdir(parents=True)
    (project / "1_EDIT").mkdir()
    monkeypatch.chdir(project)
    return project
