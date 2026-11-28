import dataclasses
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import (
    assert_configure_output,
    grey_levels,
    image_size,
    load_script,
    make_image,
    read_exif,
    requires_tools,
    run_script,
    set_exif,
    undecodable_path,
)

export = load_script("process-photos-for-export.py")


@pytest.fixture(autouse=True)
def no_default_exif_overrides(tmp_path: Path, monkeypatch) -> None:
    """Never pick up the real ~/Pictures/Library/exif.json"""
    monkeypatch.setattr(
        export, "DEFAULT_EXIF_OVERRIDES_FILE", tmp_path / "no-default-exif.json"
    )


def rules(*rules_json: dict) -> list:
    return export.parse_metadata_override_rules(
        json.dumps({"rules": list(rules_json)}), "test rules"
    )


LENS_RULE = {
    "pattern": {"tag": "Exif.Photo.LensModel", "value": "Leica M 35mm"},
    "tags": [
        {"tag": "Exif.Photo.LensMake", "value": "Voigtlander"},
        {"tag": "Exif.Photo.LensModel", "value": "Voigtlander 35mm f1.5 Nokton VM"},
    ],
}
ARTIST_RULE = {"tags": [{"tag": "Exif.Image.Artist", "value": "Jane Doe"}]}


class TestNormalizeExiv2Command:
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            # 'exiv2 -PVk' pads the key and type columns
            (
                "set Exif.Photo.FNumber                           Rational   28/10",
                "set Exif.Photo.FNumber Rational 28/10",
            ),
            # trailing whitespace (https://github.com/Exiv2/exiv2/issues/2836)
            (
                "set Exif.Image.Make  Ascii  Leica Camera AG   ",
                "set Exif.Image.Make Ascii Leica Camera AG",
            ),
            (
                "set Exif.Image.Make Ascii Leica\t\r\n",
                "set Exif.Image.Make Ascii Leica",
            ),
            # whitespace inside a value is significant
            (
                "set Exif.Image.Artist     Ascii    Jane  Doe",
                "set Exif.Image.Artist Ascii Jane  Doe",
            ),
            (
                "set Exif.Photo.LensSpecification  Rational  350/10 350/10 150/100",
                "set Exif.Photo.LensSpecification Rational 350/10 350/10 150/100",
            ),
            ("  set Exif.Image.Make Ascii Leica", "set Exif.Image.Make Ascii Leica"),
            ("set Exif.Image.Make   Ascii", "set Exif.Image.Make Ascii"),
            # continuation lines of multi-line values are only stripped
            ("  second  line  ", "second  line"),
            ("", ""),
            ("   ", ""),
        ],
    )
    def test_normalize(self, line: str, expected: str) -> None:
        assert export.normalize_exiv2_command(line) == expected


class TestJoinExiv2PrintLines:
    def test_joins_multi_line_values(self) -> None:
        lines = [
            "set Exif.Image.ImageDescription                  Ascii      line one",
            "line two",
            "set Exif.Image.Make                              Ascii      Leica",
        ]
        assert export.join_exiv2_print_lines(lines) == [
            "set Exif.Image.ImageDescription Ascii line one line two",
            "set Exif.Image.Make Ascii Leica",
        ]

    def test_skips_blank_lines(self) -> None:
        lines = ["", "set Exif.Image.Make Ascii Leica  ", "   "]
        assert export.join_exiv2_print_lines(lines) == [
            "set Exif.Image.Make Ascii Leica"
        ]

    def test_no_output(self) -> None:
        assert export.join_exiv2_print_lines([]) == []


@pytest.mark.parametrize(
    ("command", "key"),
    [
        ("set Exif.Image.Make Ascii Leica", "Exif.Image.Make"),
        ("unexpected", "unexpected"),
    ],
)
def test_exiv2_command_key(command: str, key: str) -> None:
    assert export.exiv2_command_key(command) == key


