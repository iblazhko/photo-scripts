#!/usr/bin/env python3

"""Remove temporary files and reduce disk usage of a photo library

Assumes the following library structure:
    Library/
        YYYY-MM-DD <Description>/
            0_RAW/     -- raw files from the camera, renamed with rename-raw-photos.py
                yyyymmdd_hhmm_nnnn.jpg
                yyyymmdd_hhmm_nnnn.raw
            1_EDIT/    -- edits from Lightroom/Darktable, exported as full-size TIFFs
            2_EXPORT/  -- JPEGs produced by process-photos-for-export.py
            yyyymmdd_hhmm_nnnn.raw  -- raw files selected for editing, copied from 0_RAW
            yyyymmdd_hhmm_nnnn.xmp  -- sidecar files written by the editing application

Projects are directories containing any of 0_RAW, 1_EDIT or 2_EXPORT; they
can be at any depth within the library. Hidden directories are skipped.

For each project, this script can:
* remove macOS `._*` metadata files (--remove-dotfiles)
* remove edits from `1_EDIT` (--remove-edits); these can always be
  re-exported from the editing application
* remove images from `2_EXPORT` (--remove-exports, off by default); useful
  once they have been copied elsewhere, e.g. to an online gallery
* replace raw selects in the project directory with hard links to the
  identical files in `0_RAW`, to save disk space (--hardlink-selects);
  selects whose content differs are reported and left alone
* fix file permissions (--fix-permissions): remove the executable bit, make
  raw files read-only, and make sidecar files (.xmp, .fpxmp, .rrdata) 644

All steps except --remove-exports are on by default; each can be turned off
with the matching --no-... option. Use --dry-run to see what would be done
without changing anything.

A file that cannot be removed, linked or changed is reported, and the
script carries on with the other files, steps and projects.

The script requires the following tools to be installed:

* Python 3.12 or newer (`brew install python`)

* * *

Copyright 2025 Ivan Blazhko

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
import hashlib
import io
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

PROJECT_RAW_SUBDIR = "0_RAW"
PROJECT_EDIT_SUBDIR = "1_EDIT"
PROJECT_EXPORT_SUBDIR = "2_EXPORT"
PROJECT_SUBDIRS = {PROJECT_RAW_SUBDIR, PROJECT_EDIT_SUBDIR, PROJECT_EXPORT_SUBDIR}
INDENT = "    "

# editing apps' sidecar files, which have to stay writable
SIDECAR_EXTENSIONS = {".xmp", ".fpxmp", ".rrdata"}

# permission bits for user, group and others
READ_BITS = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH  # 0o444
WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH  # 0o222
EXECUTE_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH  # 0o111
OWNER_WRITABLE_MODE = READ_BITS | stat.S_IWUSR  # 0o644, for sidecars


@dataclass(frozen=True)
class CleanupOptions:
    remove_dotfiles: bool
    remove_edits: bool
    remove_exports: bool
    hardlink_selects: bool
    fix_permissions: bool
    dry_run: bool


def describe_os_error(e: OSError, path: str | Path | None = None) -> str:
    """
    '<file>: <reason>' instead of e.g. "[Errno 13] ...: PosixPath('...')";
    'path' replaces the file name in the error, if given
    """
    file_name = path if path is not None else e.filename
    if e.strerror is None or file_name is None:
        return str(e)
    files = f"{file_name} -> {e.filename2}" if e.filename2 else f"{file_name}"
    return f"{files}: {e.strerror}"


class Failures:
    """
    Errors for individual files: each one is reported, and processing carries
    on with the other files
    """

    def __init__(self) -> None:
        self.messages: list[str] = []

    def add(self, e: OSError, path: str | Path | None = None) -> None:
        message = describe_os_error(e, path)
        sys.stdout.flush()
        print(f"{INDENT}⚠️ {message}", file=sys.stderr)
        self.messages.append(message)

    @contextmanager
    def reported(self) -> Iterator[None]:
        try:
            yield
        except OSError as e:
            self.add(e)


def get_dry_run_info(dry_run: bool) -> str:
    if dry_run:
        return "ℹ️"  # noqa: RUF001
    else:
        return ""


def file_id(path: Path) -> tuple[int, int]:
    """Identifies a file or directory regardless of links pointing to it"""
    st = path.stat()
    return (st.st_dev, st.st_ino)


def find_projects(library_path: Path) -> list[Path]:
    result: list[Path] = []
    visited: set[tuple[int, int]] = set()

    def visit(path: Path) -> None:
        # guards against symlink loops, and against visiting the same
        # directory twice when it is linked from several places
        path_id = file_id(path)
        if path_id in visited:
            return
        visited.add(path_id)

        try:
            # hidden directories are skipped: they are not projects, and
            # some are not readable (e.g. ".Trashes" on macOS volumes)
            subdirs = sorted(
                x for x in path.iterdir() if x.is_dir() and not x.name.startswith(".")
            )
        except OSError as e:
            sys.stdout.flush()
            print(f"⚠️ Skipping {path}: {e.strerror}", file=sys.stderr)
            return

        if any(x.name in PROJECT_SUBDIRS for x in subdirs):
            result.append(path)
        else:
            for x in subdirs:
                visit(x)

    visit(library_path)
    return result


def remove_dot_files(
    project_path: Path, dry_run: bool, failures: Failures | None = None
) -> None:
    if failures is None:
        failures = Failures()
    dry_run_info = get_dry_run_info(dry_run)
    for f in project_path.rglob("._*"):
        with failures.reported():
            # macOS "._*" metadata entries are files; leave any directory alone
            if f.is_dir() and not f.is_symlink():
                continue
            print(f"{dry_run_info}{INDENT}❌ {f}")
            if not dry_run:
                f.unlink()


def remove_subdir_files(
    project_path: Path, subdir: str, dry_run: bool, failures: Failures | None = None
) -> None:
    if failures is None:
        failures = Failures()
    dry_run_info = get_dry_run_info(dry_run)
    subdir_path = project_path / subdir
    if not subdir_path.is_dir():
        return
    for x in subdir_path.iterdir():
        with failures.reported():
            if x.is_symlink():
                # remove the link itself (even a broken one), never what it
                # points to: 'rmtree' refuses symlinks to directories anyway
                print(f"{dry_run_info}{INDENT}❌ {x} -> {x.readlink()}")
                if not dry_run:
                    x.unlink()
            elif x.is_file():
                print(f"{dry_run_info}{INDENT}❌ {x}")
                if not dry_run:
                    x.unlink()
            elif x.is_dir():
                print(f"{dry_run_info}{INDENT}❌ {x}/")
                if not dry_run:
                    # carry on removing the rest of the directory on errors;
                    # the error itself may name the file relative to its directory
                    shutil.rmtree(x, onexc=lambda _f, path, e: failures.add(e, path))


def get_file_md5_hash(file_path: Path) -> str:
    # reads the file in chunks, so large raw files are not loaded into memory
    with file_path.open("rb") as f:
        return hashlib.file_digest(f, "md5").hexdigest()


def get_content_difference(a: Path, b: Path) -> tuple[str, str] | None:
    """
    None if both files have the same content, otherwise a description of
    each file. Sizes are compared first, so files of different sizes are
    not read at all.
    """
    a_size = a.stat().st_size
    b_size = b.stat().st_size
    if a_size != b_size:
        return (f"{a_size} bytes", f"{b_size} bytes")
    a_md5 = get_file_md5_hash(a)
    b_md5 = get_file_md5_hash(b)
    if a_md5 != b_md5:
        return (f"MD5:{a_md5}", f"MD5:{b_md5}")
    return None


def are_hardlinks_supported(path: Path) -> bool:
    # probe inside a private, uniquely named temporary directory, so that
    # no existing file can be overwritten or removed
    try:
        with tempfile.TemporaryDirectory(dir=path, prefix=".hardlink-test-") as tmp:
            test_file = Path(tmp) / "file"
            test_file.touch()
            os.link(test_file, Path(tmp) / "link")
    except OSError:
        return False
    return True


class HardlinkSupport:
    """
    Whether hard links can be created, probed once per filesystem
    (projects in one library can be on different mounts).
    Not probed in dry run mode, as probing has to write to the filesystem.
    """

    def __init__(self, dry_run: bool) -> None:
        self.probe = not dry_run
        self._supported_by_device: dict[int, bool] = {}

    def is_supported(self, path: Path) -> bool:
        if not self.probe:
            return True
        device = path.stat().st_dev
        if device not in self._supported_by_device:
            self._supported_by_device[device] = are_hardlinks_supported(path)
        return self._supported_by_device[device]


def replace_with_hardlink(target: Path, source: Path) -> None:
    """
    Replace 'target' with a hard link to 'source' atomically: the link is
    created under a temporary name next to 'target' first, then renamed
    over it, so 'target' is never missing, even if linking fails.
    """
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".hardlink-") as tmp:
        link = Path(tmp) / target.name
        os.link(source, link)
        os.replace(link, target)


def hardlink_select_files(
    project_path: Path, dry_run: bool, failures: Failures | None = None
) -> None:
    if failures is None:
        failures = Failures()
    dry_run_info = get_dry_run_info(dry_run)
    raw_dir = project_path / PROJECT_RAW_SUBDIR
    if not raw_dir.is_dir():
        return
    select_files = [
        x
        for x in project_path.iterdir()
        if x.is_file()
        and not (x.name.startswith(".") or x.is_junction() or x.is_symlink())
    ]
    for x in select_files:
        with failures.reported():
            file_name = x.name
            raw_candidate = raw_dir / file_name
            if raw_candidate.exists() and not x.samefile(raw_candidate):
                difference = get_content_difference(x, raw_candidate)
                if difference is None:
                    print(
                        f"{dry_run_info}{INDENT}🔗 {x}"
                        f" <- {PROJECT_RAW_SUBDIR}/{file_name}"
                    )
                    if not dry_run:
                        replace_with_hardlink(x, raw_candidate)
                else:
                    select_info, raw_info = difference
                    print(
                        f"{dry_run_info}{INDENT}⚠️ {x} content"
                        f" ({select_info}) is different from"
                        f" {PROJECT_RAW_SUBDIR}/{x.name} ({raw_info})"
                    )


def get_permissions(path: Path) -> int:
    """Permission bits only, without the file type bits of 'st_mode'"""
    return stat.S_IMODE(path.stat().st_mode)


def set_file_mode(path: Path, mode: int, display_path: str, dry_run: bool) -> None:
    dry_run_info = get_dry_run_info(dry_run)
    print(f"{dry_run_info}{INDENT}✔️ {mode:#05o} {display_path}")
    if not dry_run:
        path.chmod(mode)


def readonly_mode(mode: int) -> int:
    """'mode' without write and execute permissions"""
    return mode & ~(WRITE_BITS | EXECUTE_BITS)


def owner_writable_mode(mode: int) -> int:
    """'rw-r--r--': writable by the owner, readable by everyone"""
    return OWNER_WRITABLE_MODE


def update_file_mode(
    path: Path,
    new_mode: Callable[[int], int],
    display_path: str,
    dry_run: bool,
) -> None:
    mode = get_permissions(path)
    if new_mode(mode) != mode:
        set_file_mode(path, new_mode(mode), display_path, dry_run)


def set_file_readonly(path: Path, display_path: str, dry_run: bool) -> None:
    update_file_mode(path, readonly_mode, display_path, dry_run)


def set_file_owner_writable(path: Path, display_path: str, dry_run: bool) -> None:
    update_file_mode(path, owner_writable_mode, display_path, dry_run)


def set_files_permissions(
    project_path: Path, dry_run: bool, failures: Failures | None = None
) -> None:
    if failures is None:
        failures = Failures()
    raw_file_ids: set[tuple[int, int]] = set()

    raw_dir = project_path / PROJECT_RAW_SUBDIR
    if raw_dir.is_dir():
        for x in raw_dir.iterdir():
            with failures.reported():
                if x.is_file():
                    raw_file_ids.add(file_id(x))
                    set_file_readonly(x, f"{PROJECT_RAW_SUBDIR}/{x.name}", dry_run)

    for x in project_path.iterdir():
        with failures.reported():
            # selects hardlinked to 0_RAW share permissions with the raw
            # file, which has already been handled above
            if not x.is_file() or file_id(x) in raw_file_ids:
                continue
            if x.suffix.lower() in SIDECAR_EXTENSIONS:
                set_file_owner_writable(x, x.name, dry_run)
            else:
                set_file_readonly(x, x.name, dry_run)


def cleanup_project(
    project_path: Path,
    options: CleanupOptions,
    hardlinks: HardlinkSupport | None,
) -> list[str]:
    """
    Returns errors for files that could not be cleaned up. An error affects
    only that file: the other files and the remaining steps are processed.
    """
    dry_run = options.dry_run
    failures = Failures()

    def link_selects() -> None:
        assert hardlinks is not None
        if hardlinks.is_supported(project_path):
            hardlink_select_files(project_path, dry_run, failures)
        else:
            print(f"{INDENT}⚠️ Cannot create hardlinks here, selects not linked")

    steps: list[Callable[[], None]] = []
    if options.remove_dotfiles:
        steps.append(lambda: remove_dot_files(project_path, dry_run, failures))
    if options.remove_edits:
        steps.append(
            lambda: remove_subdir_files(
                project_path, PROJECT_EDIT_SUBDIR, dry_run, failures
            )
        )
    if options.remove_exports:
        steps.append(
            lambda: remove_subdir_files(
                project_path, PROJECT_EXPORT_SUBDIR, dry_run, failures
            )
        )
    if hardlinks:
        steps.append(link_selects)
    if options.fix_permissions:
        steps.append(lambda: set_files_permissions(project_path, dry_run, failures))

    for step in steps:
        # e.g. a directory that cannot be listed: carry on with the next step
        with failures.reported():
            step()
    return failures.messages


def cleanup_photo_library(library_path: Path, options: CleanupOptions) -> list[Path]:
    """Returns projects that could not be fully cleaned up"""
    hardlinks = HardlinkSupport(options.dry_run) if options.hardlink_selects else None
    hardlinks_description = f"{options.hardlink_selects}"
    if options.hardlink_selects and options.dry_run:
        hardlinks_description += " (filesystem support not checked in dry run)"

    print(f"Library          : {library_path}")
    print(f"Remove ._*       : {options.remove_dotfiles}")
    print(f"Remove edits     : {options.remove_edits}")
    print(f"Remove exports   : {options.remove_exports}")
    print(f"Hardlink selects : {hardlinks_description}")
    print(f"Fix permissions  : {options.fix_permissions}")
    if options.dry_run:
        print("(dry run)")
    print("---------------")

    failed_projects: list[Path] = []
    for project_dir in find_projects(library_path):
        print(f"{project_dir}:")
        try:
            failures = cleanup_project(project_dir, options, hardlinks)
        except OSError as e:
            # not expected, as errors are handled per file: report it and
            # carry on with the remaining projects
            Failures().add(e)
            failures = [str(e)]
        if failures:
            failed_projects.append(project_dir)
        print()

    return failed_projects


# (name, default, help); each switch also gets a '--no-<name>' form
SWITCHES: list[tuple[str, bool, str]] = [
    ("remove-dotfiles", True, "remove ._* files"),
    ("remove-edits", True, "remove files from 1_EDIT"),
    ("remove-exports", False, "remove files from 2_EXPORT"),
    (
        "hardlink-selects",
        True,
        "replace selects with hardlinks to matching files in 0_RAW",
    ),
    (
        "fix-permissions",
        True,
        "remove executable flag, make raw files read-only and sidecar (XMP) files 644",
    ),
    (
        "dry-run",
        False,
        "print actions to be performed, but do not remove or modify any files",
    ),
]


def with_current_switch_spellings(argv: list[str]) -> list[str]:
    """
    Accept the older '--some_switch' / '--no-some_switch' spellings by
    rewriting them before parsing. Unlike hidden aliases, this keeps them out
    of '--help' and keeps abbreviations such as '--dry' unambiguous.
    """
    legacy_names = {name.replace("-", "_"): name for name, _, _ in SWITCHES}
    result: list[str] = []
    for i, arg in enumerate(argv):
        if arg == "--":  # everything after this is positional
            return result + argv[i:]
        for prefix in ("--no-", "--"):
            name = arg.removeprefix(prefix)
            if arg.startswith(prefix) and name in legacy_names:
                arg = prefix + legacy_names[name]
                break
        result.append(arg)
    return result


def parse_arguments(argv: list[str]) -> tuple[Path, CleanupOptions]:
    """Library path and options; exits with a usage message on invalid input"""
    parser = argparse.ArgumentParser(prog="cleanup-photo-library")
    parser.add_argument("library", type=Path, help="photo library path")
    for name, default, help in SWITCHES:
        parser.add_argument(
            f"--{name}",
            help=help,
            action=argparse.BooleanOptionalAction,
            default=default,
        )

    args = parser.parse_args(with_current_switch_spellings(argv))

    if not args.library.is_dir():
        parser.error(f'photo library directory not found: "{args.library}"')

    options = CleanupOptions(
        remove_dotfiles=args.remove_dotfiles,
        remove_edits=args.remove_edits,
        remove_exports=args.remove_exports,
        hardlink_selects=args.hardlink_selects,
        fix_permissions=args.fix_permissions,
        dry_run=args.dry_run,
    )
    return args.library, options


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
    library, options = parse_arguments(sys.argv[1:])

    try:
        failed_projects = cleanup_photo_library(library, options)
    except OSError as e:
        sys.stdout.flush()
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

    if failed_projects:
        sys.stdout.flush()
        print(
            f"⚠️ {len(failed_projects)} project(s) could not be fully cleaned up:",
            file=sys.stderr,
        )
        for p in failed_projects:
            print(f"{INDENT}{p}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
