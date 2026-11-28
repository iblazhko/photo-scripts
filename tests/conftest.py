"""Shared test helpers.

Test data is generated during the test run: plain files are created directly,
images are generated with ImageMagick and given EXIF metadata with exiv2.
Tests that need those tools are marked 'tools' and skipped when the tools are
not installed (run only the other tests with: uv run pytest -m "not tools").
"""

import importlib.util
import io
import os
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
        encoding="utf-8",
        errors="surrogateescape",  # keeps bytes that are not valid UTF-8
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


def undecodable_path(directory: Path, prefix: str, suffix: str) -> Path:
    """
    A path whose file name is not valid UTF-8 (byte 0xff in the middle).
    Skips the test on filesystems that do not allow such names (e.g. APFS).
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = Path(
        os.fsdecode(os.fsencode(directory / prefix) + b"\xff" + suffix.encode())
    )
    try:
        path.touch()
        path.unlink()
    except OSError:
        pytest.skip("the filesystem does not allow file names that are not UTF-8")
    return path


@pytest.fixture(scope="session")
def strict_output_env() -> dict[str, str]:
    """
    Environment in which Python fails to print file names that are not valid
    UTF-8, as Python 3.12-3.14 do by default in a UTF-8 locale
    """
    for locale_name in ("en_US.UTF-8", "en_GB.UTF-8", "de_DE.UTF-8"):
        env = {**os.environ, "PYTHONUTF8": "0", "LC_ALL": locale_name}
        errors = subprocess.run(
            [sys.executable, "-c", "import sys; print(sys.stdout.errors)"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if errors == "strict":
            return env
    pytest.skip("no locale in which Python fails on undecodable output")


def run_script(
    file_name: str, args: list[str], cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[bytes]:
    """Run a script in a separate Python process; output is kept as bytes"""
    return subprocess.run(
        [sys.executable, str(REPO_DIR / file_name), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=False,
    )


def assert_configure_output(module, monkeypatch) -> None:
    """'configure_output' makes undecodable file names printable as bytes"""
    streams = [io.TextIOWrapper(io.BytesIO(), encoding="utf-8") for _ in range(2)]
    monkeypatch.setattr(sys, "stdout", streams[0])
    monkeypatch.setattr(sys, "stderr", streams[1])
    module.configure_output()
    for stream in streams:
        print("a\udcff.tif", file=stream, flush=True)
        assert stream.buffer.getvalue() == b"a\xff.tif\n"
