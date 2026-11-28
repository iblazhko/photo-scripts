import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import (
    assert_configure_output,
    load_script,
    make_image,
    requires_tools,
    run_script,
    set_exif,
    undecodable_path,
)

rename = load_script("rename-raw-photos.py")

# 'exiv2 -PVk' output, which pads the key and type columns
PADDED_OUTPUT = (
    "set Exif.Photo.DateTimeOriginal                  Ascii      2024:05:01 10:20:30\n"
)


def exiv2_output(timestamp: str) -> str:
    return f"set Exif.Photo.DateTimeOriginal Ascii {timestamp}\n"


def fake_reader(timestamps: dict[str, str]):
    """Stands in for exiv2: file name -> DateTimeOriginal value"""

    def read_datetime(path: Path) -> str:
        if path.name not in timestamps:
            raise rename.ApplicationError("could not read EXIF timestamp")
        return exiv2_output(timestamps[path.name])

    return read_datetime


def no_existing_files(target: Path, source: Path) -> bool:
    return False


class TestGetCameraNumber:
    @pytest.mark.parametrize(
        ("stem", "expected"),
        [
            ("DSC_1234", "1234"),
            ("R0002345", "2345"),
            ("20240501_1020_1234", "1234"),  # already renamed
            ("IMG_1234-2", None),
            ("DSC_12a4", None),
            ("123", None),
            ("", None),
        ],
    )
    def test_last_four_digits(self, stem: str, expected: str | None) -> None:
        assert rename.get_camera_number(stem) == expected


class TestGetTimestampPrefix:
    @pytest.mark.parametrize(
        "output",
        [
            PADDED_OUTPUT,
            "set Exif.Photo.DateTimeOriginal Ascii 2024:05:01 10:20:30",
            "set Exif.Photo.DateTimeOriginal 2024:05:01 10:20:30",  # no type
            "set Exif.Photo.DateTimeOriginal Ascii 2024:05:01 10:20:30  \n",
        ],
    )
    def test_parses_exiv2_output(self, output: str) -> None:
        assert rename.get_timestamp_prefix(output) == "20240501_1020"

    @pytest.mark.parametrize(
        "output",
        [
            "",
            "set Exif.Photo.DateTimeOriginal Ascii 2024:05:01",  # no time
            "set Exif.Photo.DateTimeOriginal Ascii 2024-05-01 10:20:30",
            "set Exif.Photo.DateTimeDigitized Ascii 2024:05:01 10:20:30",
            "set ExifXPhotoXDateTimeOriginal Ascii 2024:05:01 10:20:30",
        ],
    )
    def test_rejects_other_output(self, output: str) -> None:
        assert rename.get_timestamp_prefix(output) is None


class TestInterpretExiv2PrintResult:
    def result(self, returncode: int, stdout: str = "", stderr: str = ""):
        return subprocess.CompletedProcess(["exiv2"], returncode, stdout, stderr)

    def test_tag_found(self) -> None:
        result = self.result(0, PADDED_OUTPUT)
        assert rename.interpret_exiv2_print_result(result) == PADDED_OUTPUT

    def test_tag_not_found(self) -> None:
        # exiv2 exits with 1 and prints nothing
        assert rename.interpret_exiv2_print_result(self.result(1)) == ""

    @pytest.mark.parametrize(
        ("returncode", "stderr", "details"),
        [
            (
                1,
                "Exiv2 exception in print action for file x.nef:\n"
                "Failed to read input data\n",
                "(Failed to read input data)",
            ),
            (
                255,
                "x.nef: Failed to open the file\n",
                "(x.nef: Failed to open the file)",
            ),
        ],
    )
    def test_file_cannot_be_read(
        self, returncode: int, stderr: str, details: str
    ) -> None:
        with pytest.raises(rename.ApplicationError) as e:
            rename.interpret_exiv2_print_result(self.result(returncode, "", stderr))
        assert str(e.value) == f"could not read EXIF timestamp {details}"


