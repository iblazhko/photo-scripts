import dataclasses
import os
import stat
import sys
from pathlib import Path

import pytest
from conftest import (
    assert_configure_output,
    load_script,
    run_script,
    undecodable_path,
)

cleanup = load_script("cleanup-photo-library.py")

ALL_OFF = cleanup.CleanupOptions(
    remove_dotfiles=False,
    remove_edits=False,
    remove_exports=False,
    hardlink_selects=False,
    fix_permissions=False,
    dry_run=False,
)

running_as_root = hasattr(os, "geteuid") and os.geteuid() == 0


def make_project(path: Path, *subdirs: str) -> Path:
    for subdir in subdirs or ("0_RAW", "1_EDIT", "2_EXPORT"):
        (path / subdir).mkdir(parents=True)
    return path


def write(path: Path, content: str = "", mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    if mode is not None:
        path.chmod(mode)
    return path


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestFailures:
    @pytest.mark.parametrize(
        ("error", "path", "message"),
        [
            (
                PermissionError(13, "Permission denied", Path("P/a.tif")),
                None,
                "P/a.tif: Permission denied",
            ),
            (
                FileExistsError(17, "File exists", "a.nef", None, "b.nef"),
                None,
                "a.nef -> b.nef: File exists",
            ),
            # e.g. 'shutil.rmtree' errors name files relative to their directory
            (
                PermissionError(13, "Permission denied", "a.tif"),
                "P/sub/a.tif",
                "P/sub/a.tif: Permission denied",
            ),
            (OSError("something else"), None, "something else"),
        ],
    )
    def test_describe_os_error(self, error: OSError, path, message: str) -> None:
        assert cleanup.describe_os_error(error, path) == message

    def test_reported_errors_do_not_stop_processing(self, capsys) -> None:
        failures = cleanup.Failures()
        processed = []
        for name in ("a", "b", "c"):
            with failures.reported():
                if name == "b":
                    raise PermissionError(13, "Permission denied", name)
                processed.append(name)
        assert processed == ["a", "c"]
        assert failures.messages == ["b: Permission denied"]
        assert "⚠️ b: Permission denied" in capsys.readouterr().err

    def test_other_errors_are_not_caught(self) -> None:
        failures = cleanup.Failures()
        with pytest.raises(ValueError), failures.reported():
            raise ValueError("a bug")


class TestPermissionModes:
    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            (0o777, 0o444),
            (0o755, 0o444),
            (0o644, 0o444),
            (0o640, 0o440),
            (0o600, 0o400),
            (0o444, 0o444),
            (0o4755, 0o4444),  # special bits are kept
            (0o2775, 0o2444),
            (0o1777, 0o1444),
        ],
    )
    def test_readonly_mode(self, mode: int, expected: int) -> None:
        assert cleanup.readonly_mode(mode) == expected

    @pytest.mark.parametrize("mode", [0o777, 0o666, 0o644, 0o600, 0o444, 0o4755])
    def test_owner_writable_mode(self, mode: int) -> None:
        assert cleanup.owner_writable_mode(mode) == 0o644