class TestNameSuffixes:
    @pytest.mark.parametrize(
        ("stem", "base", "variants"),
        [
            ("20240501_1020_1234", "20240501_1020_1234", []),
            ("file1-BW", "file1", ["-BW"]),
            ("file2_edited", "file2", []),
            ("file3-Enhanced-NR", "file3", []),
            ("X-Enhanced-NR_edited", "X", []),
            ("X_edited-Enhanced-NR", "X", []),
            ("X-BW-Enhanced-NR", "X", ["-BW"]),
            ("X-Enhanced-NR-BW_edited", "X", ["-BW"]),
            ("X-BW-BW", "X", ["-BW", "-BW"]),
            ("X-bw", "X-bw", []),  # suffixes are case-sensitive
            # never strip the whole name
            ("-BW", "-BW", []),
            ("_edited", "_edited", []),
        ],
    )
    def test_split_name_suffixes(
        self, stem: str, base: str, variants: list[str]
    ) -> None:
        assert export.split_name_suffixes(stem) == (base, variants)

    @pytest.mark.parametrize(
        ("file_name", "export_name", "metadata_source_name"),
        [
            ("X.tif", "X", "X"),
            ("X_edited.tiff", "X", "X"),
            ("X-BW.tif", "X-BW", "X"),
            ("X-Enhanced-NR-BW.tif", "X-BW", "X"),
        ],
    )
    def test_get_edited_file(
        self, file_name: str, export_name: str, metadata_source_name: str
    ) -> None:
        edited_file = export.get_edited_file(Path("1_EDIT") / file_name)
        assert edited_file.source_file == Path("1_EDIT") / file_name
        assert edited_file.export_name == export_name
        assert edited_file.metadata_source_name == metadata_source_name


class TestSelectEditedFiles:
    def test_sorted_by_export_name(self) -> None:
        files = [Path("b.tif"), Path("a-BW.tif"), Path("a_edited.tiff")]
        selected, warnings = export.select_edited_files(files)
        assert [f.export_name for f in selected] == ["a", "a-BW", "b"]
        assert warnings == []

    def test_files_exported_to_the_same_jpeg_are_skipped(self) -> None:
        files = [Path("X.tif"), Path("X-Enhanced-NR.tiff"), Path("Y.tif")]
        selected, warnings = export.select_edited_files(files)
        assert [f.export_name for f in selected] == ["Y"]
        assert warnings == [
            (
                "X-Enhanced-NR.tiff",
                'not exported, "X.tif" would also be exported to "X.jpg"',
            ),
            (
                "X.tif",
                'not exported, "X-Enhanced-NR.tiff" would also be exported to "X.jpg"',
            ),
        ]

    def test_no_edited_files(self, tmp_path: Path) -> None:
        (tmp_path / "X.jpg").touch()
        with pytest.raises(export.ApplicationError, match=r"No .* files found"):
            export.get_edited_files(tmp_path)


