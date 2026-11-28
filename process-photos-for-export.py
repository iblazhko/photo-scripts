#!/usr/bin/env python3

"""Convert edited photos to JPEGs suitable for sharing

Assuming following project structure:
    0_RAW/
        file1.dng
        file1.jpg
        file2.nef
        file2.jpg
        file3.raf
    1_EDIT/ -- assuming files here are full-size TIFFs
        file1.tif
        file1-BW.tif
        file2_edited.tiff
        file3-Enhanced-NR.tif
    2_EXPORT/

This script will convert TIFFs from 1_EDIT to JPEGs and put them
into 2_EXPORT (".tif" and ".tiff" extensions are treated the same;
"_edited" and "-Enhanced-NR" filename suffixes are removed, variant
suffixes like "-BW" are kept):
    2_EXPORT/
        file1.jpg
        file1-BW.jpg
        file2.jpg
        file3.jpg

* Exported files are rescaled to fit small/medium/large export size,
    converted to JPEG [--size large|medium|small] (default=large)
* White border is added, sized as a percentage of the resized image's
    long edge [--border large|medium|small|none] (default=medium)
* Basic EXIF metadata is copied from raw / OOC JPEG files to resulting JPEGs
* EXIF data can be modified using
    [--exif <overrides rules file>] (default=None)
* Edited files that would be exported to the same JPEG are skipped, with
    a warning; the other files are exported

Script requires following tools to be installed:

* Imagemagick (`brew install imagemagick`)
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
import dataclasses
import io
import json
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OOC_FORMAT = "jpg"
EDIT_FORMATS = ["tif", "tiff"]
SIDECAR_EXTENSIONS = {".xmp", ".fpxmp", ".rrdata"}
# File name suffixes of edited files, recognised in any order and combination:
# - suffixes added by editing applications; removed from exported file names
STRIPPED_SUFFIXES = ["_edited", "-Enhanced-NR"]
# - suffixes marking a variant of a photo; kept in exported file names, but
#   ignored when looking up the original photo to copy metadata from
VARIANT_SUFFIXES = ["-BW"]
EXPORT_FORMAT = "jpg"

DEFAULT_EXIF_OVERRIDES_FILE = Path.home() / "Pictures" / "Library" / "exif.json"

INDENT = "  "

REQUIRED_TOOLS = ["magick", "exiv2"]

EXIT_CODE_ERROR = 1
# not 2, which is what argparse uses for invalid command line arguments
EXIT_CODE_WARNINGS = 3

BORDER_SEPARATOR_DARK_COLOR = "icc-color(gray, 0.6)"
BORDER_SEPARATOR_LIGHT_COLOR = "icc-color(gray, 0.8)"
BORDER_COLOR = "icc-color(gray, 0.96)"

EXIF_TAGS = [
    "Exif.Image.Artist",
    "Exif.Image.Copyright",
    "Exif.Image.DateTime",
    "Exif.Image.Make",
    "Exif.Image.Model",
    "Exif.Image.Software",
    "Exif.Photo.ApertureValue",
    "Exif.Photo.BrightnessValue",
    "Exif.Photo.DateTimeDigitized",
    "Exif.Photo.DateTimeOriginal",
    "Exif.Photo.ExifVersion",
    "Exif.Photo.ExposureBiasValue",
    "Exif.Photo.ExposureProgram",
    "Exif.Photo.ExposureTime",
    "Exif.Photo.Flash",
    "Exif.Photo.FNumber",
    "Exif.Photo.FocalLength",
    "Exif.Photo.FocalLengthIn35mmFilm",
    "Exif.Photo.ISOSpeedRatings",
    "Exif.Photo.LensMake",
    "Exif.Photo.LensModel",
    "Exif.Photo.LensSpecification",
    "Exif.Photo.LightSource",
    "Exif.Photo.MaxApertureValue",
    "Exif.Photo.MeteringMode",
    "Exif.Photo.SensitivityType",
    "Exif.Photo.ShutterSpeedValue",
]


class ApplicationError(Exception):
    pass


# runs a command, like 'subprocess.run'; replaceable in tests
Runner = Callable[..., subprocess.CompletedProcess[str]]

# EXIF text is not always valid UTF-8 (e.g. Latin-1 from older cameras or
# software): 'surrogateescape' passes such bytes through exiv2 output, the
# override rules and back into exiv2 input unchanged
EXIV2_RUN_OPTIONS: dict[str, Any] = {
    "capture_output": True,
    "encoding": "utf-8",
    "errors": "surrogateescape",
    "check": False,
}


@dataclass
class ProjectLocations:
    project_dir: Path
    raw_dir: Path
    edit_dir: Path
    export_dir: Path


@dataclass
class EditedFile:
    source_file: Path
    export_name: str
    metadata_source_name: str


# presets below are shared module-level instances, hence frozen
@dataclass(frozen=True)
class BorderSeparatorOptions:
    """Sizes are percentages of the resized image's long edge"""

    color: str
    size_percent: float


