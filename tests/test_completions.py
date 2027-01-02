from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING, Final

import pytest

from harness import run_pipx_cli
from pipx.main import InstalledVenvsCompleter
from pipx.venv import VenvContainer

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture, MockType


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["completions"])
    assert "Add the command for your shell" in capsys.readouterr().out


def test_installed_venvs_noncanonical_prefix(tmp_path: Path) -> None:
    (tmp_path / "my-pkg").mkdir()

    assert InstalledVenvsCompleter(VenvContainer(tmp_path)).use("my__p") == ["my__pkg"]


def test_installed_venvs_defers_listing(tmp_path: Path, mocker: MockerFixture) -> None:
    venv_container: Final[VenvContainer] = VenvContainer(tmp_path)
    iter_venv_dirs: Final[MockType] = mocker.spy(venv_container, "iter_venv_dirs")
    completer: Final[InstalledVenvsCompleter] = InstalledVenvsCompleter(venv_container)

    iter_venv_dirs.assert_not_called()
    assert (completer.use(""), completer.use("")) == ([], [])
    iter_venv_dirs.assert_called_once_with()


@pytest.mark.parametrize("command", [pytest.param("pin", id="pin"), pytest.param("unpin", id="unpin")])
def test_environment_argument(tmp_path: Path, command: str) -> None:
    (tmp_path / "venvs" / "my-pkg").mkdir(parents=True)
    line: Final[str] = f"pipx {command} my"
    output: Final[Path] = tmp_path / "completions"

    subprocess.run(
        [sys.executable, "-m", "pipx"],
        env={
            **os.environ,
            "PIPX_HOME": str(tmp_path),
            "_ARGCOMPLETE": "1",
            "_ARGCOMPLETE_STDOUT_FILENAME": str(output),
            "COMP_LINE": line,
            "COMP_POINT": str(len(line)),
        },
        check=True,
    )

    assert output.read_text(encoding="utf-8").strip() == "my-pkg"