class TestOverrideRules:
    def test_parse(self) -> None:
        [lens_rule, artist_rule] = rules(LENS_RULE, ARTIST_RULE)
        # compiled once, when the rules are loaded
        assert isinstance(lens_rule.pattern, re.Pattern)
        assert lens_rule.tags[0] == export.ExifTag(
            "Exif.Photo.LensMake", "Voigtlander", "Ascii"
        )
        assert artist_rule.pattern is None

    def test_value_type(self) -> None:
        [rule] = rules(
            {
                "tags": [
                    {
                        "tag": "Exif.Photo.FNumber",
                        "value": "28/10",
                        "value_type": "Rational",
                    }
                ]
            }
        )
        assert rule.tags[0].value_type == "Rational"

    @pytest.mark.parametrize(
        ("rules_text", "message"),
        [
            ("{", "Could not read"),
            ("[]", "Invalid"),
            ('{"rules": [{"tags": [{"value": "x"}]}]}', "KeyError: 'tag'"),
            ('{"rules": ["not a rule"]}', "Invalid"),
            ('{"rules": [{"tags": ["not a tag"]}]}', "Invalid"),
            (
                '{"rules": [{"pattern": {"tag": "Exif.Photo.LensModel",'
                ' "value": "Leica (M"}, "tags": []}]}',
                "Exif.Photo.LensModel pattern 'Leica \\(M'",
            ),
        ],
    )
    def test_invalid_rules(self, rules_text: str, message: str) -> None:
        with pytest.raises(export.ApplicationError, match=message) as e:
            export.parse_metadata_override_rules(rules_text, "exif.json")
        assert '"exif.json"' in str(e.value)

    @pytest.mark.parametrize(
        ("tag_json", "message"),
        [
            ({"tag": "Exif.Image.Artist", "value": "a\u0000b"}, "line breaks or NUL"),
            ({"tag": "Exif.Image.Artist", "value": "line\none"}, "line breaks or NUL"),
            ({"tag": "Exif.Image.Artist", "value": "a\ud800"}, "not valid text"),
            ({"tag": "Exif.Image.Artist", "value": 5}, "must be a string"),
            ({"tag": "Exif.Image Artist", "value": "x"}, "tag must be a single word"),
            ({"tag": "", "value": "x"}, "tag must be a single word"),
            (
                {"tag": "Exif.Image.Artist", "value": "x", "value_type": ""},
                "value_type must be a single word",
            ),
        ],
    )
    def test_invalid_tags(self, tag_json: dict, message: str) -> None:
        rules_text = json.dumps({"rules": [{"tags": [tag_json]}]})
        with pytest.raises(export.ApplicationError, match=message):
            export.parse_metadata_override_rules(rules_text, "exif.json")

    def test_tags_that_are_not_utf8_are_accepted(self) -> None:
        # as read from exiv2 output with 'surrogateescape' (Latin-1 "é")
        [rule] = rules({"tags": [{"tag": "Exif.Image.Artist", "value": "Jos\udce9"}]})
        assert rule.tags[0].value == "Jos\udce9"

    @pytest.mark.parametrize(
        ("tag", "matches"),
        [
            ("set Exif.Photo.LensModel Ascii Leica M 35mm f/1.4", True),
            ("set Exif.Photo.LensModel Ascii LEICA M 35MM", True),  # ignores case
            ("set Exif.Photo.LensModel Ascii Leica M 28mm", False),
            ("set Exif.Photo.LensMake Ascii Leica M 35mm", False),
            # the dots in the key are not regular expression wildcards
            ("set ExifXPhotoXLensModel Ascii Leica M 35mm", False),
        ],
    )
    def test_rule_match(self, tag: str, matches: bool) -> None:
        [rule] = rules(LENS_RULE)
        assert export.rule_match([tag], rule) is matches

    def test_pattern_value_is_a_regular_expression(self) -> None:
        [rule] = rules(
            {
                "pattern": {"tag": "Exif.Photo.LensModel", "value": "M (28|35)mm"},
                "tags": [],
            }
        )
        assert export.rule_match(["set Exif.Photo.LensModel Ascii Leica M 28mm"], rule)

    def test_append_metadata_overrides(self) -> None:
        options = export.MetadataOptions(None, rules(LENS_RULE, ARTIST_RULE))
        tags = [
            "set Exif.Photo.LensModel Ascii Leica M 35mm",
            "set Exif.Photo.FNumber Rational 28/10",
        ]
        assert export.append_metadata_overrides(tags, options) == [
            *tags,
            "set Exif.Photo.LensMake Ascii Voigtlander",
            "set Exif.Photo.LensModel Ascii Voigtlander 35mm f1.5 Nokton VM",
            "set Exif.Image.Artist Ascii Jane Doe",
        ]

    def test_overrides_do_not_trigger_other_rules(self) -> None:
        sets_leica_lens = {
            "tags": [{"tag": "Exif.Photo.LensModel", "value": "Leica M 35mm"}]
        }
        options = export.MetadataOptions(None, rules(sets_leica_lens, LENS_RULE))
        assert export.append_metadata_overrides([], options) == [
            "set Exif.Photo.LensModel Ascii Leica M 35mm"
        ]