@dataclass(frozen=True)
class BorderOptions:
    """Sizes are percentages of the resized image's long edge"""

    color: str
    size_percent: float
    bottom_padding_percent: float
    separators: tuple[BorderSeparatorOptions, ...]
    max_size_px: int | None = None  # upper limit for 'size_percent', in pixels


@dataclass(frozen=True)
class ResizeOptions:
    image_width: int
    image_height: int
    quality: int
    border: BorderOptions | None = None


@dataclass
class ExifTag:
    key: str
    value: str
    value_type: str = "Ascii"


@dataclass
class MetadataOverrideRule:
    pattern: re.Pattern[str] | None  # None: rule always applies
    tags: list[ExifTag]


@dataclass
class MetadataOptions:
    overrides_file: Path | None
    override_rules: list[MetadataOverrideRule]


def check_required_tools() -> None:
    missing = [t for t in REQUIRED_TOOLS if shutil.which(t) is None]
    if missing:
        raise ApplicationError(f"Required tools not found: {', '.join(missing)}")


def pluralize(word: str, count: int) -> str:
    return word if count == 1 else f"{word}s"


def border_separators(size_percent: float) -> tuple[BorderSeparatorOptions, ...]:
    return (
        BorderSeparatorOptions(BORDER_SEPARATOR_LIGHT_COLOR, size_percent),
        BorderSeparatorOptions(BORDER_SEPARATOR_DARK_COLOR, size_percent),
    )


# keys are the '--border' choices
BORDER_PRESETS: dict[str, BorderOptions | None] = {
    "large": BorderOptions(
        BORDER_COLOR,
        size_percent=5.0,
        bottom_padding_percent=1.0,
        separators=border_separators(0.1),
    ),
    "medium": BorderOptions(
        BORDER_COLOR,
        size_percent=1.5,
        bottom_padding_percent=0,
        separators=border_separators(0.075),
    ),
    # a hairline: 1-2px at any export size
    "small": BorderOptions(
        BORDER_COLOR,
        size_percent=0.05,
        bottom_padding_percent=0,
        separators=border_separators(0.025),
        max_size_px=2,
    ),
    "none": None,
}

# keys are the '--size' choices; border is set from '--border'
SIZE_PRESETS: dict[str, ResizeOptions] = {
    "x-large": ResizeOptions(image_width=6000, image_height=4500, quality=99),
    "large": ResizeOptions(image_width=4000, image_height=3500, quality=99),
    "medium": ResizeOptions(image_width=2000, image_height=1500, quality=97),
    "small": ResizeOptions(image_width=900, image_height=800, quality=95),
}


def get_resize_options(size: str, border: str) -> ResizeOptions:
    return dataclasses.replace(SIZE_PRESETS[size], border=BORDER_PRESETS[border])


def get_metadata_options(overrides_rules_file: Path | None) -> MetadataOptions:
    if overrides_rules_file:
        overrides_file = overrides_rules_file
        if not overrides_file.is_file():
            raise ApplicationError(
                f'EXIF override rules file not found: "{overrides_file}"'
            )
    elif DEFAULT_EXIF_OVERRIDES_FILE.is_file():
        overrides_file = DEFAULT_EXIF_OVERRIDES_FILE
    else:
        return MetadataOptions(None, [])

    return MetadataOptions(overrides_file, get_metadata_override_rules(overrides_file))


def map_exif_tag_from_json(tag_json: dict[str, Any]) -> ExifTag:
    return validate_exif_tag(
        ExifTag(
            tag_json["tag"],
            tag_json["value"],
            tag_json.get("value_type", "Ascii"),
        )
    )


