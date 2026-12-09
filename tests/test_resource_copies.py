from __future__ import annotations

from shutil import copy
from typing import TYPE_CHECKING, Final

import pytest

from pipx import resource_copies
from pipx.constants import WINDOWS
from pipx.paths import CTX
from pipx.resource_copies import copy_source, publish_copy

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture


@pytest.fixture
def copy_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(type(CTX), "home", property(lambda _: tmp_path))
    return tmp_path


@pytest.fixture
def case_insensitive_copy_directory(copy_directory: Path) -> Path:
    (probe := copy_directory / "Probe").touch()
    if not probe.with_name("probe").exists():
        pytest.skip("requires case-insensitive paths")
    probe.unlink()
    return copy_directory


@pytest.mark.skipif(not WINDOWS, reason="checks Windows path spelling")
def test_copy_source_finds_windows_case_alias(case_insensitive_copy_directory: Path) -> None:
    (source := case_insensitive_copy_directory / "launcher.exe").write_bytes(b"app")
    destination: Final[Path] = case_insensitive_copy_directory / "Tool.exe"
    assert publish_copy(source, source.resolve(), destination, replace=False)

    assert copy_source(destination.with_name("tool.exe")) == source.resolve()


@pytest.mark.skipif(not WINDOWS, reason="checks Windows path spelling")
def test_publish_copy_refreshes_case_renamed_source(case_insensitive_copy_directory: Path) -> None:
    (source := case_insensitive_copy_directory / "Launcher.exe").write_bytes(b"old")
    destination: Final[Path] = case_insensitive_copy_directory / "Tool.exe"
    assert publish_copy(source, source.resolve(), destination, replace=False)
    recased_source: Final[Path] = source.rename(source.with_name("intermediate.exe")).rename(
        source.with_name("launcher.exe")
    )
    recased_source.write_bytes(b"new")
    recased_destination: Final[Path] = destination.with_name("tool.exe")

    assert publish_copy(recased_source, recased_source.resolve(), recased_destination, replace=False)

    assert (str(copy_source(destination)), recased_destination.resolve().name, recased_destination.read_bytes()) == (
        str(recased_source.resolve()),
        recased_destination.name,
        b"new",
    )


@pytest.fixture
def case_sensitive_copy_directory(copy_directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (probe := copy_directory / "Probe").touch()
    if probe.with_name("probe").exists():
        pytest.skip("requires case-sensitive paths")
    probe.unlink()
    monkeypatch.setattr(resource_copies, "WINDOWS", True)
    return copy_directory


def test_copy_receipts_distinguish_case_sensitive_names(case_sensitive_copy_directory: Path) -> None:
    (upper_source := case_sensitive_copy_directory / "Launcher.exe").write_bytes(b"upper")
    (lower_source := case_sensitive_copy_directory / "launcher.exe").write_bytes(b"lower")
    upper_destination: Final[Path] = case_sensitive_copy_directory / "Tool.exe"
    lower_destination: Final[Path] = case_sensitive_copy_directory / "tool.exe"
    assert publish_copy(upper_source, upper_source.resolve(), upper_destination, replace=False)
    assert publish_copy(lower_source, lower_source.resolve(), lower_destination, replace=False)

    assert not publish_copy(lower_source, lower_source.resolve(), upper_destination, replace=False)
    assert (str(copy_source(upper_destination)), str(copy_source(lower_destination))) == (
        str(upper_source.resolve()),
        str(lower_source.resolve()),
    )


@pytest.mark.parametrize(
    "contents",
    [pytest.param("[]", id="unexpected-format"), pytest.param("{", id="incomplete-json")],
)
def test_unreadable_receipt_preserves_existing_copy(copy_directory: Path, contents: str) -> None:
    (source := copy_directory / "source").write_bytes(b"first version")
    destination: Final[Path] = copy_directory / "installed"
    assert publish_copy(source, source, destination, replace=False)
    (receipt,) = (CTX.home / ".exposed-copies").glob("*.json")
    receipt.write_text(contents, encoding="utf-8")
    source.write_bytes(b"second version")

    assert not publish_copy(source, source, destination, replace=False)

    assert (copy_source(destination), destination.read_bytes()) == (None, b"first version")


def test_directory_replacing_a_copy_survives_publication(copy_directory: Path) -> None:
    (source := copy_directory / "source").touch()
    destination: Final[Path] = copy_directory / "installed"
    assert publish_copy(source, source, destination, replace=False)
    destination.unlink()
    destination.mkdir()
    (kept := destination / "notes").write_text("my notes", encoding="utf-8")

    assert not publish_copy(source, source, destination, replace=True)

    assert (copy_source(destination), kept.read_text(encoding="utf-8")) == (None, "my notes")


def test_missing_windows_source_retains_its_copy(copy_directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resource_copies, "WINDOWS", True)
    (previous := copy_directory / "old.exe").write_bytes(b"installed")
    destination: Final[Path] = copy_directory / "launcher.exe"
    assert publish_copy(previous, previous, destination, replace=False)
    previous.unlink()
    (replacement := copy_directory / "new.exe").write_bytes(b"replacement")

    assert not publish_copy(replacement, replacement, destination, replace=False)

    assert (copy_source(destination), destination.read_bytes()) == (previous, b"installed")


def test_failed_staged_copy_preserves_destination_and_receipt(copy_directory: Path, mocker: MockerFixture) -> None:
    (original := copy_directory / "old").write_bytes(b"original")
    destination: Final[Path] = copy_directory / "installed"
    assert publish_copy(original, original, destination, replace=False)
    (receipt,) = (CTX.home / ".exposed-copies").glob("*.json")
    previous: Final[bytes] = receipt.read_bytes()

    def invalidate_staged_copy(source: Path, staged: Path) -> Path:
        copy(source, staged)
        staged.unlink()
        staged.mkdir()
        return staged

    (replacement := copy_directory / "new").write_bytes(b"updated")
    copier = mocker.patch("shutil.copy", autospec=True, side_effect=invalidate_staged_copy)
    with pytest.raises(FileNotFoundError) as error:
        publish_copy(replacement, replacement, destination, replace=True)

    assert (error.value.args, destination.read_bytes(), copy_source(destination), receipt.read_bytes()) == (
        (copier.call_args.args[1],),
        b"original",
        original,
        previous,
    )
    mocker.stop(copier)
    assert publish_copy(replacement, replacement, destination, replace=True)
    assert (destination.read_bytes(), copy_source(destination)) == (b"updated", replacement)
