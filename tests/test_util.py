from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from pipx.constants import WINDOWS
from pipx.redact import redact_url_credentials
from pipx.util import PipxError, cli_operand_path, full_package_description, reject_empty_index, which_on_path

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


def test_full_package_description_of_bare_spec_hides_url_credentials() -> None:
    spec: Final[str] = "helper @ http://u:s3cr3ttok@host/helper-1.0-py3-none-any.whl"

    assert full_package_description(spec, spec) == redact_url_credentials(spec)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        pytest.param("-q", f".{os.sep}-q", id="leading-dash"),
        pytest.param("-", f".{os.sep}-", id="single-dash"),
        pytest.param("./-q", f".{os.sep}-q", id="dot-slash"),
        pytest.param("script.py", "script.py", id="ordinary"),
        pytest.param("subdir/-q", f"subdir{os.sep}-q", id="nested"),
    ],
)
def test_cli_operand_path(path: str, expected: str) -> None:
    assert cli_operand_path(Path(path)) == expected


@pytest.mark.skipif(not WINDOWS, reason="PATHEXT applies on Windows")
@pytest.mark.parametrize(
    "command", [pytest.param("helper", id="bare"), pytest.param("helper.tool", id="with-extension")]
)
def test_which_on_path_uses_configured_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    (executable := tmp_path / "helper.tool").touch()
    (tmp_path / "helper.exe").touch()
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PATHEXT", ".tool;.exe")

    assert which_on_path(command) == str(executable)


@pytest.mark.skipif(not WINDOWS, reason="checks the Windows PATH lookup")
def test_which_on_path_continues_after_unreadable_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    (available := tmp_path / "available").mkdir()
    (executable := available / "helper.exe").touch()
    denied: Final[Path] = tmp_path / "denied"
    monkeypatch.setenv("PATH", f"{denied}{os.pathsep}{available}")
    monkeypatch.setenv("PATHEXT", ".exe")

    def is_file(path: Path) -> bool:
        if path.parent == denied:
            raise PermissionError(path)
        return path == executable

    mocker.patch.object(Path, "is_file", autospec=True, side_effect=is_file)

    assert which_on_path("helper") == str(executable)


@pytest.mark.parametrize(
    ("pip_args", "expected_option"),
    [
        pytest.param(["--pypi-url", ""], "--pypi-url", id="pypi-url-separate"),
        pytest.param(["--pypi-url=   "], "--pypi-url", id="pypi-url-equals"),
        pytest.param(["-i   "], "-i", id="short-attached-whitespace"),
        pytest.param(["-qi", ""], "-i", id="clustered-short-separate"),
        pytest.param(["-qi="], "-i", id="clustered-short-equals"),
        pytest.param(["-qi   "], "-i", id="clustered-short-whitespace"),
    ],
)
def test_reject_empty_index_rejects_aliases_and_short_forms(pip_args: list[str], expected_option: str) -> None:
    with pytest.raises(PipxError, match=f"^{expected_option} is empty; pass the index URL or leave the option out$"):
        reject_empty_index(pip_args)


@pytest.mark.parametrize(
    "pip_args",
    [
        pytest.param(["--", "--index-url", ""], id="after-separator"),
        pytest.param(["--", "-i="], id="short-after-separator"),
        pytest.param(["-f/tmp/index", ""], id="other-short-option-containing-i"),
        pytest.param(["-qi", "https://example.com/simple"], id="clustered-short-valid"),
        pytest.param(["--pypi-url", "https://example.com/simple"], id="pypi-url-valid"),
    ],
)
def test_reject_empty_index_allows_non_empty_and_post_separator_args(pip_args: list[str]) -> None:
    # A valid list or anything after `--` must pass without raising or mutating the input.
    original: Final[list[str]] = list(pip_args)
    reject_empty_index(pip_args)
    assert pip_args == original