def validate_exif_tag(tag: ExifTag) -> ExifTag:
    """
    Check that a tag from the rules file can be passed to exiv2, so that
    a mistake in the rules is reported when they are loaded, not halfway
    through processing. Raises TypeError or ValueError.
    """
    for name, text in (("tag", tag.key), ("value_type", tag.value_type)):
        if not isinstance(text, str):
            raise TypeError(f"{name} must be a string: {text!r}")
        if not text or any(c.isspace() for c in text):
            raise ValueError(f"{name} must be a single word: {text!r}")
    if not isinstance(tag.value, str):
        raise TypeError(f"{tag.key}: value must be a string: {tag.value!r}")
    # one exiv2 command per line, and no NUL in command line arguments
    if any(c in tag.value for c in "\n\r\0"):
        raise ValueError(f"{tag.key}: value must not contain line breaks or NUL")
    try:
        tag.value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError as e:
        raise ValueError(f"{tag.key}: value is not valid text: {tag.value!r}") from e
    return tag


def compile_rule_pattern(pattern: ExifTag) -> re.Pattern[str]:
    # matches 'exiv2 -PVk' output lines, e.g.
    # "set Exif.Photo.LensModel Ascii Leica M 28mm f/2.8"
    k = re.escape(pattern.key)
    v = pattern.value  # a regular expression
    try:
        re.compile(v)
    except re.error as e:
        # report the position within the rule's value, not the full pattern
        raise re.error(f"{pattern.key} pattern {v!r}: {e}") from e
    return re.compile(f".*{k}.*{v}.*", re.IGNORECASE)


def map_exif_override_rule_from_json(
    rule_json: dict[str, Any],
) -> MetadataOverrideRule:
    return MetadataOverrideRule(
        (
            compile_rule_pattern(map_exif_tag_from_json(rule_json["pattern"]))
            if "pattern" in rule_json
            else None
        ),
        [map_exif_tag_from_json(x) for x in rule_json["tags"]],
    )


def parse_metadata_override_rules(
    rules_text: str, source: str
) -> list[MetadataOverrideRule]:
    """Parse rules from JSON text; 'source' names it in error messages"""
    try:
        rules_json = json.loads(rules_text)
    except ValueError as e:  # json.JSONDecodeError is a ValueError
        raise ApplicationError(
            f'Could not read EXIF override rules from "{source}": {e}'
        ) from e
    try:
        return [map_exif_override_rule_from_json(x) for x in rules_json["rules"]]
    # AttributeError/TypeError: e.g. a string or a list where an object is expected
    except (KeyError, TypeError, AttributeError, ValueError, re.error) as e:
        raise ApplicationError(
            f'Invalid EXIF override rules in "{source}": {type(e).__name__}: {e}'
        ) from e


def get_metadata_override_rules(rules_file: Path) -> list[MetadataOverrideRule]:
    try:
        rules_text = rules_file.read_text(encoding="utf-8")
    except (OSError, ValueError) as e:  # ValueError: not valid UTF-8
        raise ApplicationError(
            f'Could not read EXIF override rules from "{rules_file}": {e}'
        ) from e
    return parse_metadata_override_rules(rules_text, str(rules_file))


def rule_match(exif_tags: list[str], rule: MetadataOverrideRule) -> bool:
    return rule.pattern is None or any(rule.pattern.match(t) for t in exif_tags)


def append_metadata_overrides(
    exif_tags: list[str], metadata_options: MetadataOptions
) -> list[str]:
    # rules are matched against the original tags only, so one rule's
    # overrides cannot trigger another rule
    new_tags = list(exif_tags)
    for rule in metadata_options.override_rules:
        if rule_match(exif_tags, rule):
            new_tags.extend(f"set {t.key} {t.value_type} {t.value}" for t in rule.tags)
    return new_tags


def get_project_locations() -> ProjectLocations:
    project_dir = Path.cwd()

    raw_dir = project_dir / "0_RAW"
    edit_dir = project_dir / "1_EDIT"
    export_dir = project_dir / "2_EXPORT"

    if not raw_dir.is_dir():
        raise ApplicationError(f'Raw images directory not found: "{raw_dir}"')

    if not edit_dir.is_dir():
        raise ApplicationError(f'Edited images directory not found: "{edit_dir}"')

    try:
        export_dir.mkdir(exist_ok=True)
    except OSError as e:
        raise ApplicationError(
            f'Could not create exported images directory "{export_dir}": {e.strerror}'
        ) from e

    return ProjectLocations(project_dir, raw_dir, edit_dir, export_dir)