class TestGetNewRawFilePath:
    def test_builds_name_and_lowercases_extension(self) -> None:
        read = fake_reader({"DSC_1234.NEF": "2024:05:01 10:20:30"})
        new_path = rename.get_new_raw_file_path(Path("raw/DSC_1234.NEF"), read)
        assert new_path == Path("raw/20240501_1020_1234.nef")

    @pytest.mark.parametrize(
        "file_name",
        ["IMG_1234-2.JPG", "20250701_0357__hdr.dng", "20140101_0322_15fd.nef"],
    )
    def test_no_camera_number(self, file_name: str) -> None:
        read = fake_reader({file_name: "2024:05:01 10:20:30"})
        new_path = rename.get_new_raw_file_path(Path(file_name), read)
        assert new_path.stem == "20240501_1020_0000"

    def test_no_timestamp(self) -> None:
        def read(path: Path) -> str:
            return ""

        with pytest.raises(rename.ApplicationError, match="EXIF timestamp"):
            rename.get_new_raw_file_path(Path("DSC_1234.NEF"), read)


def same_time(*file_names: str):
    return fake_reader(dict.fromkeys(file_names, "2024:05:01 10:20:30"))


class TestPlanRenames:
    def plan(self, *file_names: str, existing: tuple[str, ...] = ()):
        def target_exists(target: Path, source: Path) -> bool:
            return target.name in existing

        return rename.plan_renames(
            [Path(n) for n in file_names], same_time(*file_names), target_exists
        )

    def test_renames_raw_and_jpeg_pairs(self) -> None:
        plan = self.plan("DSC_1234.NEF", "DSC_1234.JPG")
        assert plan.renames == [
            (Path("DSC_1234.JPG"), Path("20240501_1020_1234.jpg")),
            (Path("DSC_1234.NEF"), Path("20240501_1020_1234.nef")),
        ]
        assert plan.warnings == []

    def test_already_renamed_files_are_left_alone(self) -> None:
        assert self.plan("20240501_1020_1234.nef") == rename.RenamePlan()

    def test_extension_only_rename(self) -> None:
        plan = self.plan("20240501_1020_1234.NEF")
        assert plan.renames == [
            (Path("20240501_1020_1234.NEF"), Path("20240501_1020_1234.nef"))
        ]

    def test_placeholder_camera_number(self) -> None:
        plan = self.plan("20250701_0357__hdr.dng", "DSC_0001.NEF")
        assert plan.renames == [
            (Path("20250701_0357__hdr.dng"), Path("20240501_1020_0000.dng")),
            (Path("DSC_0001.NEF"), Path("20240501_1020_0001.nef")),
        ]
        assert plan.warnings == [
            'No camera number in "20250701_0357__hdr.dng",'
            ' using 0000: "20240501_1020_0000.dng"'
        ]

    def test_first_of_files_with_the_same_new_name_is_renamed(self) -> None:
        plan = self.plan("R0000042.NEF", "DSC_0042.NEF", "DSC_0043.NEF")
        assert plan.renames == [
            (Path("DSC_0042.NEF"), Path("20240501_1020_0042.nef")),
            (Path("DSC_0043.NEF"), Path("20240501_1020_0043.nef")),
        ]
        assert plan.warnings == [
            'Not renamed "R0000042.NEF": "20240501_1020_0042.nef"'
            ' is the new name of "DSC_0042.NEF"'
        ]

    def test_placeholder_names_can_clash(self) -> None:
        plan = self.plan("IMG_A.JPG", "IMG_B.JPG")
        assert plan.renames == [(Path("IMG_A.JPG"), Path("20240501_1020_0000.jpg"))]
        assert len(plan.warnings) == 3  # two placeholders, one clash
        assert plan.warnings[-1].startswith('Not renamed "IMG_B.JPG"')

    def test_existing_file(self) -> None:
        plan = self.plan(
            "DSC_0042.NEF", "DSC_0043.NEF", existing=("20240501_1020_0042.nef",)
        )
        assert plan.renames == [(Path("DSC_0043.NEF"), Path("20240501_1020_0043.nef"))]
        assert plan.warnings == [
            'Not renamed "DSC_0042.NEF": "20240501_1020_0042.nef" already exists'
        ]

    @pytest.mark.parametrize(
        ("exiv2_output", "warning"),
        [
            # exiv2 prints nothing for a missing tag
            ("", 'Not renamed "DSC_0001.NEF": no EXIF timestamp'),
            (
                "set Exif.Photo.DateTimeOriginal Ascii 0000:00:00",
                'Not renamed "DSC_0001.NEF": no EXIF timestamp',
            ),
            (None, 'Not renamed "DSC_0001.NEF": could not read EXIF timestamp'),
        ],
    )
    def test_files_without_timestamp_are_skipped(
        self, exiv2_output: str | None, warning: str
    ) -> None:
        def read(path: Path) -> str:
            if path.name == "DSC_0002.NEF":
                return PADDED_OUTPUT
            if exiv2_output is None:  # exiv2 failed
                raise rename.ApplicationError("could not read EXIF timestamp")
            return exiv2_output

        files = [Path("DSC_0001.NEF"), Path("DSC_0002.NEF")]
        plan = rename.plan_renames(files, read, no_existing_files)
        assert plan.renames == [(files[1], Path("20240501_1020_0002.nef"))]
        assert plan.warnings == [warning]