class TestGetMetadataOptions:
    def test_explicit_file(self, tmp_path: Path) -> None:
        rules_file = tmp_path / "exif.json"
        rules_file.write_text(json.dumps({"rules": [ARTIST_RULE]}))
        options = export.get_metadata_options(rules_file)
        assert options.overrides_file == rules_file
        assert len(options.override_rules) == 1

    def test_explicit_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(export.ApplicationError, match="not found"):
            export.get_metadata_options(tmp_path / "typo.json")

    def test_default_file(self, tmp_path: Path, monkeypatch) -> None:
        default_file = tmp_path / "exif.json"
        default_file.write_text(json.dumps({"rules": [ARTIST_RULE]}))
        monkeypatch.setattr(export, "DEFAULT_EXIF_OVERRIDES_FILE", default_file)
        assert export.get_metadata_options(None).overrides_file == default_file

    def test_no_file(self) -> None:
        assert export.get_metadata_options(None) == export.MetadataOptions(None, [])


class TestPresets:
    def test_resize_options(self) -> None:
        options = export.get_resize_options("medium", "large")
        assert (options.image_width, options.image_height) == (2000, 1500)
        assert options.border == export.BORDER_PRESETS["large"]

    def test_no_border(self) -> None:
        assert export.get_resize_options("small", "none").border is None

    def test_small_border_is_a_hairline(self) -> None:
        assert export.BORDER_PRESETS["small"].max_size_px == 2

    def test_presets_are_not_modified(self) -> None:
        export.get_resize_options("large", "small")
        assert export.SIZE_PRESETS["large"].border is None

    def test_invalid_choice(self, monkeypatch) -> None:
        monkeypatch.setattr(
            sys, "argv", ["process-photos-for-export.py", "--size", "huge"]
        )
        with pytest.raises(SystemExit) as e:
            export.main()
        assert e.value.code == 2


class TestMagickCommand:
    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            ((1.5, 1), "%[fx:max(1,round(max(w,h)*1.5/100))]"),
            ((0.05, 1, 2), "%[fx:min(2,max(1,round(max(w,h)*0.05/100)))]"),
            ((0, 0), "%[fx:max(0,round(max(w,h)*0/100))]"),
        ],
    )
    def test_border_size_fx(self, args: tuple, expected: str) -> None:
        assert export.border_size_fx(*args) == expected

    def test_without_border(self) -> None:
        command = export.build_magick_command(
            Path("in.tif"), Path("out.jpg"), export.get_resize_options("small", "none")
        )
        assert command == [
            "magick", "-quiet", "in.tif",
            "-filter", "LanczosSharp", "-resize", "900x800>",
            "-quality", "95",
            "out.jpg",
        ]  # fmt: skip

    def test_with_border(self) -> None:
        command = export.build_magick_command(
            Path("in.tif"), Path("out.jpg"), export.get_resize_options("large", "small")
        )
        border = export.BORDER_PRESETS["small"]
        # separators innermost, light then dark, then the border
        assert [
            command[i + 1] for i, a in enumerate(command) if a == "-bordercolor"
        ] == [
            export.BORDER_SEPARATOR_LIGHT_COLOR,
            export.BORDER_SEPARATOR_DARK_COLOR,
            border.color,
        ]
        assert [command[i + 1] for i, a in enumerate(command) if a == "-border"] == [
            "%[separator_size_0]",
            "%[separator_size_1]",
            "%[border_size]",
        ]
        assert "option:border_size" in command
        border_size = command[command.index("option:border_size") + 1]
        assert border_size.startswith("%[fx:min(2,")
        # sizes are computed after resizing, before adding borders
        assert command.index("-resize") < command.index("-set")
        assert command[-1] == "out.jpg"


