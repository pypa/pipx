from __future__ import annotations

import json
import shutil
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from harness import SKIP_IF_WINDOWS, app_name, current_log_file, run_pipx_cli
from pipx import paths
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pytest_mock import MockerFixture


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_removes_the_installed_packages(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["reset", "--yes"])
    capsys.readouterr()

    assert not run_pipx_cli(["list", "--short"])

    assert not capsys.readouterr().out


@pytest.fixture
def installed_pycowsay(installed_pycowsay: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    # reset deletes the shared libraries; point it at a stand-in so the worker's session copy, which every later test
    # reuses, does not have to be rebuilt
    (shared_libs := tmp_path / "reset-shared-libs").mkdir()
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_SHARED_LIBS", shared_libs)
    CTX.make_local()
    return installed_pycowsay


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_unlinks_the_apps() -> None:
    app: Final[Path] = CTX.bin_dir / app_name("pycowsay")
    assert app.exists() or app.is_symlink()

    assert not run_pipx_cli(["reset", "--yes"])

    assert (app.exists(), app.is_symlink()) == (False, False)


@pytest.mark.parametrize(
    "location",
    [
        pytest.param("venvs", id="venvs"),
        pytest.param("venv_cache", id="cache"),
        pytest.param("standalone_python_cachedir", id="interpreters"),
    ],
)
@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_removes_the_pipx_state(location: str) -> None:
    target: Final[Path] = getattr(CTX, location)
    target.mkdir(parents=True, exist_ok=True)

    assert not run_pipx_cli(["reset", "--yes"])

    assert not target.is_dir()


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_keeps_the_log_it_writes() -> None:
    stale: Final[Path] = CTX.logs / "cmd_stale.log"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.touch()

    assert not run_pipx_cli(["reset", "--yes"])

    assert list(CTX.logs.iterdir()) == [CTX.log_file]


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_dry_run_lists_what_it_would_remove(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["reset", "--dry-run"])

    reported: Final[str] = capsys.readouterr().out
    assert (
        f"Would remove {CTX.venvs}" in reported,
        f"Would remove {CTX.bin_dir / app_name('pycowsay')}" in reported,
    ) == (True, True)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_dry_run_omits_resources_in_a_writable_directory(capsys: pytest.CaptureFixture[str]) -> None:
    CTX.bin_dir.chmod(0o777)
    assert not run_pipx_cli(["reset", "--dry-run", "--output", "json"])

    removed = json.loads(capsys.readouterr().out)["data"]["removed"]
    assert (str(CTX.venvs) in removed, str(CTX.bin_dir / app_name("pycowsay")) in removed) == (True, False)


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_dry_run_keeps_everything(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["reset", "--dry-run"])
    capsys.readouterr()

    assert not run_pipx_cli(["list", "--short"])

    assert capsys.readouterr().out == "pycowsay 0.0.0.2\n"


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_json_reports_what_it_removed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["reset", "--yes", "--output", "json"])

    assert json.loads(capsys.readouterr().out) == {
        "command": ["reset"],
        "data": {
            "packages": ["pycowsay"],
            "removed": [
                str(CTX.venvs),
                str(CTX.shared_libs),
                str(CTX.venv_cache),
                str(CTX.standalone_python_cachedir),
                str(CTX.logs),
                str(CTX.trash),
            ],
        },
        "pipx_result_version": "1",
        "errors": [],
        "exit_code": 0,
        "status": "success",
    }


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_reports_failed_removal_json(
    block_directory: Callable[[Path], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = block_directory(CTX.venv_cache)
    assert run_pipx_cli(["reset", "--yes", "--output", "json"]) == 1

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert (result["status"], result["exit_code"], result["errors"], captured.err) == (
        "partial",
        1,
        [
            {
                "code": "reset_removal_failed",
                "message": f"Failed to remove {blocked} during reset.",
                "environment": None,
                "package": None,
            }
        ],
        "",
    )
    assert result["data"] == {
        "packages": ["pycowsay"],
        "removed": [
            str(CTX.venvs),
            str(CTX.shared_libs),
            str(CTX.standalone_python_cachedir),
            str(CTX.logs),
            str(CTX.trash),
        ],
    }
    assert blocked.is_dir()


@pytest.mark.usefixtures("installed_pycowsay")
@pytest.mark.parametrize("quiet_args", [pytest.param([], id="normal"), pytest.param(["--quiet"], id="quiet")])
def test_reset_reports_failed_removal_text(
    block_directory: Callable[[Path], Path], capsys: pytest.CaptureFixture[str], quiet_args: list[str]
) -> None:
    blocked = block_directory(CTX.standalone_python_cachedir)
    assert run_pipx_cli(["reset", "--yes", *quiet_args]) == 1

    captured = capsys.readouterr()
    assert "pipx is back to a fresh install" not in captured.out
    assert f"Failed to remove {blocked} during reset." in captured.err
    assert blocked.is_dir()


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_reports_failed_log_cleanup(
    block_directory: Callable[[Path], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = block_directory(CTX.logs / "stale")
    assert run_pipx_cli(["reset", "--yes", "--output", "json"]) == 1

    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["errors"][0]["message"]) == (
        "partial",
        f"Failed to remove {CTX.logs} during reset.",
    )
    assert str(CTX.logs) not in result["data"]["removed"]
    assert (blocked.is_dir(), current_log_file().exists()) == (True, True)


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_reports_trash_created_during_uninstall(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    rmtree = shutil.rmtree

    def remove_outside_trash(path: Path, *, ignore_errors: bool) -> None:
        if not path.is_relative_to(CTX.trash):
            rmtree(path, ignore_errors=ignore_errors)

    assert not CTX.trash.exists()
    mocker.patch.object(shutil, "rmtree", side_effect=remove_outside_trash, autospec=True)
    assert run_pipx_cli(["reset", "--yes", "--output", "json"]) == 1

    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["data"]["packages"]) == ("partial", ["pycowsay"])
    assert [error["message"] for error in result["errors"]] == [f"Failed to remove {CTX.trash} during reset."]
    assert any(CTX.trash.iterdir())


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_reset_reports_total_removal_failure(mocker: MockerFixture, capsys: pytest.CaptureFixture[str]) -> None:
    CTX.logs.mkdir(parents=True, exist_ok=True)
    (stale := CTX.logs / "stale").touch()
    mocker.patch.object(Path, "unlink", side_effect=PermissionError("locked log"), autospec=True)
    mocker.patch.object(shutil, "rmtree", autospec=True)

    assert run_pipx_cli(["reset", "--yes", "--output", "json"]) == 1

    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["data"]["removed"]) == ("error", [])
    assert [error["message"] for error in result["errors"]] == [
        f"Failed to remove {path} during reset."
        for path in (CTX.venvs, CTX.venv_cache, CTX.standalone_python_cachedir, CTX.logs)
    ]
    assert (stale.exists(), current_log_file().exists()) == (True, True)


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_reset_reports_unreadable_logs(mocker: MockerFixture, capsys: pytest.CaptureFixture[str]) -> None:
    iterdir = Path.iterdir

    def list_directory(path: Path) -> Iterator[Path]:
        if path == CTX.logs:
            msg = "unreadable logs"
            raise PermissionError(msg)
        return iterdir(path)

    mocker.patch.object(Path, "iterdir", side_effect=list_directory, autospec=True)
    assert run_pipx_cli(["reset", "--yes", "--output", "json"]) == 1

    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["errors"][0]["code"]) == ("partial", "reset_removal_failed")
    assert str(CTX.logs) not in result["data"]["removed"]


def test_reset_preserves_uninstall_errors(
    installed_pycowsay: Path, block_directory: Callable[[Path], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = block_directory(installed_pycowsay)
    assert run_pipx_cli(["reset", "--yes", "--output", "json"]) == 1

    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["data"]["packages"], result["errors"]) == (
        "partial",
        [],
        [
            {
                "code": "environment_uninstall_failed",
                "message": f"Failed to remove environment {blocked}.",
                "environment": "pycowsay",
                "package": None,
            }
        ],
    )


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_without_a_terminal_demands_force(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> None:
    mocker.patch("pipx.main.sys.stdin.isatty", return_value=False, autospec=True)

    assert run_pipx_cli(["reset"])

    assert "Pass --yes to reset" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answer", "resets"),
    [
        pytest.param("y", True, id="y"),
        pytest.param("Yes", True, id="yes"),
        pytest.param("", False, id="empty"),
        pytest.param("n", False, id="n"),
    ],
)
@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_asks_before_it_removes(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    answer: str,
    resets: bool,
) -> None:
    mocker.patch("pipx.main.sys.stdin.isatty", return_value=True, autospec=True)
    monkeypatch.setattr("pipx.main.input", lambda _prompt: answer, raising=False)

    assert (bool(run_pipx_cli(["reset"])), CTX.venvs.is_dir()) == (not resets, not resets)


@pytest.mark.usefixtures("installed_pycowsay", "interactive_stdin")
def test_reset_eof_cancels(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["reset"]) == 1

    assert ("Reset cancelled." in capsys.readouterr().err, CTX.venvs.is_dir()) == (True, True)


@pytest.fixture
def interactive_stdin(mocker: MockerFixture) -> StringIO:
    stream: Final[StringIO] = StringIO()
    mocker.patch("pipx.main.sys.stdin", new=stream)
    mocker.patch.object(stream, "isatty", return_value=True, autospec=True)
    return stream


@pytest.mark.usefixtures("installed_pycowsay", "interactive_stdin")
def test_reset_eof_reports_json_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["reset", "--output", "json"]) == 1

    assert (json.loads(capsys.readouterr().out), CTX.venvs.is_dir()) == (
        {
            "command": ["reset"],
            "data": {},
            "errors": [
                {
                    "code": "pipx_error",
                    "environment": None,
                    "message": "Reset cancelled.",
                    "package": None,
                }
            ],
            "exit_code": 1,
            "pipx_result_version": "1",
            "status": "error",
        },
        True,
    )


@pytest.mark.usefixtures("installed_pycowsay")
def test_reset_confirmed_json_keeps_prompt_off_stdout(
    capsys: pytest.CaptureFixture[str],
    interactive_stdin: StringIO,
) -> None:
    interactive_stdin.write("y\n")
    interactive_stdin.seek(0)

    assert run_pipx_cli(["reset", "--output", "json"]) == 0

    captured = capsys.readouterr()
    assert (
        json.loads(captured.out)["status"],
        "Remove every pipx-installed package" in captured.err,
        CTX.venvs.is_dir(),
    ) == ("success", True, False)


@pytest.fixture
def interrupted_reinstall(installed_pycowsay: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, list[str]]:
    CTX.trash.mkdir(exist_ok=True)
    assert run_pipx_cli(["reset", "--dry-run", "--output", "json"]) == 0
    healthy: Final[dict[str, list[str]]] = json.loads(capsys.readouterr().out)["data"]
    installed_pycowsay.rename(CTX.trash / "pycowsay-d9fca04d-pipx-recovery")
    return healthy


def test_reset_dry_run_includes_missing_interrupted_reinstall(
    interrupted_reinstall: dict[str, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_pipx_cli(["reset", "--dry-run", "--output", "json"]) == 0

    assert json.loads(capsys.readouterr().out)["data"] == interrupted_reinstall


@pytest.fixture
def partial_reinstall(interrupted_reinstall: dict[str, list[str]]) -> dict[str, list[str]]:
    (venv_dir := CTX.venvs / "pycowsay").mkdir()
    partial: Final[PipxMetadata] = PipxMetadata(venv_dir, read=False)
    partial.main_package = replace(partial.main_package, package="pycowsay", package_or_url="pycowsay")
    partial.write()
    return interrupted_reinstall


def test_reset_dry_run_reads_backup_metadata_for_partial_reinstall(
    partial_reinstall: dict[str, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_pipx_cli(["reset", "--dry-run", "--output", "json"]) == 0

    assert json.loads(capsys.readouterr().out)["data"] == partial_reinstall


@pytest.mark.usefixtures("interrupted_reinstall")
def test_reset_unlinks_the_apps_a_dry_run_lists_for_an_interrupted_reinstall(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # a missing environment is uninstalled last, so the reset scans the exposed apps on another one first
    (CTX.venvs / "aaa").mkdir()
    app: Final[Path] = CTX.bin_dir / app_name("pycowsay")
    assert run_pipx_cli(["reset", "--dry-run", "--output", "json"]) == 0
    listed: Final[bool] = str(app) in json.loads(capsys.readouterr().out)["data"]["removed"]

    run_pipx_cli(["reset", "--yes"])

    assert (listed, app.exists(), app.is_symlink()) == (True, False, False)