class TestArguments:
    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["--dry_run"], ["--dry-run"]),
            (["--no-remove_dotfiles"], ["--no-remove-dotfiles"]),
            (
                ["--hardlink_selects", "--fix_permissions"],
                ["--hardlink-selects", "--fix-permissions"],
            ),
            (["--dry-run", "--no-remove-edits"], ["--dry-run", "--no-remove-edits"]),
            (["--unknown_option"], ["--unknown_option"]),
            (["Library_dir"], ["Library_dir"]),
            # everything after "--" is positional
            (["--dry_run", "--", "--dry_run"], ["--dry-run", "--", "--dry_run"]),
        ],
    )
    def test_with_current_switch_spellings(
        self, argv: list[str], expected: list[str]
    ) -> None:
        assert cleanup.with_current_switch_spellings(argv) == expected

    def test_defaults(self, tmp_path: Path) -> None:
        library, options = cleanup.parse_arguments([str(tmp_path)])
        assert library == tmp_path
        assert options == cleanup.CleanupOptions(
            remove_dotfiles=True,
            remove_edits=True,
            remove_exports=False,
            hardlink_selects=True,
            fix_permissions=True,
            dry_run=False,
        )

    @pytest.mark.parametrize(
        "argv",
        [
            ["--dry-run", "--no-remove-edits", "--remove-exports"],
            ["--dry_run", "--no-remove_edits", "--remove_exports"],
            ["--dry", "--no-remove-ed", "--remove-ex"],  # abbreviations
        ],
    )
    def test_switches(self, tmp_path: Path, argv: list[str]) -> None:
        _, options = cleanup.parse_arguments([str(tmp_path), *argv])
        assert options.dry_run
        assert not options.remove_edits
        assert options.remove_exports

    def test_library_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit) as e:
            cleanup.parse_arguments([str(tmp_path / "missing")])
        assert e.value.code == 2


class TestFindProjects:
    def test_finds_nested_projects(self, tmp_path: Path) -> None:
        a = make_project(tmp_path / "2024" / "2024-05-01 A")
        b = make_project(tmp_path / "2024" / "2024-06-01 B", "2_EXPORT")
        c = make_project(tmp_path / "2025-01-01 C", "0_RAW")
        (tmp_path / "not a project" / "misc").mkdir(parents=True)
        assert cleanup.find_projects(tmp_path) == [a, b, c]

    def test_does_not_look_inside_projects(self, tmp_path: Path) -> None:
        project = make_project(tmp_path / "A")
        make_project(project / "1_EDIT" / "nested")
        assert cleanup.find_projects(tmp_path) == [project]

    def test_skips_hidden_directories(self, tmp_path: Path) -> None:
        make_project(tmp_path / ".Trashes" / "A")
        assert cleanup.find_projects(tmp_path) == []

    def test_symlink_loop(self, tmp_path: Path) -> None:
        project = make_project(tmp_path / "2024" / "A")
        (tmp_path / "2024" / "loop").symlink_to(tmp_path)
        assert cleanup.find_projects(tmp_path) == [project]

    @pytest.mark.skipif(running_as_root, reason="root can read any directory")
    def test_skips_unreadable_directories(self, tmp_path: Path, capsys) -> None:
        locked = tmp_path / "locked"
        make_project(locked / "A")
        project = make_project(tmp_path / "B")
        locked.chmod(0o000)
        try:
            assert cleanup.find_projects(tmp_path) == [project]
        finally:
            locked.chmod(0o755)
        assert "Skipping" in capsys.readouterr().err