class FakeExiv2:
    """
    Stands in for exiv2 in 'copy_metadata': records the commands, and fails
    the given actions ("rm", "-PVk", "-m-", or "-M <key>" for one tag)
    """

    def __init__(self, print_output: str = "", failing: tuple[str, ...] = ()) -> None:
        self.print_output = print_output
        self.failing = failing
        self.calls: list[tuple[list[str], str | None]] = []
        self.options: list[dict] = []

    def __call__(self, command: list[str], input: str | None = None, **kwargs):
        self.calls.append((command, input))
        self.options.append(kwargs)
        action = command[1]
        if action == "-M":
            action = f"-M {command[2].split()[1]}"
        failed = action in self.failing
        stdout = self.print_output if action == "-PVk" and not failed else ""
        return subprocess.CompletedProcess(
            command, 1 if failed else 0, stdout, "exiv2 error" if failed else ""
        )

    @property
    def actions(self) -> list[str]:
        return [command[1] for command, _ in self.calls]


class TestCopyMetadata:
    @pytest.fixture
    def locations(self, tmp_path: Path):
        locations = export.ProjectLocations(
            tmp_path, tmp_path / "0_RAW", tmp_path / "1_EDIT", tmp_path / "2_EXPORT"
        )
        for d in (locations.raw_dir, locations.edit_dir, locations.export_dir):
            d.mkdir()
        (locations.raw_dir / "X.jpg").touch()
        return locations

    PRINT_OUTPUT = (
        "set Exif.Photo.LensModel                         Ascii      Leica M 35mm  \n"
        "set Exif.Image.ImageDescription                  Ascii      line one\n"
        "line two\n"
    )

    def copy(
        self, locations, exiv2: FakeExiv2, file_name: str = "X-BW.tif", options=None
    ):
        return export.copy_metadata(
            export.get_edited_file(locations.edit_dir / file_name),
            locations,
            options or export.MetadataOptions(None, []),
            False,
            run=exiv2,
        )

    def test_copies_normalized_metadata(self, locations) -> None:
        exiv2 = FakeExiv2(self.PRINT_OUTPUT)
        options = export.MetadataOptions(None, rules(LENS_RULE))
        assert self.copy(locations, exiv2, options=options) == []
        assert exiv2.actions == ["rm", "-PVk", "-m-"]
        # metadata comes from the original photo, goes to the variant's export
        assert exiv2.calls[1][0][-1] == str(locations.raw_dir / "X.jpg")
        assert exiv2.calls[2][0][-1] == str(locations.export_dir / "X-BW.jpg")
        assert exiv2.calls[2][1] == "\n".join(
            [
                "set Exif.Photo.LensModel Ascii Leica M 35mm",
                "set Exif.Image.ImageDescription Ascii line one line two",
                "set Exif.Photo.LensMake Ascii Voigtlander",
                "set Exif.Photo.LensModel Ascii Voigtlander 35mm f1.5 Nokton VM",
            ]
        )

    def test_text_that_is_not_utf8_is_passed_through(self, locations) -> None:
        # a Latin-1 "é" read with 'surrogateescape', as 'subprocess.run' does
        exiv2 = FakeExiv2("set Exif.Image.Artist  Ascii  Jos\udce9\n")
        assert self.copy(locations, exiv2) == []
        assert exiv2.calls[2][1] == "set Exif.Image.Artist Ascii Jos\udce9"
        assert all(
            o["encoding"] == "utf-8" and o["errors"] == "surrogateescape"
            for o in exiv2.options
        )

    def test_falls_back_to_setting_tags_one_by_one(self, locations) -> None:
        exiv2 = FakeExiv2(
            self.PRINT_OUTPUT, failing=("-m-", "-M Exif.Image.ImageDescription")
        )
        assert self.copy(locations, exiv2) == [
            "Could not set Exif.Image.ImageDescription"
        ]
        assert exiv2.actions == ["rm", "-PVk", "-m-", "-M", "-M"]

    def test_no_metadata_to_copy(self, locations) -> None:
        exiv2 = FakeExiv2("")
        assert self.copy(locations, exiv2) == []
        assert exiv2.actions == ["rm", "-PVk"]

    @pytest.mark.parametrize(
        ("failing", "warning"),
        [
            ("rm", "Could not clean metadata for X-BW.jpg"),
            ("-PVk", "Could not get metadata from X.jpg"),
        ],
    )
    def test_exiv2_errors(self, locations, failing: str, warning: str) -> None:
        assert self.copy(locations, FakeExiv2(self.PRINT_OUTPUT, (failing,))) == [
            warning
        ]

    def test_no_metadata_source(self, locations) -> None:
        exiv2 = FakeExiv2()
        assert self.copy(locations, exiv2, "Y.tif") == [
            'No "Y.*" file found to copy metadata from'
        ]
        assert exiv2.calls == []


