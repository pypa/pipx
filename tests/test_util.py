from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from harness import SKIP_IF_WINDOWS
from pipx.redact import redact_url_credentials
from pipx.util import full_package_description, is_venv_resource_path

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


def test_full_package_description_of_bare_spec_hides_url_credentials() -> None:
    spec: Final[str] = "helper @ http://u:s3cr3ttok@host/helper-1.0-py3-none-any.whl"

    assert full_package_description(spec, spec) == redact_url_credentials(spec)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        pytest.param("alias/venv/bin/tool", True, id="home-alias"),
        pytest.param("home/venv/bin/tool", True, id="cache-linked-file"),
        pytest.param("other/venv/bin/tool", False, id="different-home"),
    ],
)
def test_venv_resource_path_checks_resolved_parent(tmp_path: Path, entry: str, expected: bool) -> None:
    (bin_dir := tmp_path / "home" / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(tmp_path / "home", target_is_directory=True)
    (cache_file := tmp_path / "cache-file").touch()
    (bin_dir / "tool").symlink_to(cache_file)

    assert is_venv_resource_path(tmp_path / entry, bin_dir, bin_dir.parent) is expected


def test_venv_resource_path_requires_absolute_entry(tmp_path: Path) -> None:
    assert not is_venv_resource_path(Path("tool"), tmp_path, tmp_path.parent)


def test_venv_resource_path_handles_resolution_error(tmp_path: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(Path, "resolve", autospec=True, side_effect=OSError("resolution failed"))

    assert not is_venv_resource_path(tmp_path / "tool", tmp_path, tmp_path.parent)


def test_venv_resource_directory_must_belong_to_environment(tmp_path: Path) -> None:
    (venv_root := tmp_path / "venv").mkdir()
    (outside := tmp_path / "other").mkdir()
    (outside / "resource").touch()

    assert not is_venv_resource_path(outside / "resource", outside, venv_root)
