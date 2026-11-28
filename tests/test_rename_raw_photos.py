import os
import sys
from pathlib import Path

import pytest
from conftest import load_script, make_image, requires_tools, set_exif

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
            raise rename.ApplicationError(f'Could not extract EXIF timestamp: "{path}"')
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


class TestGetNewRawFilePath:
    def test_builds_name_and_lowercases_extension(self) -> None:
        read = fake_reader({"DSC_1234.NEF": "2024:05:01 10:20:30"})
        new_path = rename.get_new_raw_file_path(Path("raw/DSC_1234.NEF"), read)
        assert new_path == Path("raw/20240501_1020_1234.nef")

    def test_no_camera_number(self) -> None:
        read = fake_reader({"IMG_1234-2.JPG": "2024:05:01 10:20:30"})
        with pytest.raises(rename.ApplicationError, match="camera number"):
            rename.get_new_raw_file_path(Path("IMG_1234-2.JPG"), read)

    def test_no_timestamp(self) -> None:
        def read(path: Path) -> str:
            return ""

        with pytest.raises(rename.ApplicationError, match="EXIF timestamp"):
            rename.get_new_raw_file_path(Path("DSC_1234.NEF"), read)


class TestPlanRenames:
    def test_renames_raw_and_jpeg_pairs(self) -> None:
        files = [Path("DSC_1234.JPG"), Path("DSC_1234.NEF")]
        read = fake_reader({f.name: "2024:05:01 10:20:30" for f in files})
        renames, problems = rename.plan_renames(files, read, no_existing_files)
        assert problems == []
        assert renames == [
            (Path("DSC_1234.JPG"), Path("20240501_1020_1234.jpg")),
            (Path("DSC_1234.NEF"), Path("20240501_1020_1234.nef")),
        ]

    def test_already_renamed_files_are_left_alone(self) -> None:
        files = [Path("20240501_1020_1234.nef")]
        read = fake_reader({files[0].name: "2024:05:01 10:20:30"})
        assert rename.plan_renames(files, read, no_existing_files) == ([], [])

    def test_extension_only_rename(self) -> None:
        files = [Path("20240501_1020_1234.NEF")]
        read = fake_reader({files[0].name: "2024:05:01 10:20:30"})
        renames, _ = rename.plan_renames(files, read, no_existing_files)
        assert renames == [(files[0], Path("20240501_1020_1234.nef"))]

    def test_two_cameras_same_minute_and_number(self) -> None:
        files = [Path("DSC_0042.NEF"), Path("R0000042.NEF")]
        read = fake_reader({f.name: "2024:05:01 10:20:30" for f in files})
        renames, problems = rename.plan_renames(files, read, no_existing_files)
        assert renames == []
        assert len(problems) == 1
        assert "same name" in problems[0]
        assert '"DSC_0042.NEF", "R0000042.NEF"' in problems[0]

    def test_collision_with_already_renamed_file(self) -> None:
        files = [Path("20240501_1020_0042.nef"), Path("DSC_0042.NEF")]
        read = fake_reader({f.name: "2024:05:01 10:20:30" for f in files})
        renames, problems = rename.plan_renames(files, read, no_existing_files)
        assert renames == []
        assert "same name" in problems[0]

    def test_existing_target_file(self) -> None:
        files = [Path("DSC_0042.NEF")]
        read = fake_reader({files[0].name: "2024:05:01 10:20:30"})
        renames, problems = rename.plan_renames(
            files, read, target_exists=lambda target, source: True
        )
        assert renames == []
        assert "already exists" in problems[0]

    def test_reports_all_problems(self) -> None:
        files = [Path("DSC_0001.NEF"), Path("IMG_1234-2.JPG"), Path("DSC_0003.NEF")]
        read = fake_reader(
            {"DSC_0003.NEF": "2024:05:01 10:20:30", "IMG_1234-2.JPG": "x"}
        )
        renames, problems = rename.plan_renames(files, read, no_existing_files)
        assert len(problems) == 2
        assert any("EXIF timestamp" in p and "DSC_0001.NEF" in p for p in problems)
        assert any("camera number" in p and "IMG_1234-2.JPG" in p for p in problems)
        # the caller renames nothing when there are problems
        assert renames == [(files[2], Path("20240501_1020_0003.nef"))]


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
    def test_renames_files(self, project_dir: Path) -> None:
        raw = project_dir / "0_RAW"
        for name in ("DSC_1234.NEF", "DSC_1234.JPG"):
            (raw / name).write_text(name)
        read = fake_reader(
            {
                "DSC_1234.NEF": "2024:05:01 10:20:30",
                "DSC_1234.JPG": "2024:05:01 10:20:30",
            }
        )
        rename.rename_all_raw_files(read)
        assert sorted(f.name for f in raw.iterdir()) == [
            "20240501_1020_1234.jpg",
            "20240501_1020_1234.nef",
        ]
        assert (raw / "20240501_1020_1234.nef").read_text() == "DSC_1234.NEF"

    def test_renames_nothing_if_any_file_has_a_problem(self, project_dir: Path) -> None:
        raw = project_dir / "0_RAW"
        for name in ("DSC_1234.NEF", "DSC_0042.NEF", "R0000042.NEF"):
            (raw / name).touch()
        read = fake_reader(
            dict.fromkeys(
                ["DSC_1234.NEF", "DSC_0042.NEF", "R0000042.NEF"], "2024:05:01 10:20:30"
            )
        )
        with pytest.raises(rename.ApplicationError, match="no files were renamed"):
            rename.rename_all_raw_files(read)
        assert sorted(f.name for f in raw.iterdir()) == [
            "DSC_0042.NEF",
            "DSC_1234.NEF",
            "R0000042.NEF",
        ]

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

    def test_file_without_timestamp(
        self, project_dir: Path, monkeypatch, capsys
    ) -> None:
        raw = project_dir / "0_RAW"
        set_exif(
            make_image(raw / "DSC_0001.JPG", 8, 8),
            {"Exif.Photo.DateTimeOriginal": "2024:05:01 10:20:30"},
        )
        make_image(raw / "DSC_0002.JPG", 8, 8)  # no EXIF

        assert self.run_main(monkeypatch) == 1
        assert sorted(f.name for f in raw.iterdir()) == ["DSC_0001.JPG", "DSC_0002.JPG"]
        assert "DSC_0002.JPG" in capsys.readouterr().err

    def test_read_exif_datetime_reports_exiv2_errors(self, tmp_path: Path) -> None:
        not_an_image = tmp_path / "DSC_0001.NEF"
        not_an_image.write_text("not an image")
        with pytest.raises(rename.ApplicationError, match="EXIF timestamp"):
            rename.read_exif_datetime(not_an_image)