@pytest.mark.parametrize(
    ("file_name", "base_name", "expected"),
    [
        ("X.nef", "X", True),
        ("X.jpg", "X", True),
        ("X-Enhanced-NR.dng", "X", True),
        ("X10.nef", "X", False),  # another photo
        ("X.nef.xmp", "X", False),  # sidecars
        ("X.XMP", "X", False),
        ("X.nef.dop", "X", False),
        ("._X.nef", "X", False),
        # names are compared literally, not as wildcard patterns
        ("X [HDR].nef", "X [HDR]", True),
        ("X H.nef", "X [HDR]", False),
        ("X1.nef", "X?", False),
        ("a**b.nef", "a**b", True),
        ("aXb.nef", "a*b", False),
    ],
)
def test_is_metadata_source_for(file_name: str, base_name: str, expected: bool) -> None:
    assert export.is_metadata_source_for(file_name, base_name) is expected


class TestFindMetadataSource:
    @pytest.fixture
    def locations(self, tmp_path: Path):
        locations = export.ProjectLocations(
            tmp_path, tmp_path / "0_RAW", tmp_path / "1_EDIT", tmp_path / "2_EXPORT"
        )
        locations.raw_dir.mkdir()
        return locations

    def find(self, locations, file_name: str = "X-BW.tif") -> Path | None:
        return export.find_metadata_source(
            export.get_edited_file(Path(file_name)), locations
        )

    def test_prefers_ooc_jpeg(self, locations) -> None:
        for name in ("X.dng", "X.jpg"):
            (locations.raw_dir / name).touch()
        assert self.find(locations) == locations.raw_dir / "X.jpg"

    def test_raw_file_not_sidecar(self, locations) -> None:
        for name in ("X.0.xmp", "X.nef.xmp", "X.nef"):
            (locations.raw_dir / name).touch()
        assert self.find(locations) == locations.raw_dir / "X.nef"

    def test_project_directory(self, locations) -> None:
        (locations.project_dir / "X-Enhanced-NR.dng").touch()
        (locations.project_dir / "X.xmp").touch()
        assert self.find(locations) == locations.project_dir / "X-Enhanced-NR.dng"

    def test_special_characters_in_name(self, locations) -> None:
        for name in ("X H.nef", "X [HDR].nef"):
            (locations.raw_dir / name).touch()
        assert self.find(locations, "X [HDR].tif") == locations.raw_dir / "X [HDR].nef"

    def test_other_photo_with_longer_name(self, locations) -> None:
        (locations.raw_dir / "file10.nef").touch()
        assert self.find(locations, "file1.tif") is None

    def test_not_found(self, locations) -> None:
        (locations.raw_dir / "X.xmp").touch()
        assert self.find(locations) is None


