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
  picture number assigned by a camera
* append datetime prefix
* rename raw files in 0_RAW in-place
* rename nothing if any file cannot be renamed (no EXIF timestamp,
  no camera number, or the new name would clash with another file)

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
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

REQUIRED_TOOLS = ["exiv2"]

EXIV2_DATETIME_ORIGINAL = "Exif.Photo.DateTimeOriginal"

camera_number_re = re.compile(r"\d{4}")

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
    """'exiv2 -PVk' output for the file's DateTimeOriginal tag"""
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
    if exiv2_process.returncode != 0:
        exiv2_error = exiv2_process.stderr.strip()
        details = f" ({exiv2_error.splitlines()[-1]})" if exiv2_error else ""
        raise ApplicationError(
            f'Could not extract EXIF timestamp: "{raw_file_path}"{details}'
        )
    return exiv2_process.stdout


def get_new_raw_file_path(
    raw_file_path: Path,
    read_datetime: Callable[[Path], str] = read_exif_datetime,
) -> Path:
    camera_number = get_camera_number(raw_file_path.stem)
    if camera_number is None:
        raise ApplicationError(f'Could not extract camera number: "{raw_file_path}"')

    timestamp = get_timestamp_prefix(read_datetime(raw_file_path))
    if timestamp is None:
        raise ApplicationError(f'Could not extract EXIF timestamp: "{raw_file_path}"')

    new_name = f"{timestamp}_{camera_number}{raw_file_path.suffix.lower()}"
    return raw_file_path.with_name(new_name)


def is_existing_other_file(target: Path, source: Path) -> bool:
    # 'samefile' check allows case-only renames on case-insensitive
    # filesystems, where the target "exists" because it is the source itself
    return target.exists() and not target.samefile(source)


def plan_renames(
    raw_files: list[Path],
    read_datetime: Callable[[Path], str] = read_exif_datetime,
    target_exists: Callable[[Path, Path], bool] = is_existing_other_file,
) -> tuple[list[tuple[Path, Path]], list[str]]:
    """
    Work out new names for all files before renaming any of them, so that
    a problem with any file (no EXIF timestamp, no camera number, a name
    collision) leaves the whole directory untouched.
    Returns (source, target) pairs to rename, and problems found.
    """
    problems: list[str] = []
    sources_by_target: dict[Path, list[Path]] = {}

    for f in raw_files:
        try:
            target = get_new_raw_file_path(f, read_datetime)
        except ApplicationError as e:
            problems.append(str(e))
            continue
        sources_by_target.setdefault(target, []).append(f)

    renames: list[tuple[Path, Path]] = []
    for target, sources in sources_by_target.items():
        if len(sources) > 1:
            names = ", ".join(f'"{s.name}"' for s in sources)
            problems.append(
                f'Files would end up with the same name: {names} -> "{target.name}"'
            )
            continue
        source = sources[0]
        if target.name == source.name:
            continue
        if target_exists(target, source):
            problems.append(
                f'Target file already exists: "{source.name}" -> "{target.name}"'
            )
            continue
        renames.append((source, target))

    return sorted(renames), problems


def rename_all_raw_files(
    read_datetime: Callable[[Path], str] = read_exif_datetime,
) -> None:
    """'read_datetime' reads EXIF using exiv2; it can be replaced in tests"""
    raw_dir = get_raw_path()
    print(f'RAW: "{raw_dir}"')
    print("=" * 65)

    renames, problems = plan_renames(get_raw_files(raw_dir), read_datetime)
    if problems:
        sys.stdout.flush()
        for p in problems:
            print(f"⚠️ {p}", file=sys.stderr)
        raise ApplicationError(
            f"{len(problems)} {'problem' if len(problems) == 1 else 'problems'}"
            " found, no files were renamed"
        )

    for source, target in renames:
        # re-check right before renaming: 'Path.rename' silently replaces
        # an existing target on POSIX
        if is_existing_other_file(target, source):
            raise ApplicationError(f'Target file already exists: "{target}"')
        print(f"{source.name} -> {target.name}")
        source.rename(target)
    print("Done")


def main() -> int:
    # no options yet; the parser provides '--help' and rejects
    # unexpected arguments instead of silently renaming files
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.parse_args()

    try:
        check_required_tools()
        rename_all_raw_files()
    except (ApplicationError, OSError) as e:
        sys.stdout.flush()
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
