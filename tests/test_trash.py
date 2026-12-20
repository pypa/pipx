from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from pipx.paths import CTX
from pipx.trash import rmdir, rmdir_via_trash, safe_unlink

if TYPE_CHECKING:
    from pytest_mock import MockerFixture, MockType


def test_rmdir_without_safe_rm_is_non_fatal_for_locked_files(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    (locked_dir := tmp_path / "locked").mkdir()
    (locked_dir / "locked.dll").write_text("locked")
    rmtree: Final[MockType] = mocker.patch("pipx.trash.shutil.rmtree", autospec=True)

    with caplog.at_level(logging.WARNING, logger="pipx.trash"):
        rmdir(locked_dir, safe_rm=False)

    rmtree.assert_called_once_with(locked_dir, ignore_errors=True)
    assert locked_dir.is_dir()
    assert f"Failed to delete {locked_dir}. You may need to delete it manually." in caplog.text


def test_rmdir_with_safe_rm_is_non_fatal_when_move_fails(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    (path := tmp_path / "locked").mkdir()
    mocker.patch("pipx.trash.shutil.rmtree", autospec=True)
    mocker.patch.object(Path, "rename", side_effect=PermissionError("locked directory"), autospec=True)
    monkeypatch.setattr(type(CTX), "trash", property(lambda _self: tmp_path / "trash"))

    with caplog.at_level(logging.WARNING, logger="pipx.trash"):
        rmdir(path)

    assert path.is_dir()
    assert f"Failed to move {path} to the trash" in caplog.text


@pytest.mark.parametrize(
    ("platform", "error"),
    [
        pytest.param("win32", OSError("cross-device link"), id="cross-device"),
        pytest.param("linux", PermissionError(), id="read-only-trash"),
    ],
)
def test_rmdir_via_trash_removes_in_place_when_the_move_fails(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path, platform: str, error: OSError
) -> None:
    monkeypatch.setattr("sys.platform", platform)
    (path := tmp_path / "venv").mkdir()
    mocker.patch.object(Path, "rename", autospec=True, side_effect=error)
    monkeypatch.setattr(type(CTX), "trash", property(lambda _self: tmp_path / "trash"))

    rmdir_via_trash(path)

    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["trash"]


def test_rmdir_via_trash_leaves_a_locked_directory_whole(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    (path := tmp_path / "venv").mkdir()
    monkeypatch.setattr("sys.platform", "win32")
    (path / "pipx_metadata.json").write_text("{}", encoding="utf-8")
    (path / "locked.dll").touch()
    mocker.patch.object(Path, "rename", autospec=True, side_effect=PermissionError("locked directory"))
    monkeypatch.setattr(type(CTX), "trash", property(lambda _self: tmp_path / "trash"))

    with caplog.at_level(logging.WARNING, logger="pipx.trash"):
        rmdir_via_trash(path)

    assert (path / "pipx_metadata.json").is_file()
    assert (path / "locked.dll").is_file()
    assert f"Failed to move {path} to the trash. Leaving it in place" in caplog.text


def test_uninstall_when_trash_creation_fails(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> None:
    monkeypatch.setattr("sys.platform", "win32")
    (path := tmp_path / "venv").mkdir()
    mocker.patch.object(Path, "mkdir", autospec=True, side_effect=PermissionError)

    rmdir_via_trash(path)

    assert not path.exists()


def test_safe_unlink_leaves_the_link_target_unread(tmp_path: Path, mocker: MockerFixture) -> None:
    (target := tmp_path / "app").touch()
    (link := tmp_path / "launcher").symlink_to(target)
    mocker.patch.object(Path, "is_file", autospec=True, side_effect=PermissionError)

    safe_unlink(link)

    assert (link.is_symlink(), target.exists()) == (False, True)


def test_safe_unlink_handles_existing_trash_directory(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> None:
    (file := tmp_path / "locked").write_text("content")
    (trash_dir := tmp_path / "trash").mkdir()
    monkeypatch.setattr(type(CTX), "trash", property(lambda _self: trash_dir))
    mocker.patch.object(Path, "unlink", side_effect=PermissionError("locked file"), autospec=True)

    safe_unlink(file)

    assert not file.exists()
    assert [path.read_text() for path in trash_dir.iterdir()] == ["content"]