def split_name_suffixes(name: str) -> tuple[str, list[str]]:
    """
    Remove known suffixes from the end of 'name', one at a time, in any order.
    Returns the base name and the variant suffixes, in their original order:
    "file1-Enhanced-NR-BW_edited" -> ("file1", ["-BW"])
    """
    variants: list[str] = []
    while suffix := next(
        (
            s
            for s in STRIPPED_SUFFIXES + VARIANT_SUFFIXES
            # never strip the whole name
            if name.endswith(s) and name != s
        ),
        None,
    ):
        name = name.removesuffix(suffix)
        if suffix in VARIANT_SUFFIXES:
            variants.insert(0, suffix)
    return name, variants


def get_edited_file(source_file: Path) -> EditedFile:
    base_name, variant_suffixes = split_name_suffixes(source_file.stem)
    return EditedFile(
        source_file,
        export_name=base_name + "".join(variant_suffixes),
        metadata_source_name=base_name,
    )


def get_edited_files(
    edit_dir: Path,
) -> tuple[list[EditedFile], list[tuple[str, str]]]:
    """Edited files to export, and (file name, warning) for skipped files"""
    source_files = [f for ext in EDIT_FORMATS for f in edit_dir.glob(f"*.{ext}")]
    if not source_files:
        patterns = ", ".join(f'"*.{ext}"' for ext in EDIT_FORMATS)
        raise ApplicationError(f'No {patterns} files found in "{edit_dir}"')
    return select_edited_files(source_files)


def select_edited_files(
    source_files: list[Path],
) -> tuple[list[EditedFile], list[tuple[str, str]]]:
    """
    Edited files sorted by export name, and (file name, warning) for skipped
    files. Files that would be exported to the same JPEG are all skipped,
    rather than one of them being picked arbitrarily.
    """
    files_by_export_name: dict[str, list[EditedFile]] = {}
    for f in source_files:
        edited_file = get_edited_file(f)
        files_by_export_name.setdefault(edited_file.export_name, []).append(edited_file)

    selected: list[EditedFile] = []
    warnings: list[tuple[str, str]] = []
    for export_name, files in sorted(files_by_export_name.items()):
        if len(files) == 1:
            selected.append(files[0])
            continue
        names = sorted(f.source_file.name for f in files)
        for name in names:
            others = ", ".join(f'"{n}"' for n in names if n != name)
            warnings.append(
                (
                    name,
                    f"not exported, {others} would also be exported"
                    f' to "{export_name}.{EXPORT_FORMAT}"',
                )
            )
    return selected, warnings


def border_size_fx(percent: float, min_size: int, max_size: int | None = None) -> str:
    """ImageMagick expression for a size as a percentage of the long edge"""
    size = f"max({min_size},round(max(w,h)*{percent:g}/100))"
    if max_size is not None:
        size = f"min({max_size},{size})"
    return f"%[fx:{size}]"


def build_magick_command(
    source_file: Path, target_file: Path, resize_options: ResizeOptions
) -> list[str]:
    # fmt: off
    border_options: list[str] = []
    if resize_options.border:
        # All sizes are computed from the resized image, before any border
        # is added, and stored as ImageMagick options for later reference
        b = resize_options.border
        separator_sizes = [
            (f"separator_size_{i}", s) for i, s in enumerate(b.separators)
        ]
        for name, s in separator_sizes:
            border_options.extend([
                "-set", f"option:{name}", border_size_fx(s.size_percent, 1),
            ])
        border_options.extend([
            "-set", "option:border_size",
                border_size_fx(b.size_percent, 1, b.max_size_px),
            "-set", "option:bottom_padding",
                border_size_fx(b.bottom_padding_percent, 0),
        ])

        for name, s in separator_sizes:
            border_options.extend([
                "-bordercolor", f"{s.color}",
                "-border",      f"%[{name}]",
            ])

        border_options.extend([
            "-bordercolor", f"{b.color}",
            "-border",      "%[border_size]",
            "-background",  f"{b.color}",
            "-extent",      "0x%[fx:h+%[bottom_padding]]",
        ])

    return [
        "magick",
        "-quiet",
        str(source_file),
        "-filter", "LanczosSharp",
        "-resize", f"{resize_options.image_width}x{resize_options.image_height}>",
        *border_options,
        "-quality", f"{resize_options.quality}",
        str(target_file),
    ]
    # fmt: on


def convert_tiff_to_jpeg(
    file: EditedFile,
    locations: ProjectLocations,
    resize_options: ResizeOptions,
    verbose: bool,
) -> list[str]:
    source_file = file.source_file
    target_file = locations.export_dir / f"{file.export_name}.{EXPORT_FORMAT}"
    magick = build_magick_command(source_file, target_file, resize_options)

    if verbose:
        print()
        print(shlex.join(magick))
    magick_process = subprocess.run(magick, check=False)
    if magick_process.returncode != 0 or not target_file.is_file():
        return [f"Could not convert {source_file.name} to {target_file.name}"]
    return []