class TestRemoveFiles:
    def test_remove_dot_files(self, tmp_path: Path) -> None:
        write(tmp_path / "._a.nef")
        write(tmp_path / "0_RAW" / "._b.nef")
        write(tmp_path / "a.nef")
        (tmp_path / "._dir").mkdir()
        cleanup.remove_dot_files(tmp_path, dry_run=False)
        assert sorted(p.name for p in tmp_path.rglob("*")) == [
            "._dir",
            "0_RAW",
            "a.nef",
        ]

    def test_remove_dot_files_dry_run(self, tmp_path: Path, capsys) -> None:
        dot_file = write(tmp_path / "._a.nef")
        cleanup.remove_dot_files(tmp_path, dry_run=True)
        assert dot_file.exists()
        assert str(dot_file) in capsys.readouterr().out

    def test_remove_subdir_files(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        write(outside / "kept.txt", "kept")
        edit = tmp_path / "project" / "1_EDIT"
        write(edit / "a.tif")
        write(edit / "sub" / "b.tif")
        (edit / "link-to-dir").symlink_to(outside)
        (edit / "link-to-file").symlink_to(outside / "kept.txt")
        (edit / "broken-link").symlink_to(tmp_path / "missing")

        cleanup.remove_subdir_files(tmp_path / "project", "1_EDIT", dry_run=False)

        assert list(edit.iterdir()) == []
        # only the links are removed, never what they point to
        assert (outside / "kept.txt").read_text() == "kept"

    def test_remove_subdir_files_dry_run(self, tmp_path: Path) -> None:
        write(tmp_path / "1_EDIT" / "a.tif")
        cleanup.remove_subdir_files(tmp_path, "1_EDIT", dry_run=True)
        assert (tmp_path / "1_EDIT" / "a.tif").exists()

    def test_missing_subdir(self, tmp_path: Path) -> None:
        cleanup.remove_subdir_files(tmp_path, "2_EXPORT", dry_run=False)


class TestContentDifference:
    def test_same_content(self, tmp_path: Path) -> None:
        a, b = write(tmp_path / "a", "same"), write(tmp_path / "b", "same")
        assert cleanup.get_content_difference(a, b) is None

    def test_different_size(self, tmp_path: Path) -> None:
        a, b = write(tmp_path / "a", "short"), write(tmp_path / "b", "longer")
        assert cleanup.get_content_difference(a, b) == ("5 bytes", "6 bytes")

    def test_same_size_different_content(self, tmp_path: Path) -> None:
        a, b = write(tmp_path / "a", "aaaa"), write(tmp_path / "b", "bbbb")
        a_info, b_info = cleanup.get_content_difference(a, b)
        assert a_info == f"MD5:{cleanup.get_file_md5_hash(a)}"
        assert b_info == f"MD5:{cleanup.get_file_md5_hash(b)}"
        assert a_info != b_info


class TestHardlinks:
    def test_replace_with_hardlink(self, tmp_path: Path) -> None:
        source, target = write(tmp_path / "raw", "x"), write(tmp_path / "select", "x")
        cleanup.replace_with_hardlink(target, source)
        assert target.samefile(source)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["raw", "select"]

    def test_replace_with_hardlink_failure_keeps_target(self, tmp_path: Path) -> None:
        target = write(tmp_path / "select", "original")
        with pytest.raises(OSError):
            cleanup.replace_with_hardlink(target, tmp_path / "missing")
        assert target.read_text() == "original"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["select"]

    def test_are_hardlinks_supported(self, tmp_path: Path) -> None:
        assert cleanup.are_hardlinks_supported(tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_support_probed_once_per_filesystem(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        probed: list[Path] = []
        monkeypatch.setattr(
            cleanup, "are_hardlinks_supported", lambda p: probed.append(p) or True
        )
        support = cleanup.HardlinkSupport(dry_run=False)
        assert support.is_supported(tmp_path)
        assert support.is_supported(tmp_path)
        assert probed == [tmp_path]

    def test_not_probed_in_dry_run(self, tmp_path: Path, monkeypatch) -> None:
        def probe(path: Path) -> bool:
            raise AssertionError("probing writes to the filesystem")

        monkeypatch.setattr(cleanup, "are_hardlinks_supported", probe)
        assert cleanup.HardlinkSupport(dry_run=True).is_supported(tmp_path)

    def test_hardlink_select_files(self, tmp_path: Path, capsys) -> None:
        raw = tmp_path / "0_RAW"
        write(raw / "same.nef", "x")
        write(tmp_path / "same.nef", "x")
        write(raw / "edited.nef", "x")
        write(tmp_path / "edited.nef", "y")
        write(raw / "only-raw.nef", "x")
        write(tmp_path / "only-select.nef", "x")

        cleanup.hardlink_select_files(tmp_path, dry_run=False)

        assert (tmp_path / "same.nef").samefile(raw / "same.nef")
        assert not (tmp_path / "edited.nef").samefile(raw / "edited.nef")
        assert (tmp_path / "edited.nef").read_text() == "y"
        assert "edited.nef content (MD5:" in capsys.readouterr().out

    def test_hardlink_select_files_dry_run(self, tmp_path: Path) -> None:
        write(tmp_path / "0_RAW" / "same.nef", "x")
        write(tmp_path / "same.nef", "x")
        cleanup.hardlink_select_files(tmp_path, dry_run=True)
        assert not (tmp_path / "same.nef").samefile(tmp_path / "0_RAW" / "same.nef")


class TestSetFilesPermissions:
    def test_permissions(self, tmp_path: Path) -> None:
        raw = write(tmp_path / "0_RAW" / "a.nef", mode=0o755)
        select = write(tmp_path / "b.nef", mode=0o664)
        sidecars = [
            write(tmp_path / name, mode=mode)
            for name, mode in [("b.xmp", 0o777), ("c.XMP", 0o600), ("d.fpxmp", 0o666)]
        ]
        cleanup.set_files_permissions(tmp_path, dry_run=False)
        assert mode_of(raw) == 0o444
        assert mode_of(select) == 0o444
        assert [mode_of(s) for s in sidecars] == [0o644, 0o644, 0o644]

    def test_hardlinked_select_is_handled_once(self, tmp_path: Path, capsys) -> None:
        raw = write(tmp_path / "0_RAW" / "a.nef", mode=0o644)
        os.link(raw, tmp_path / "a.nef")
        cleanup.set_files_permissions(tmp_path, dry_run=False)
        assert capsys.readouterr().out.splitlines() == [
            f"{cleanup.INDENT}✔️ 0o444 0_RAW/a.nef"
        ]

    def test_dry_run(self, tmp_path: Path, capsys) -> None:
        raw = write(tmp_path / "0_RAW" / "a.nef", mode=0o644)
        cleanup.set_files_permissions(tmp_path, dry_run=True)
        assert mode_of(raw) == 0o644
        assert "0o444 0_RAW/a.nef" in capsys.readouterr().out

    def test_unchanged_files_are_not_listed(self, tmp_path: Path, capsys) -> None:
        write(tmp_path / "0_RAW" / "a.nef", mode=0o444)
        write(tmp_path / "a.xmp", mode=0o644)
        cleanup.set_files_permissions(tmp_path, dry_run=False)
        assert capsys.readouterr().out == ""


class TestCleanupLibrary:
    def test_all_steps(self, tmp_path: Path) -> None:
        project = make_project(tmp_path / "2024-05-01 A")
        write(project / "0_RAW" / "a.nef", "raw", mode=0o644)
        write(project / "a.nef", "raw", mode=0o644)
        write(project / "a.xmp", mode=0o600)
        write(project / "._a.nef")
        write(project / "1_EDIT" / "a.tif")
        write(project / "2_EXPORT" / "a.jpg")
        options = cleanup.CleanupOptions(
            remove_dotfiles=True,
            remove_edits=True,
            remove_exports=True,
            hardlink_selects=True,
            fix_permissions=True,
            dry_run=False,
        )

        assert cleanup.cleanup_photo_library(tmp_path, options) == []

        assert not (project / "._a.nef").exists()
        assert list((project / "1_EDIT").iterdir()) == []
        assert list((project / "2_EXPORT").iterdir()) == []
        assert (project / "a.nef").samefile(project / "0_RAW" / "a.nef")
        assert mode_of(project / "a.nef") == 0o444
        assert mode_of(project / "a.xmp") == 0o644

    def test_failed_file_does_not_stop_other_files_and_steps(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        project = make_project(tmp_path / "A")
        for name in ("a.nef", "b.nef"):
            write(project / "0_RAW" / name, name, mode=0o644)
            write(project / name, name, mode=0o644)
        write(project / "a.xmp", mode=0o600)
        write(project / "1_EDIT" / "a.tif")
        original_replace = cleanup.replace_with_hardlink

        def replace_with_hardlink(target: Path, source: Path) -> None:
            if target.name == "a.nef":
                raise PermissionError(13, "Permission denied", str(target))
            original_replace(target, source)

        monkeypatch.setattr(cleanup, "replace_with_hardlink", replace_with_hardlink)
        options = cleanup.CleanupOptions(True, True, False, True, True, False)

        assert cleanup.cleanup_photo_library(tmp_path, options) == [project]
        assert not (project / "a.nef").samefile(project / "0_RAW" / "a.nef")
        assert (project / "b.nef").samefile(project / "0_RAW" / "b.nef")
        # later steps still run
        assert mode_of(project / "a.nef") == 0o444
        assert mode_of(project / "a.xmp") == 0o644

    @pytest.mark.skipif(running_as_root, reason="root can delete any file")
    def test_undeletable_files(self, tmp_path: Path, capsys) -> None:
        project = make_project(tmp_path / "A")
        locked = project / "1_EDIT" / "locked"
        write(locked / "a.tif")
        write(project / "1_EDIT" / "b.tif")
        raw = write(project / "0_RAW" / "a.nef", mode=0o644)
        locked.chmod(0o555)
        try:
            failures = cleanup.cleanup_project(
                project,
                dataclasses.replace(ALL_OFF, remove_edits=True, fix_permissions=True),
                None,
            )
        finally:
            locked.chmod(0o755)
        assert failures == [
            f"{locked / 'a.tif'}: Permission denied",
            f"{locked}: Directory not empty",
        ]
        assert sorted(p.name for p in (project / "1_EDIT").rglob("*")) == [
            "a.tif",
            "locked",
        ]
        assert mode_of(raw) == 0o444  # the next step still ran

    def test_dry_run_changes_nothing(self, tmp_path: Path) -> None:
        project = make_project(tmp_path / "A")
        files = [
            write(project / "0_RAW" / "a.nef", "raw", mode=0o644),
            write(project / "a.nef", "raw", mode=0o644),
            write(project / "._a.nef"),
            write(project / "1_EDIT" / "a.tif"),
            write(project / "2_EXPORT" / "a.jpg"),
        ]
        before = {p: (p.stat().st_ino, mode_of(p)) for p in files}
        options = cleanup.CleanupOptions(True, True, True, True, True, dry_run=True)

        cleanup.cleanup_photo_library(tmp_path, options)

        assert {p: (p.stat().st_ino, mode_of(p)) for p in files} == before
        assert sorted(p.name for p in project.iterdir()) == [
            "._a.nef", "0_RAW", "1_EDIT", "2_EXPORT", "a.nef"
        ]  # fmt: skip

    def test_failing_project_does_not_stop_others(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        a = make_project(tmp_path / "A")
        b = make_project(tmp_path / "B")
        cleaned: list[Path] = []

        def cleanup_project(project: Path, options, hardlinks) -> list[str]:
            if project == a:
                raise PermissionError(13, "Permission denied", str(project))
            cleaned.append(project)
            return []

        monkeypatch.setattr(cleanup, "cleanup_project", cleanup_project)
        assert cleanup.cleanup_photo_library(tmp_path, ALL_OFF) == [a]
        assert cleaned == [b]
        assert "Permission denied" in capsys.readouterr().err

    @pytest.mark.parametrize(("fail", "exit_code"), [(False, 0), (True, 1)])
    def test_main_exit_code(
        self, tmp_path: Path, monkeypatch, fail: bool, exit_code: int
    ) -> None:
        monkeypatch.setattr(
            cleanup,
            "cleanup_photo_library",
            lambda library, options: [library] if fail else [],
        )
        monkeypatch.setattr(sys, "argv", ["cleanup-photo-library.py", str(tmp_path)])
        assert cleanup.main() == exit_code


class TestUndecodableFileNames:
    def test_configure_output(self, monkeypatch) -> None:
        assert_configure_output(cleanup, monkeypatch)

    def test_cleanup(self, tmp_path: Path, strict_output_env) -> None:
        project = make_project(tmp_path / "A")
        edit = undecodable_path(project / "1_EDIT", "a", ".tif")
        edit.touch()
        dot_file = undecodable_path(project, "._b", ".nef")
        dot_file.touch()

        result = run_script(
            "cleanup-photo-library.py", [str(tmp_path)], tmp_path, strict_output_env
        )

        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert b"1_EDIT/a\xff.tif" in result.stdout
        assert not edit.exists()
        assert not dot_file.exists()
