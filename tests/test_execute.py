from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from harness import app_name, run_pipx_cli, write_wheel
from package_info import PKG
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.util import get_venv_paths

if TYPE_CHECKING:
    from pytest_mock import MockerFixture, MockType


@pytest.mark.parametrize(
    ("setup_commands", "environment_name", "application"),
    [
        pytest.param([["install", "requests==2.31.0", "--include-deps"]], "requests", "normalizer", id="dependency"),
        pytest.param(
            [["install", "pycowsay"], ["inject", "pycowsay", "black"]],
            "pycowsay",
            "black",
            id="injected",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_execute_runs_recorded_app(
    mocker: MockerFixture,
    setup_commands: list[list[str]],
    environment_name: str,
    application: str,
) -> None:
    for setup_command in setup_commands:
        assert not run_pipx_cli(setup_command)
    boundary: Final[MockType] = mocker.patch.object(
        importlib.import_module("pipx.commands.execute"),
        "exec_app",
        autospec=True,
        side_effect=RuntimeError("exec"),
    )

    with pytest.raises(RuntimeError, match="exec"):
        run_pipx_cli(["exec", environment_name, application, "--version"])

    command: Final[list[str | Path]] = boundary.call_args.args[0]
    environment: Final[dict[str, str]] = boundary.call_args.kwargs["env"]
    venv_dir: Final[Path] = CTX.venvs / environment_name
    bin_dir: Final[Path] = get_venv_paths(venv_dir)[0]
    assert (
        Path(command[0]),
        command[1:],
        environment["VIRTUAL_ENV"],
        environment["PATH"].split(os.pathsep)[0],
    ) == (bin_dir / app_name(application), ["--version"], str(venv_dir), str(bin_dir))


@pytest.mark.usefixtures("pipx_temp_env")
def test_execute_rejects_unknown_app(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()

    assert run_pipx_cli(["exec", "pycowsay", "missing"]) == 1

    assert " ".join(capsys.readouterr().err.split()) == (
        "Application 'missing' was not found in environment 'pycowsay'. Available applications: pycowsay"
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_execute_rejects_unknown_environment(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["exec", "missing", "app"]) == 1

    assert capsys.readouterr().err == "pipx does not manage environment 'missing'.\n"


@pytest.mark.usefixtures("pipx_temp_env")
def test_execute_rejects_missing_recorded_app(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    app_path: Final[Path] = get_venv_paths(CTX.venvs / "pycowsay")[0] / app_name("pycowsay")
    app_path.unlink()
    capsys.readouterr()

    assert run_pipx_cli(["exec", "pycowsay", "pycowsay"]) == 1

    assert " ".join(capsys.readouterr().err.split()) == (
        f"Application 'pycowsay' is missing from environment 'pycowsay' at {app_path}. "
        "Reinstall it with `pipx reinstall pycowsay`."
    )


def test_execute_rejects_outside_app(
    installed_pycowsay: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    metadata: Final[PipxMetadata] = PipxMetadata(installed_pycowsay)
    outside = tmp_path / app_name("pycowsay")
    outside.touch()
    metadata.main_package.resources.app_paths[0] = outside
    metadata.write()
    boundary: Final[MockType] = mocker.patch.object(
        importlib.import_module("pipx.commands.execute"), "exec_app", autospec=True
    )

    assert run_pipx_cli(["exec", "pycowsay", "pycowsay"]) == 1

    assert "outside" in capsys.readouterr().err
    boundary.assert_not_called()


@pytest.mark.parametrize(
    ("inject_flags", "app", "expected"),
    [
        pytest.param((), "pycowsay@1", "pycowsay", id="installed-with-suffix"),
        pytest.param(("--with-suffix",), "black@1", "black", id="injected-with-suffix"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_execute_runs_suffixed_app(
    mocker: MockerFixture, inject_flags: tuple[str, ...], app: str, expected: str
) -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=@1"])
    assert not run_pipx_cli(["inject", "pycowsay@1", PKG["black"]["spec"], "--include-apps", *inject_flags])
    boundary: Final[MockType] = mocker.patch.object(
        importlib.import_module("pipx.commands.execute"),
        "exec_app",
        autospec=True,
        side_effect=RuntimeError("exec"),
    )

    with pytest.raises(RuntimeError, match="exec"):
        run_pipx_cli(["exec", "pycowsay@1", app, "--version"])

    command: Final[list[str | Path]] = boundary.call_args.args[0]
    assert Path(command[0]) == get_venv_paths(CTX.venvs / "pycowsay@1")[0] / app_name(expected)


@pytest.mark.parametrize(
    "app",
    [
        pytest.param("tool3.12@1", id="current-name"),
        # pipx 1.17.14 and earlier put the suffix before the last dot, and the app keeps that name until exposed again;
        # on Windows that dot was the one before exe, so the legacy and current names match there
        pytest.param(
            "tool3@1.12",
            id="legacy-name",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="legacy name equals the current one"),
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_execute_runs_dotted_suffixed_app(tmp_path: Path, mocker: MockerFixture, app: str) -> None:
    assert not run_pipx_cli(["install", str(write_wheel(tmp_path, "tool3.12", "1.0")), "--suffix=@1"])
    boundary: Final[MockType] = mocker.patch.object(
        importlib.import_module("pipx.commands.execute"),
        "exec_app",
        autospec=True,
        side_effect=RuntimeError("exec"),
    )

    with pytest.raises(RuntimeError, match="exec"):
        run_pipx_cli(["exec", "tool3.12@1", app])

    command: Final[list[str | Path]] = boundary.call_args.args[0]
    assert Path(command[0]) == get_venv_paths(CTX.venvs / "tool3-12@1")[0] / app_name("tool3.12")