def normalize_exiv2_command(line: str) -> str:
    """
    Normalize one line of 'exiv2 -PVk' output to "set <key> <type> <value>":
    - 'exiv2 -PVk' pads the key and type to fixed-width columns
    - values can have trailing whitespace, which 'exiv2 -m' does not accept
      (workaround for https://github.com/Exiv2/exiv2/issues/2836)
    Whitespace inside the value is kept as is. Lines that are not 'set'
    commands (e.g. continuations of multi-line values) are only stripped.
    """
    line = line.strip()
    parts = line.split(maxsplit=3)
    if len(parts) < 3 or parts[0] != "set":
        return line
    return " ".join(parts)


def join_exiv2_print_lines(lines: list[str]) -> list[str]:
    """
    'exiv2 -PVk' prints multi-line values as-is, so a value containing a
    newline spills onto following lines that are not valid 'exiv2 -m'
    commands. Join such continuation lines to the preceding 'set' command.
    """
    commands: list[str] = []
    for line in lines:
        line = normalize_exiv2_command(line)
        if not line:
            continue
        if line.startswith("set ") or not commands:
            commands.append(line)
        else:
            commands[-1] = f"{commands[-1]} {line}"
    return commands


def exiv2_command_key(command: str) -> str:
    parts = command.split()
    return parts[1] if len(parts) > 1 else command


def print_exiv2_error(process: subprocess.CompletedProcess[str], verbose: bool) -> None:
    if verbose and process.stderr:
        print(process.stderr.rstrip(), file=sys.stderr)


def is_metadata_source_for(file_name: str, base_name: str) -> bool:
    """
    Whether a file can provide metadata for edits of photo 'base_name':
    "X.nef", "X.jpg" or "X-Enhanced-NR.dng" can, for base name "X";
    "X10.nef" (another photo) and "X.nef.xmp" (a sidecar) cannot.
    Names are compared literally: "[", "?" or "*" in them are not wildcards.
    """
    path = Path(file_name)
    if path.suffix.lower() in SIDECAR_EXTENSIONS:
        return False
    return split_name_suffixes(path.stem)[0] == base_name


def find_metadata_source(file: EditedFile, locations: ProjectLocations) -> Path | None:
    # prefer OOC JPEG as metadata source, fall back to RAW or enhanced DNG,
    # in 0_RAW first, then in the project directory
    ooc_file = locations.raw_dir / f"{file.metadata_source_name}.{OOC_FORMAT}"
    if ooc_file.is_file():
        return ooc_file
    for directory in (locations.raw_dir, locations.project_dir):
        candidates = sorted(
            f
            for f in directory.iterdir()
            if f.is_file() and is_metadata_source_for(f.name, file.metadata_source_name)
        )
        if candidates:
            return candidates[0]
    return None


