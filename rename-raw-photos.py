#!/usr/bin/env python3

"""Rename raw photos to include timestamp and the original camera file number

Assuming following project structure:
    0_RAW/     -- raw files; last 4 symbols of a file name are supposed to be
                  a photo number assigned by the camera that took the photo
        DSC_1234.JPG
        DSC_1234.NEF
        R0002345.JPG
        R0002345.DNG
    1_EDIT/    -- not used by this script
    2_EXPORT/  -- not used by this script

This script will:
* convert extensions to lowercase
* take last 4 digits of the raw file name, assuming this is a
  picture number assigned by a camera; if the name does not end with
  4 digits, use 0000 instead and show a warning
* append datetime prefix
* rename raw files in 0_RAW in-place
* skip a file, with a warning, if its new name clashes with an existing
  file or with the new name of another file (files are handled in sorted
  order, so the first of several files with the same new name is renamed)
* skip a file, with a warning, if it has no EXIF timestamp

Resulting file names will look like this:

    YYYYMMDD_hhmm_NNNN.raw

Script requires following tools to be installed:

* Exiv2 (`brew install exiv2`)
* Python 3.12 or newer (`brew install python`)

* * *

Copyright 2024 Ivan Blazhko

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies
of the Software, and to permit persons to whom the Software is furnished to
do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
"""

import argparse
import io
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

REQUIRED_TOOLS = ["exiv2"]

EXIV2_DATETIME_ORIGINAL = "Exif.Photo.DateTimeOriginal"

camera_number_re = re.compile(r"\d{4}")
# used in new names when a file name does not end with a camera number
CAMERA_NUMBER_PLACEHOLDER = "0000"

EXIT_CODE_ERROR = 1
# files were renamed, but some with a placeholder or not at all;
# not 2, which is what argparse uses for invalid command line arguments
EXIT_CODE_WARNINGS = 3

# matches 'exiv2 -PVk' output, which pads the key and type columns, e.g.
# "set Exif.Photo.DateTimeOriginal                  Ascii      2024:05:01 10:20:30"
exiv2_datetime_re = re.compile(
    r"set "
    + re.escape(EXIV2_DATETIME_ORIGINAL)
    + r"\s+(?:Ascii\s+)?"
    + r"(?P<year>\d{4}):(?P<month>\d{2}):(?P<day>\d{2}) "
    + r"(?P<hour>\d{2}):(?P<minute>\d{2}):\d{2}"
)


class ApplicationError(Exception):
    pass


def check_required_tools() -> None:
    missing = [t for t in REQUIRED_TOOLS if shutil.which(t) is None]
    if missing:
        raise ApplicationError(f"Required tools not found: {', '.join(missing)}")


def get_raw_path() -> Path:
    raw_dir = Path.cwd() / "0_RAW"
    if not raw_dir.is_dir():
        raise ApplicationError(f'Raw images directory not found: "{raw_dir}"')
    return raw_dir


def get_raw_files(raw_dir: Path) -> list[Path]:
    # Hidden files (e.g. macOS ".DS_Store" and "._*" resource forks) are not
    # camera files and are skipped; so are files without an extension
    files = sorted(
        f
        for f in raw_dir.iterdir()
        if f.is_file() and f.suffix and not f.name.startswith(".")
    )

    if not files:
        raise ApplicationError(f'No files found in "{raw_dir}"')

    return files


def get_camera_number(stem: str) -> str | None:
    """Image number assigned by the camera: the last 4 digits of the file name"""
    camera_number = stem[-4:]
    return camera_number if camera_number_re.fullmatch(camera_number) else None


def get_timestamp_prefix(exiv2_output: str) -> str | None:
    """'YYYYMMDD_hhmm' from 'exiv2 -PVk' output for DateTimeOriginal"""
    match = exiv2_datetime_re.match(exiv2_output)
    if not match:
        return None
    return (
        f"{match['year']}{match['month']}{match['day']}"
        f"_{match['hour']}{match['minute']}"
    )


