# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

A collection of three standalone Python CLI scripts for managing a personal photography library. The scripts need Python 3.12+, the standard library and two external tools only; they share no code and are not packaged. `pyproject.toml` exists only for development tooling (uv, pytest, ruff).

## Development

```bash
uv run pytest                 # all tests
uv run pytest -m "not tools"  # skip tests that need exiv2 / ImageMagick
uv run ruff check .
uv run ruff format .
```

- Script file names are hyphenated, so tests import them with `load_script()` from `tests/conftest.py`.
- Test data is generated during the test run (no committed fixtures): plain files in `tmp_path`, images via `magick`, EXIF via `exiv2`. Tests needing those tools are marked `tools` and skipped when the tools are missing.
- Keep logic in small pure functions that can be unit-tested without the filesystem or external tools (e.g. `normalize_exiv2_command`, `split_name_suffixes`, `plan_renames`, `readonly_mode`). Code that runs `exiv2` takes a replaceable callable (`read_datetime`, `run`) so tests can substitute a fake.
- Cover known edge cases with unit tests.

## External Tool Dependencies

- **exiv2** — reads and writes EXIF metadata (`rename-raw-photos.py`, `process-photos-for-export.py`)
- **ImageMagick** (`magick`) — resizes images and adds borders (`process-photos-for-export.py`)

## Running the Scripts

All scripts are executable and run directly. They must be run from the correct working directory:

```bash
# Run from inside a PROJECT directory (the one containing 0_RAW/, 1_EDIT/, 2_EXPORT/)
rename-raw-photos.py
process-photos-for-export.py --size medium --border medium --exif ../exif-voigtlander.json

# Run from anywhere, pass library path as argument
cleanup-photo-library.py $HOME/Pictures/Library
cleanup-photo-library.py $HOME/Pictures/Library --dry-run
```

## Library Structure

Scripts assume this directory layout:

```
LIBRARY/
    YYYY-MM-DD <Description>/     # project directory
        0_RAW/                    # camera files, renamed to YYYYMMDD_hhmm_nnnn.ext
        1_EDIT/                   # full-size TIFFs exported from editing app
        2_EXPORT/                 # final JPEGs produced by process-photos-for-export.py
        yyyymmdd_hhmm_nnnn.raw    # selects copied from 0_RAW for editing
```

## Script Responsibilities

**`rename-raw-photos.py`** — renames files in `0_RAW/` in-place. Extracts `DateTimeOriginal` from EXIF via `exiv2`, takes the last 4 digits of the original filename as the camera-assigned image number (`0000` with a warning if there are none), produces `YYYYMMDD_hhmm_NNNN.ext` (extension lowercased). Best effort: a file without a readable EXIF timestamp, or whose new name clashes with an existing file or another file's new name, is skipped with a warning (exit code 3); the other files are still renamed. Must be run from the project directory.

**`process-photos-for-export.py`** — converts TIFFs from `1_EDIT/` to JPEGs in `2_EXPORT/`. Pipeline: resize with ImageMagick → add border (sizes are percentages of the resized image's long edge, computed inside the `magick` call via `-set option:…` + `%[fx:…]`) → strip EXIF → copy a curated subset of EXIF tags from the matching OOC JPEG or RAW → apply override rules. Edited files that would map to the same JPEG are skipped with a warning (exit code 3). Must be run from the project directory. Falls back to `~/Pictures/Library/exif.json` if `--exif` is not specified.

**`cleanup-photo-library.py`** — walks the library tree (detecting project dirs by presence of `0_RAW`/`1_EDIT`/`2_EXPORT` subdirs), then optionally: removes `._*` dot files, removes `1_EDIT` contents, removes `2_EXPORT` contents, replaces select files in the project root with hard links to matching files in `0_RAW` (verified by size, then MD5), and fixes file permissions (raw files read-only, sidecar `.xmp`/`.fpxmp`/`.rrdata` files `644`, executable bit stripped). Has `--dry-run` mode. Errors for individual files are reported and processing continues (per-file `Failures` collector); affected projects are listed at the end (exit code 1).

## EXIF Override Rules (`exif-voigtlander.json`)

JSON format: a `rules` array where each rule has an optional `pattern` (tag + regex value to match against existing EXIF) and a `tags` array of tags to set. Rules without a pattern always apply. Tag names and value types follow `exiv2` conventions. The included file maps TTArtisan M-Z 6-bit adapter lens identifiers ("Leica M XXmm") to correct Voigtlander lens metadata.