@pytest.mark.tools
@requires_tools("exiv2", "magick")
class TestWithTools:
    BORDER, DARK, LIGHT, IMAGE = 245, 153, 204, 0  # grey levels

    def run_main(self, monkeypatch, *args: str) -> int:
        monkeypatch.setattr(sys, "argv", ["process-photos-for-export.py", *args])
        return export.main()

    def test_export(self, project_dir: Path, monkeypatch) -> None:
        make_image(project_dir / "1_EDIT" / "X_edited.tif", 1600, 1000)
        set_exif(
            make_image(project_dir / "0_RAW" / "X.jpg", 16, 10),
            {
                "Exif.Photo.DateTimeOriginal": "2024:05:01 10:20:30",
                "Exif.Photo.LensModel": "Leica M 35mm",
                "Exif.Image.ImageDescription": "not in the curated subset",
            },
        )
        rules_file = project_dir / "exif.json"
        rules_file.write_text(json.dumps({"rules": [LENS_RULE, ARTIST_RULE]}))

        exit_code = self.run_main(
            monkeypatch,
            "--size",
            "medium",
            "--border",
            "medium",
            "--exif",
            str(rules_file),
        )

        assert exit_code == 0
        exported = project_dir / "2_EXPORT" / "X.jpg"
        # 1600px long edge: border 1.5% = 24px, separators 0.075% -> 1px each
        assert image_size(exported) == (1600 + 2 * 26, 1000 + 2 * 26)
        assert (
            read_exif(exported, "Exif.Photo.DateTimeOriginal") == "2024:05:01 10:20:30"
        )
        assert read_exif(exported, "Exif.Photo.LensMake") == "Voigtlander"
        assert (
            read_exif(exported, "Exif.Photo.LensModel")
            == "Voigtlander 35mm f1.5 Nokton VM"
        )
        assert read_exif(exported, "Exif.Image.Artist") == "Jane Doe"
        assert read_exif(exported, "Exif.Image.ImageDescription") is None

    def test_border_layout(self, project_dir: Path, monkeypatch) -> None:
        make_image(project_dir / "1_EDIT" / "X.tif", 1600, 1000)
        self.run_main(monkeypatch, "--size", "medium", "--border", "medium")
        levels = grey_levels(project_dir / "2_EXPORT" / "X.jpg", row=526, count=30)

        def nearest(level: int) -> int:
            return min(
                (self.BORDER, self.DARK, self.LIGHT, self.IMAGE),
                key=lambda c: abs(c - level),
            )

        # outside in: border, dark separator, light separator, image
        assert [nearest(v) for v in levels] == (
            [self.BORDER] * 24 + [self.DARK] + [self.LIGHT] + [self.IMAGE] * 4
        )

    @pytest.mark.parametrize(("max_size_px", "border_px"), [(None, 6), (2, 2)])
    def test_border_size_limit(
        self, project_dir: Path, max_size_px: int | None, border_px: int
    ) -> None:
        source = make_image(project_dir / "1_EDIT" / "X.tif", 640, 480)
        border = dataclasses.replace(
            export.BORDER_PRESETS["small"], size_percent=1.0, max_size_px=max_size_px
        )
        resize_options = dataclasses.replace(
            export.SIZE_PRESETS["small"], border=border
        )
        locations = export.get_project_locations()
        warnings = export.convert_tiff_to_jpeg(
            export.get_edited_file(source), locations, resize_options, verbose=False
        )
        assert warnings == []
        # 1% of 640px is 6px; separators are 1px each
        side = border_px + 2
        assert image_size(locations.export_dir / "X.jpg") == (
            640 + 2 * side,
            480 + 2 * side,
        )

    def test_clashing_edits_do_not_stop_the_export(
        self, project_dir: Path, monkeypatch, capsys
    ) -> None:
        for name in ("X.tif", "X_edited.tif", "Y.tif"):
            make_image(project_dir / "1_EDIT" / name, 64, 48)
        set_exif(
            make_image(project_dir / "0_RAW" / "Y.jpg", 16, 12),
            {"Exif.Photo.DateTimeOriginal": "2024:05:01 10:20:30"},
        )
        assert self.run_main(monkeypatch) == export.EXIT_CODE_WARNINGS
        assert sorted(f.name for f in (project_dir / "2_EXPORT").iterdir()) == ["Y.jpg"]
        output = capsys.readouterr()
        assert "Done (1 file, 2 warnings)" in output.out
        assert '"X_edited.tif" would also be exported to "X.jpg"' in output.err

    def test_metadata_that_is_not_utf8(self, project_dir: Path, monkeypatch) -> None:
        for name, artist in [("A", "Jane"), ("B", "Jos\udce9"), ("C", "John")]:
            make_image(project_dir / "1_EDIT" / f"{name}.tif", 64, 48)
            set_exif(
                make_image(project_dir / "0_RAW" / f"{name}.jpg", 16, 12),
                # surrogates become the original bytes in command line arguments
                {"Exif.Image.Artist": artist},
            )
        assert self.run_main(monkeypatch, "--border", "none") == 0
        export_dir = project_dir / "2_EXPORT"
        assert read_exif(export_dir / "B.jpg", "Exif.Image.Artist") == "Jos\udce9"
        assert read_exif(export_dir / "C.jpg", "Exif.Image.Artist") == "John"

    def test_undecodable_file_name(
        self, project_dir: Path, tmp_path: Path, strict_output_env
    ) -> None:
        edit = undecodable_path(project_dir / "1_EDIT", "B", ".tif")
        make_image(edit, 64, 48)
        raw = undecodable_path(project_dir / "0_RAW", "B", ".jpg")
        set_exif(make_image(raw, 16, 12), {"Exif.Image.Make": "Test"})

        env = {**strict_output_env, "HOME": str(tmp_path)}  # no default exif.json
        result = run_script("process-photos-for-export.py", [], project_dir, env)

        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert b"B\xff.tif" in result.stdout
        exported = project_dir / "2_EXPORT" / raw.name
        assert read_exif(exported, "Exif.Image.Make") == "Test"

    def test_metadata_source_with_special_characters(
        self, project_dir: Path, monkeypatch
    ) -> None:
        make_image(project_dir / "1_EDIT" / "X [HDR].tif", 64, 48)
        for name, model in [("X H.jpg", "other photo"), ("X [HDR].nef", "this photo")]:
            image = make_image(project_dir / "0_RAW" / "image.jpg", 16, 12)
            set_exif(image, {"Exif.Image.Model": model})
            image.rename(project_dir / "0_RAW" / name)

        assert self.run_main(monkeypatch, "--border", "none") == 0
        exported = project_dir / "2_EXPORT" / "X [HDR].jpg"
        assert read_exif(exported, "Exif.Image.Model") == "this photo"

    def test_missing_metadata_source_is_a_warning(
        self, project_dir: Path, monkeypatch, capsys
    ) -> None:
        make_image(project_dir / "1_EDIT" / "X.tif", 64, 48)
        assert (
            self.run_main(monkeypatch, "--border", "none") == export.EXIT_CODE_WARNINGS
        )
        assert (project_dir / "2_EXPORT" / "X.jpg").is_file()
        assert "file found to copy metadata from" in capsys.readouterr().err

    def test_conversion_failure_is_a_warning(
        self, project_dir: Path, monkeypatch
    ) -> None:
        (project_dir / "1_EDIT" / "X.tif").write_text("not an image")
        assert self.run_main(monkeypatch) == export.EXIT_CODE_WARNINGS


def test_configure_output(monkeypatch) -> None:
    assert_configure_output(export, monkeypatch)
