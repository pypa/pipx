from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from pipx import resource_copies
from pipx.constants import WINDOWS
from pipx.paths import CTX
from pipx.resource_copies import copy_source, publish_copy

if TYPE_CHECKING:
    from pathlib import Path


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
