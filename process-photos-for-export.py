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
    2_EXPORT/

This script will convert TIFFs from 1_EDIT to JPEGs and put them
into 2_EXPORT (".tif" and ".tiff" extensions are treated the same,
"_edited" filename suffix is ignored):
    2_EXPORT/
        file1.jpg
        file1-BW.jpg
        file2.jpg

* Exported files are rescaled to fit small/medium/large export size,
    converted to JPEG [--size large|medium|small] (default=large)
* White border is added, sized as a percentage of the resized image's
    long edge [--border large|medium|small|none] (default=medium)
* Basic EXIF metadata is copied from raw / OOC JPEG files to resulting JPEGs
* EXIF data can be modified using
    [--exif <overrides rules file>] (default=None)

Script requires following tools to be installed:

* Imagemagick (`brew install imagemagick`)
* Exiv2 (`brew install exiv2`)
* Python, obviously (`brew install python`)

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
import copy
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

OOC_FORMAT = "jpg"
EDIT_FORMATS = ["tif", "tiff"]
EDIT_SUFFIX = "_edited"
EXPORT_FORMAT = "jpg"

INDENT = "  "

EXIT_CODE_WARNINGS = 2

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


class ArgumentError(Exception):
    pass


class ApplicationError(Exception):
    pass


@dataclass
class ProjectLocations:
    project_dir: Path
    raw_dir: Path
    edit_dir: Path
    export_dir: Path


@dataclass
class EditedFile:
    source_file: Path
    name: str


@dataclass
class BorderSeparatorOptions:
    """Sizes are percentages of the resized image's long edge"""

    color: str
    size_percent: float


@dataclass
class BorderOptions:
    """Sizes are percentages of the resized image's long edge"""

    color: str
    size_percent: float
    bottom_padding_percent: float
    separators: list[BorderSeparatorOptions]


@dataclass
class ResizeOptions:
    image_width: int
    image_height: int
    border: BorderOptions
    quality: int


@dataclass
class ExifTag:
    key: str
    value: str
    value_type: str = "Ascii"


@dataclass
class MetadataOptions:
    overrides_file: Path | None


@dataclass
class MetadataOverrideRule:
    pattern: ExifTag
    tags: list[ExifTag]


@dataclass
class ExportOptions:
    resize: ResizeOptions
    metadata: MetadataOptions


def pluralize(word, count):
    return word if count == 1 else f"{word}s"


def get_border_options(size: str) -> BorderOptions:
    match size:
        case "large":
            return BorderOptions(
                BORDER_COLOR,
                5.0,
                1.0,
                [
                    BorderSeparatorOptions(BORDER_SEPARATOR_LIGHT_COLOR, 0.1),
                    BorderSeparatorOptions(BORDER_SEPARATOR_DARK_COLOR, 0.1),
                ],
            )
        case "medium":
            return BorderOptions(
                BORDER_COLOR,
                1.5,
                0,
                [
                    BorderSeparatorOptions(BORDER_SEPARATOR_LIGHT_COLOR, 0.075),
                    BorderSeparatorOptions(BORDER_SEPARATOR_DARK_COLOR, 0.075),
                ],
            )
        case "small":
            return BorderOptions(
                BORDER_COLOR,
                0.05,
                0,
                [
                    BorderSeparatorOptions(BORDER_SEPARATOR_LIGHT_COLOR, 0.025),
                    BorderSeparatorOptions(BORDER_SEPARATOR_DARK_COLOR, 0.025),
                ],
            )
        case "none":
            return None
        case _:
            raise ArgumentError(f"Border option '{size}' is not supported")


def get_resize_options(size: str, border: BorderOptions) -> ResizeOptions:
    match size:
        case "x-large":
            return ResizeOptions(
                6000,
                4500,
                border,
                99,
            )
        case "large":
            return ResizeOptions(
                4000,
                3500,
                border,
                99,
            )
        case "medium":
            return ResizeOptions(
                2000,
                1500,
                border,
                97,
            )
        case "small":
            return ResizeOptions(
                900,
                800,
                border,
                95,
            )
        case _:
            raise ArgumentError(f"Resize option '{size}' is not supported")


def get_metadata_options(overrides_rules_file: str):
    return MetadataOptions(Path(overrides_rules_file) if overrides_rules_file else None)


def map_exif_tag_from_json(tag_json: object) -> ExifTag:
    return ExifTag(
        tag_json["tag"],
        tag_json["value"],
        tag_json["value_type"] if "value_type" in tag_json else "Ascii",
    )