class TestPlanningErrors:
    def test_file_removed_while_planning(self) -> None:
        files = [Path("DSC_0001.NEF"), Path("DSC_0002.NEF")]

        def target_exists(target: Path, source: Path) -> bool:
            if source.name == "DSC_0001.NEF":
                raise FileNotFoundError(2, "No such file or directory", str(source))
            return False

        plan = rename.plan_renames(files, same_time(*map(str, files)), target_exists)
        assert plan.renames == [(files[1], Path("20240501_1020_0002.nef"))]
        assert plan.warnings == [
            'Not renamed "DSC_0001.NEF": No such file or directory'
        ]

    def test_exiv2_cannot_be_started(self) -> None:
        files = [Path("DSC_0001.NEF"), Path("DSC_0002.NEF")]
        read = same_time("DSC_0002.NEF")

        def read_datetime(path: Path) -> str:
            if path.name == "DSC_0001.NEF":
                raise PermissionError(13, "Permission denied", "exiv2")
            return read(path)

        plan = rename.plan_renames(files, read_datetime, no_existing_files)
        assert plan.renames == [(files[1], Path("20240501_1020_0002.nef"))]
        assert plan.warnings == ['Not renamed "DSC_0001.NEF": Permission denied']


class TestGetRawFiles:
    def test_skips_hidden_files_directories_and_files_without_extension(
        self, tmp_path: Path
    ) -> None:
        for name in ("DSC_2.NEF", "DSC_1.NEF", ".DS_Store", "._DSC_1.NEF", "README"):
            (tmp_path / name).touch()
        (tmp_path / "sub.dir").mkdir()
        assert rename.get_raw_files(tmp_path) == [
            tmp_path / "DSC_1.NEF",
            tmp_path / "DSC_2.NEF",
        ]

    def test_no_files(self, tmp_path: Path) -> None:
        (tmp_path / ".DS_Store").touch()
        with pytest.raises(rename.ApplicationError, match="No files found"):
            rename.get_raw_files(tmp_path)


class TestIsExistingOtherFile:
    def test_missing_target(self, tmp_path: Path) -> None:
        source = tmp_path / "a.nef"
        source.touch()
        assert not rename.is_existing_other_file(tmp_path / "b.nef", source)

    def test_other_file(self, tmp_path: Path) -> None:
        source, target = tmp_path / "a.nef", tmp_path / "b.nef"
        source.touch()
        target.touch()
        assert rename.is_existing_other_file(target, source)

    def test_same_file(self, tmp_path: Path) -> None:
        # e.g. a case-only rename on a case-insensitive filesystem
        source, target = tmp_path / "a.NEF", tmp_path / "a.nef"
        source.touch()
        os.link(source, target)
        assert not rename.is_existing_other_file(target, source)