def copy_metadata(
    file: EditedFile,
    locations: ProjectLocations,
    metadata_options: MetadataOptions,
    verbose: bool,
    run: Runner = subprocess.run,
) -> list[str]:
    """'run' runs exiv2; it can be replaced in tests"""
    target_file = locations.export_dir / f"{file.export_name}.{EXPORT_FORMAT}"
    source_file = find_metadata_source(file, locations)
    if source_file is None:
        return [f'No "{file.metadata_source_name}.*" file found to copy metadata from']

    exiv2_cleanup = ["exiv2", "rm", str(target_file)]

    if verbose:
        print()
        print(shlex.join(exiv2_cleanup))
    exiv2_cleanup_process = run(exiv2_cleanup, **EXIV2_RUN_OPTIONS)
    if exiv2_cleanup_process.returncode != 0:
        print_exiv2_error(exiv2_cleanup_process, verbose)
        return [f"Could not clean metadata for {target_file.name}"]

    exiv2_tags_options: list[str] = []
    for x in EXIF_TAGS:
        exiv2_tags_options.extend(["-K", x])
    exiv2_export = ["exiv2", "-PVk", *exiv2_tags_options, str(source_file)]

    if verbose:
        print()
        print(shlex.join(exiv2_export))
    exiv2_export_process = run(exiv2_export, **EXIV2_RUN_OPTIONS)
    if exiv2_export_process.returncode != 0:
        print_exiv2_error(exiv2_export_process, verbose)
        return [f"Could not get metadata from {source_file.name}"]

    exif_tags = append_metadata_overrides(
        join_exiv2_print_lines(exiv2_export_process.stdout.splitlines()),
        metadata_options,
    )
    if not exif_tags:
        return []

    exiv2_import_input = "\n".join(exif_tags)

    exiv2_import = ["exiv2", "-m-", str(target_file)]
    if verbose:
        print()
        # quoted 'EOF': the shell passes the here-document through as-is
        print(f"{shlex.join(exiv2_import)} <<'EOF'")
        print(exiv2_import_input)
        print("EOF")
    exiv2_import_process = run(
        exiv2_import, input=exiv2_import_input, **EXIV2_RUN_OPTIONS
    )
    if exiv2_import_process.returncode == 0:
        return []

    # exiv2 rejects the whole command file if any command is invalid,
    # so retry tag by tag to set as much metadata as possible
    print_exiv2_error(exiv2_import_process, verbose)
    if verbose:
        print()
        print("Bulk metadata import failed, retrying tag by tag")

    failed_keys: list[str] = []
    for command in exif_tags:
        exiv2_set = ["exiv2", "-M", command, str(target_file)]
        if verbose:
            print(shlex.join(exiv2_set))
        exiv2_set_process = run(exiv2_set, **EXIV2_RUN_OPTIONS)
        if exiv2_set_process.returncode != 0:
            print_exiv2_error(exiv2_set_process, verbose)
            failed_keys.append(exiv2_command_key(command))

    return [f"Could not set {key}" for key in failed_keys]


def process_for_sharing(
    locations: ProjectLocations,
    resize_options: ResizeOptions,
    metadata_options: MetadataOptions,
    verbose: bool,
) -> int:
    print(f'PROJECT        : "{locations.project_dir}"')
    print(f'RAW            : "{locations.raw_dir}"')
    print(f'EDIT           : "{locations.edit_dir}"')
    print(f'EXPORT         : "{locations.export_dir}"')
    print("---------------")
    print(
        f"Size           : {resize_options.image_width}x{resize_options.image_height}"
    )
    border_size = (
        f"{resize_options.border.size_percent:g}% of long edge"
        if resize_options.border
        else "None"
    )
    print(f"Border         : {border_size}")
    print(f"EXIF overrides : {metadata_options.overrides_file or 'None'}")
    print("=" * 80)

    tiff_files, warnings = get_edited_files(locations.edit_dir)
    sys.stdout.flush()
    for name, w in warnings:
        print(f"⚠️ {name}: {w}", file=sys.stderr)

    for f in tiff_files:
        if verbose:
            print("---")
        print(f.source_file.name, flush=True)
        file_warnings = convert_tiff_to_jpeg(f, locations, resize_options, verbose)
        if not file_warnings:
            file_warnings = copy_metadata(f, locations, metadata_options, verbose)
        sys.stdout.flush()
        for w in file_warnings:
            print(f"{INDENT}⚠️ {w}", file=sys.stderr)
            warnings.append((f.source_file.name, w))
        if verbose:
            print()
    count = len(tiff_files)
    if verbose and count > 0:
        print("---")

    summary = f"{count} {pluralize('file', count)}"
    if warnings:
        summary += f", {len(warnings)} {pluralize('warning', len(warnings))}"
    print(f"Done ({summary})", flush=True)
    for name, w in warnings:
        print(f"⚠️ {name}: {w}", file=sys.stderr)

    return len(warnings)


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
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--size",
        type=str,
        choices=SIZE_PRESETS.keys(),
        help="exported image size",
        default="large",
    )
    parser.add_argument(
        "--border",
        type=str,
        choices=BORDER_PRESETS.keys(),
        help="border size",
        default="medium",
    )
    parser.add_argument("--exif", type=Path, help="EXIF override rules file")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print commands to be executed",
    )

    args = parser.parse_args()

    try:
        check_required_tools()
        locations = get_project_locations()
        resize_options = get_resize_options(args.size, args.border)
        metadata_options = get_metadata_options(args.exif)

        warnings_count = process_for_sharing(
            locations, resize_options, metadata_options, args.verbose
        )
    except (ApplicationError, OSError) as e:
        sys.stdout.flush()
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CODE_ERROR
    except KeyboardInterrupt:
        return 130

    return EXIT_CODE_WARNINGS if warnings_count else 0


if __name__ == "__main__":
    sys.exit(main())