def map_exif_override_rule_from_json(rule_json: object) -> MetadataOverrideRule:
    return MetadataOverrideRule(
        (
            map_exif_tag_from_json(rule_json["pattern"])
            if "pattern" in rule_json
            else None
        ),
        [map_exif_tag_from_json(x) for x in rule_json["tags"]],
    )


def get_metadata_override_rules(rules_file: Path) -> list[MetadataOverrideRule]:
    if rules_file.is_file():
        rules_json = json.loads(rules_file.read_text())
        return [map_exif_override_rule_from_json(x) for x in rules_json["rules"]]
    else:
        return []


def rule_match(exif_tags: list[str], rule: MetadataOverrideRule) -> bool:
    if rule.pattern:
        k = rule.pattern.key.replace(".", "\\.")
        v = rule.pattern.value
        p = re.compile(f".*{k}.*{v}.*", re.IGNORECASE)
        return next((True for t in exif_tags if p.match(t)), False)
    else:
        return True


def append_metadata_overrides(exif_tags: list[str], metadata_options: MetadataOptions):
    rules = get_metadata_override_rules(metadata_options.overrides_file)
    if rules:
        new_tags = copy.deepcopy(exif_tags)
        for rule in rules:
            if rule_match(exif_tags, rule):
                for t in rule.tags:
                    new_tags.extend([f"set {t.key} {t.value_type} {t.value}"])
        return new_tags
    else:
        return exif_tags


def get_project_locations() -> ProjectLocations:
    project_dir = Path.cwd()

    raw_dir = project_dir / "0_RAW"
    edit_dir = project_dir / "1_EDIT"
    export_dir = project_dir / "2_EXPORT"

    if not raw_dir.is_dir():
        raise ApplicationError(f'Raw images directory not found: "{raw_dir}"')

    if not edit_dir.is_dir():
        raise ApplicationError(f'Edited images directory not found: "{edit_dir}"')

    if not export_dir.is_dir():
        export_dir.mkdir()
        if not export_dir.is_dir():
            raise ApplicationError(
                f'Exported images directory not found: "{export_dir}"'
            )

    return ProjectLocations(project_dir, raw_dir, edit_dir, export_dir)


def get_edited_files(edit_dir: Path) -> list[EditedFile]:
    files_by_name: dict[str, list[Path]] = {}
    for ext in EDIT_FORMATS:
        for f in edit_dir.glob(f"*.{ext}"):
            name = f.stem.removesuffix(EDIT_SUFFIX)
            files_by_name.setdefault(name, []).append(f)

    if not files_by_name:
        patterns = ", ".join(f'"*.{ext}"' for ext in EDIT_FORMATS)
        raise ApplicationError(f'No {patterns} files found in "{edit_dir}"')

    conflicts = {n: fs for n, fs in files_by_name.items() if len(fs) > 1}
    if conflicts:
        details = "; ".join(
            ", ".join(f'"{f.name}"' for f in sorted(fs))
            for _, fs in sorted(conflicts.items())
        )
        raise ApplicationError(f"Ambiguous edited files: {details}")

    return [EditedFile(fs[0], n) for n, fs in sorted(files_by_name.items())]


def border_size_fx(percent: float, min_size: int) -> str:
    """ImageMagick expression for a size as a percentage of the long edge"""
    return f"%[fx:max({min_size},round(max(w,h)*{percent:g}/100))]"