class TestRenameAllRawFiles:
    def names(self, directory: Path) -> list[str]:
        return sorted(f.name for f in directory.iterdir())

    def test_renames_files(self, project_dir: Path, capsys) -> None:
        raw = project_dir / "0_RAW"
        for name in ("DSC_1234.NEF", "DSC_1234.JPG"):
            (raw / name).write_text(name)
        assert (
            rename.rename_all_raw_files(same_time("DSC_1234.NEF", "DSC_1234.JPG")) == 0
        )
        assert self.names(raw) == ["20240501_1020_1234.jpg", "20240501_1020_1234.nef"]
        assert (raw / "20240501_1020_1234.nef").read_text() == "DSC_1234.NEF"
        assert "Done (2 files renamed)" in capsys.readouterr().out

    def test_best_effort(self, project_dir: Path, capsys) -> None:
        raw = project_dir / "0_RAW"
        names = ["20250701_0357__hdr.dng", "DSC_0042.NEF", "R0000042.NEF"]
        for name in names:
            (raw / name).write_text(name)
        (raw / "20240501_1020_0000.dng").write_text("existing")

        assert (
            rename.rename_all_raw_files(same_time(*names, "20240501_1020_0000.dng"))
            == 3
        )

        assert self.names(raw) == [
            "20240501_1020_0000.dng",
            "20240501_1020_0042.nef",
            "20250701_0357__hdr.dng",  # its new name is taken
            "R0000042.NEF",  # its new name is DSC_0042.NEF's
        ]
        assert (raw / "20240501_1020_0000.dng").read_text() == "existing"
        output = capsys.readouterr()
        assert "Done (1 file renamed, 3 warnings)" in output.out
        assert output.err.count("⚠️") == 3

    def test_file_without_timestamp_is_skipped(self, project_dir: Path, capsys) -> None:
        raw = project_dir / "0_RAW"
        for name in ("DSC_0001.NEF", "DSC_0002.NEF"):
            (raw / name).touch()
        read = fake_reader({"DSC_0002.NEF": "2024:05:01 10:20:30"})
        assert rename.rename_all_raw_files(read) == 1
        assert self.names(raw) == ["20240501_1020_0002.nef", "DSC_0001.NEF"]
        assert 'Not renamed "DSC_0001.NEF"' in capsys.readouterr().err

    def test_target_created_after_planning(
        self, project_dir: Path, monkeypatch
    ) -> None:
        raw = project_dir / "0_RAW"
        (raw / "DSC_0001.NEF").write_text("new")
        original_plan = rename.plan_renames

        def plan_then_create_target(*args):
            plan = original_plan(*args)
            (raw / "20240501_1020_0001.nef").write_text("created meanwhile")
            return plan

        monkeypatch.setattr(rename, "plan_renames", plan_then_create_target)
        assert rename.rename_all_raw_files(same_time("DSC_0001.NEF")) == 1
        assert (raw / "20240501_1020_0001.nef").read_text() == "created meanwhile"
        assert (raw / "DSC_0001.NEF").read_text() == "new"

    def test_failed_rename_does_not_stop_the_others(
        self, project_dir: Path, monkeypatch, capsys
    ) -> None:
        raw = project_dir / "0_RAW"
        names = ["DSC_0001.NEF", "DSC_0002.NEF", "DSC_0003.NEF"]
        for name in names:
            (raw / name).touch()
        original_plan = rename.plan_renames

        def plan_then_remove_a_file(*args):
            plan = original_plan(*args)
            (raw / "DSC_0002.NEF").unlink()  # e.g. moved away meanwhile
            return plan

        monkeypatch.setattr(rename, "plan_renames", plan_then_remove_a_file)
        assert rename.rename_all_raw_files(same_time(*names)) == 1
        assert self.names(raw) == ["20240501_1020_0001.nef", "20240501_1020_0003.nef"]
        output = capsys.readouterr()
        assert 'Not renamed "DSC_0002.NEF": No such file or directory' in output.err
        assert "DSC_0002.NEF ->" not in output.out
        assert "Done (2 files renamed, 1 warning)" in output.out

    def test_no_raw_directory(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        with pytest.raises(rename.ApplicationError, match="directory not found"):
            rename.rename_all_raw_files(fake_reader({}))


class TestArguments:
    def test_help_does_not_rename(self, project_dir: Path, monkeypatch) -> None:
        (project_dir / "0_RAW" / "DSC_1234.NEF").touch()
        monkeypatch.setattr(sys, "argv", ["rename-raw-photos.py", "--help"])
        with pytest.raises(SystemExit) as e:
            rename.main()
        assert e.value.code == 0
        assert (project_dir / "0_RAW" / "DSC_1234.NEF").exists()

    def test_unknown_argument(self, monkeypatch) -> None:
        monkeypatch.setattr(sys, "argv", ["rename-raw-photos.py", "--foo"])
        with pytest.raises(SystemExit) as e:
            rename.main()
        assert e.value.code == 2


@pytest.mark.tools
@requires_tools("exiv2", "magick")
class TestWithTools:
    def run_main(self, monkeypatch) -> int:
        monkeypatch.setattr(sys, "argv", ["rename-raw-photos.py"])
        return rename.main()

    def test_renames_using_exif(self, project_dir: Path, monkeypatch) -> None:
        raw = project_dir / "0_RAW"
        for name, timestamp in [
            ("DSC_1234.JPG", "2024:05:01 10:20:30"),
            ("R0000077.JPG", "2023:12:31 23:59:59"),
        ]:
            set_exif(
                make_image(raw / name, 8, 8),
                {"Exif.Photo.DateTimeOriginal": timestamp},
            )

        assert self.run_main(monkeypatch) == 0
        assert sorted(f.name for f in raw.iterdir()) == [
            "20231231_2359_0077.jpg",
            "20240501_1020_1234.jpg",
        ]
        # a second run changes nothing
        assert self.run_main(monkeypatch) == 0
        assert len(list(raw.iterdir())) == 2

    def test_files_without_camera_number(
        self, project_dir: Path, monkeypatch, capsys
    ) -> None:
        raw = project_dir / "0_RAW"
        for name, timestamp in [
            ("20140101_0322_15fd.nef", "2014:01:01 03:22:10"),
            ("20250701_0357__hdr.dng", "2025:07:01 03:57:44"),
        ]:
            # the extension is what matters to the script, not the format
            image = make_image(raw / f"{name}.jpg", 8, 8)
            set_exif(image, {"Exif.Photo.DateTimeOriginal": timestamp})
            image.rename(raw / name)

        assert self.run_main(monkeypatch) == rename.EXIT_CODE_WARNINGS
        assert sorted(f.name for f in raw.iterdir()) == [
            "20140101_0322_0000.nef",
            "20250701_0357_0000.dng",
        ]
        assert capsys.readouterr().err.count("No camera number") == 2
        # renamed files keep their names on the next run
        assert self.run_main(monkeypatch) == 0

    def test_file_without_timestamp(
        self, project_dir: Path, monkeypatch, capsys
    ) -> None:
        raw = project_dir / "0_RAW"
        set_exif(
            make_image(raw / "DSC_0001.JPG", 8, 8),
            {"Exif.Photo.DateTimeOriginal": "2024:05:01 10:20:30"},
        )
        make_image(raw / "DSC_0002.JPG", 8, 8)  # no EXIF
        (raw / "DSC_0003.NEF").write_text("not an image")  # exiv2 fails

        assert self.run_main(monkeypatch) == rename.EXIT_CODE_WARNINGS
        assert sorted(f.name for f in raw.iterdir()) == [
            "20240501_1020_0001.jpg",
            "DSC_0002.JPG",
            "DSC_0003.NEF",
        ]
        err = capsys.readouterr().err
        assert 'Not renamed "DSC_0002.JPG": no EXIF timestamp' in err
        assert 'Not renamed "DSC_0003.NEF": could not read EXIF timestamp (' in err

    def test_undecodable_file_name(self, project_dir: Path, strict_output_env) -> None:
        raw = project_dir / "0_RAW"
        for name in ("DSC_0001.NEF", undecodable_path(raw, "DSC", "_0002.NEF").name):
            image = make_image(raw / "image.jpg", 8, 8)
            set_exif(image, {"Exif.Photo.DateTimeOriginal": "2024:05:01 10:20:30"})
            image.rename(raw / name)

        result = run_script("rename-raw-photos.py", [], project_dir, strict_output_env)

        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert b"DSC\xff_0002.NEF -> 20240501_1020_0002.nef" in result.stdout
        assert sorted(f.name for f in raw.iterdir()) == [
            "20240501_1020_0001.nef",
            "20240501_1020_0002.nef",
        ]

    def test_read_exif_datetime_reports_exiv2_errors(self, tmp_path: Path) -> None:
        not_an_image = tmp_path / "DSC_0001.NEF"
        not_an_image.write_text("not an image")
        with pytest.raises(rename.ApplicationError, match="EXIF timestamp"):
            rename.read_exif_datetime(not_an_image)


def test_configure_output(monkeypatch) -> None:
    assert_configure_output(rename, monkeypatch)