def read_exif_datetime(raw_file_path: Path) -> str:
    """
    'exiv2 -PVk' output for the file's DateTimeOriginal tag; empty if the file
    has no such tag. Raises ApplicationError if exiv2 cannot read the file.
    """
    # fmt: off
    exiv2_timestamp = [
        "exiv2",
        "-PVk",
        "-K", EXIV2_DATETIME_ORIGINAL,
        str(raw_file_path),
    ]
    # fmt: on

    exiv2_process = subprocess.run(
        exiv2_timestamp,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return interpret_exiv2_print_result(exiv2_process)


def interpret_exiv2_print_result(process: subprocess.CompletedProcess[str]) -> str:
    # exiv2 exits with 1 and prints nothing when the file has no matching tag,
    # and prints an error message when it cannot read the file
    exiv2_error = process.stderr.strip()
    if process.returncode != 0 and exiv2_error:
        raise ApplicationError(
            f"could not read EXIF timestamp ({exiv2_error.splitlines()[-1]})"
        )
    return process.stdout


def get_new_raw_file_path(
    raw_file_path: Path,
    read_datetime: Callable[[Path], str] = read_exif_datetime,
) -> Path:
    """New name; CAMERA_NUMBER_PLACEHOLDER if the camera number is unknown"""
    timestamp = get_timestamp_prefix(read_datetime(raw_file_path))
    if timestamp is None:
        raise ApplicationError("no EXIF timestamp")

    camera_number = get_camera_number(raw_file_path.stem) or CAMERA_NUMBER_PLACEHOLDER
    new_name = f"{timestamp}_{camera_number}{raw_file_path.suffix.lower()}"
    return raw_file_path.with_name(new_name)


def is_existing_other_file(target: Path, source: Path) -> bool:
    # 'samefile' check allows case-only renames on case-insensitive
    # filesystems, where the target "exists" because it is the source itself
    return target.exists() and not target.samefile(source)


@dataclass
class RenamePlan:
    renames: list[tuple[Path, Path]] = field(default_factory=list)
    # files renamed with a placeholder camera number, or not renamed
    # (no EXIF timestamp, or a name clash); the other files are still renamed
    warnings: list[str] = field(default_factory=list)


def plan_renames(
    raw_files: list[Path],
    read_datetime: Callable[[Path], str] = read_exif_datetime,
    target_exists: Callable[[Path, Path], bool] = is_existing_other_file,
) -> RenamePlan:
    """
    Work out new names for all files before renaming any of them.
    Files are handled in sorted order: when several files would get the same
    name, the first one is renamed and the others are skipped.
    """
    plan = RenamePlan()
    sources_by_target: dict[Path, Path] = {}  # renames planned so far

    for f in sorted(raw_files):
        try:
            target = get_new_raw_file_path(f, read_datetime)
        except ApplicationError as e:
            plan.warnings.append(f'Not renamed "{f.name}": {e}')
            continue
        except OSError as e:
            plan.warnings.append(f'Not renamed "{f.name}": {e.strerror or e}')
            continue

        if get_camera_number(f.stem) is None:
            plan.warnings.append(
                f'No camera number in "{f.name}",'
                f' using {CAMERA_NUMBER_PLACEHOLDER}: "{target.name}"'
            )
        if target.name == f.name:
            continue
        if target in sources_by_target:
            plan.warnings.append(
                f'Not renamed "{f.name}": "{target.name}" is the new name'
                f' of "{sources_by_target[target].name}"'
            )
            continue
        try:
            exists = target_exists(target, f)
        except OSError as e:
            # e.g. the file was removed by another program meanwhile
            plan.warnings.append(f'Not renamed "{f.name}": {e.strerror or e}')
            continue
        if exists:
            plan.warnings.append(
                f'Not renamed "{f.name}": "{target.name}" already exists'
            )
            continue
        sources_by_target[target] = f
        plan.renames.append((f, target))

    return plan


def print_warnings(warnings: list[str]) -> None:
    sys.stdout.flush()
    for w in warnings:
        print(f"⚠️ {w}", file=sys.stderr)


def rename_all_raw_files(
    read_datetime: Callable[[Path], str] = read_exif_datetime,
) -> int:
    """
    Returns the number of warnings.
    'read_datetime' reads EXIF using exiv2; it can be replaced in tests.
    """
    raw_dir = get_raw_path()
    print(f'RAW: "{raw_dir}"')
    print("=" * 65)

    plan = plan_renames(get_raw_files(raw_dir), read_datetime)
    warnings = list(plan.warnings)
    renamed = 0
    for source, target in plan.renames:
        try:
            # re-check right before renaming: 'Path.rename' silently replaces
            # an existing target on POSIX
            if is_existing_other_file(target, source):
                warnings.append(
                    f'Not renamed "{source.name}": "{target.name}" already exists'
                )
                continue
            source.rename(target)
        except OSError as e:
            # e.g. the file was removed meanwhile, or is locked (macOS)
            warnings.append(f'Not renamed "{source.name}": {e.strerror or e}')
            continue
        print(f"{source.name} -> {target.name}")
        renamed += 1

    print_warnings(warnings)
    summary = f"{renamed} {pluralize('file', renamed)} renamed"
    if warnings:
        summary += f", {len(warnings)} {pluralize('warning', len(warnings))}"
    print(f"Done ({summary})")
    return len(warnings)


def pluralize(word: str, count: int) -> str:
    return word if count == 1 else f"{word}s"


def configure_output() -> None:
    """
    Print file names that are not valid UTF-8 as their original bytes, like
    'ls' does, instead of failing with UnicodeEncodeError (Python 3.15+ does
    this by default)
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="surrogateescape")


def main() -> int:
    configure_output()
    # no options yet; the parser provides '--help' and rejects
    # unexpected arguments instead of silently renaming files
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.parse_args()

    try:
        check_required_tools()
        warnings_count = rename_all_raw_files()
    except (ApplicationError, OSError) as e:
        sys.stdout.flush()
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CODE_ERROR
    except KeyboardInterrupt:
        return 130
    return EXIT_CODE_WARNINGS if warnings_count else 0


if __name__ == "__main__":
    sys.exit(main())