def convert_tiff_to_jpeg(
    file: EditedFile,
    locations: ProjectLocations,
    resize_options: ResizeOptions,
    verbose: bool,
) -> list[str]:
    target_normalized_name = file.name.removesuffix("-Enhanced-NR")

    source_file = file.source_file
    target_file = locations.export_dir / f"{target_normalized_name}.{EXPORT_FORMAT}"

    # fmt: off
    border_options = []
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
            "-set", "option:border_size", border_size_fx(b.size_percent, 1),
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

    magick = [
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

    if verbose:
        print()
        print(" ".join(magick))
    magick_process = subprocess.run(magick, check=False)
    if magick_process.returncode != 0 or not target_file.is_file():
        return [f"Could not convert {source_file.name} to {target_file.name}"]
    return []


def join_exiv2_print_lines(lines: list[str]) -> list[str]:
    """
    'exiv2 -PVk' prints multi-line values as-is, so a value containing a
    newline spills onto following lines that are not valid 'exiv2 -m'
    commands. Join such continuation lines to the preceding 'set' command.
    """
    commands = []
    for line in lines:
        # '.strip()' is a workaround for https://github.com/Exiv2/exiv2/issues/2836
        line = line.strip()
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


def print_exiv2_error(process: subprocess.CompletedProcess, verbose: bool):
    if verbose and process.stderr:
        print(process.stderr.rstrip(), file=sys.stderr)


def copy_metadata(
    file: EditedFile,
    locations: ProjectLocations,
    metadata_options: MetadataOptions,
    verbose: bool,
) -> list[str]:
    source_normalized_name = file.name.removesuffix("-BW").removesuffix(
        "-Enhanced-NR"
    )
    target_normalized_name = file.name.removesuffix("-Enhanced-NR")

    source_file = locations.raw_dir / f"{source_normalized_name}.{OOC_FORMAT}"
    target_file = locations.export_dir / f"{target_normalized_name}.{EXPORT_FORMAT}"

    # prefer OOC JPEG as metadata source, fall back to RAW or enhanced DNG
    if not source_file.is_file():
        pattern = f"{source_normalized_name}*.*"
        matching_raw_files = sorted(locations.raw_dir.glob(pattern))
        if not any(matching_raw_files):
            matching_raw_files = sorted(locations.project_dir.glob(pattern))
            if not any(matching_raw_files):
                return [f'No "{pattern}" files found to copy metadata from']
        source_file = matching_raw_files[0]

    exiv2_cleanup = ["exiv2", "rm", str(target_file)]

    if verbose:
        print()
        print(" ".join(exiv2_cleanup))
    exiv2_cleanup_process = subprocess.run(
        exiv2_cleanup, capture_output=True, text=True, check=False
    )
    if exiv2_cleanup_process.returncode != 0:
        print_exiv2_error(exiv2_cleanup_process, verbose)
        return [f"Could not clean metadata for {target_file.name}"]

    exiv2_tags_options = []
    for x in EXIF_TAGS:
        exiv2_tags_options.extend(["-K", x])
    exiv2_export = ["exiv2", "-PVk", *exiv2_tags_options, str(source_file)]

    if verbose:
        print()
        print(" ".join(exiv2_export))
    exiv2_export_process = subprocess.run(
        exiv2_export, capture_output=True, encoding="utf-8", check=False
    )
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

    if verbose:
        print()
        print(f"exiv2 -m- {target_file} <<EOF")
        print(exiv2_import_input)
        print("EOF")
    exiv2_import = ["exiv2", "-m-", str(target_file)]
    exiv2_import_process = subprocess.run(
        exiv2_import,
        input=exiv2_import_input,
        capture_output=True,
        text=True,
        check=False,
    )
    if exiv2_import_process.returncode == 0:
        return []

    # exiv2 rejects the whole command file if any command is invalid,
    # so retry tag by tag to set as much metadata as possible
    print_exiv2_error(exiv2_import_process, verbose)
    if verbose:
        print()
        print("Bulk metadata import failed, retrying tag by tag")

    failed_keys = []
    for command in exif_tags:
        exiv2_set = ["exiv2", "-M", command, str(target_file)]
        if verbose:
            print(f"exiv2 -M '{command}' {target_file}")
        exiv2_set_process = subprocess.run(
            exiv2_set, capture_output=True, text=True, check=False
        )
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
    if not metadata_options.overrides_file:
        default_exif_json = Path.home() / "Pictures" / "Library" / "exif.json"
        if default_exif_json.is_file():
            metadata_options.overrides_file = default_exif_json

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

    tiff_files = get_edited_files(locations.edit_dir)

    warnings: list[tuple[str, str]] = []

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


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--size",
        type=str,
        choices=["x-large", "large", "medium", "small"],
        help="exported image size",
        default="large",
    )
    parser.add_argument(
        "--border",
        type=str,
        choices=["large", "medium", "small", "none"],
        help="border size",
        default="medium",
    )
    parser.add_argument("--exif", type=str, help="EXIF override rules file")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print commands to be executed",
    )

    args = parser.parse_args()

    locations = get_project_locations()
    border_options = get_border_options(args.border)
    resize_options = get_resize_options(args.size, border_options)
    metadata_options = get_metadata_options(args.exif)

    warnings_count = process_for_sharing(
        locations, resize_options, metadata_options, args.verbose
    )
    if warnings_count:
        sys.exit(EXIT_CODE_WARNINGS)
