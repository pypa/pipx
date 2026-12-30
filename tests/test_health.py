from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Final

import pytest
from filelock import BaseFileLock

from harness import SKIP_IF_WINDOWS, remove_venv_interpreter, run_pipx_cli
from pipx.paths import CTX
from pipx.venv import VenvContainer
from pipx.util import get_venv_paths

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from types import ModuleType

    from pytest_mock import MockerFixture

_HEALTH_MODULE: Final[ModuleType] = importlib.import_module("pipx.commands.health")


@pytest.fixture
def installed_pycowsay(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # the temp env must be active while installing
    capsys: pytest.CaptureFixture[str],
) -> Path:
    assert run_pipx_cli(["install", "pycowsay"]) == 0
    capsys.readouterr()
    return CTX.venvs / "pycowsay"


@pytest.mark.parametrize(
    ("command", "message"),
    [
        pytest.param("health", "pipx manages no packages.\n", id="health"),
        pytest.param("repair", "pipx found no environments to repair.\n", id="repair"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_environment_maintenance_no_packages(
    capsys: pytest.CaptureFixture[str],
    command: str,
    message: str,
) -> None:
    assert run_pipx_cli([command]) == 0

    assert capsys.readouterr().out == message


def test_health_json(installed_pycowsay: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["health", "pycowsay", "--output", "json"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "command": ["health"],
        "data": {
            "environments": [
                {
                    "environment": "pycowsay",
                    "error": None,
                    "interpreter": str(get_venv_paths(installed_pycowsay)[1]),
                    "status": "healthy",
                }
            ]
        },
        "pipx_result_version": "1",
        "errors": [],
        "exit_code": 0,
        "status": "success",
    }


@pytest.mark.usefixtures("installed_pycowsay")
def test_health_deduplicates_repeated_package(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["health", "pycowsay", "PyCowSay", "--output", "json"]) == 0

    environments = json.loads(capsys.readouterr().out)["data"]["environments"]
    assert [environment["environment"] for environment in environments] == ["pycowsay"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_repair_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["repair", "--output", "json"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "command": ["repair"],
        "data": {"repaired": [], "skipped": []},
        "pipx_result_version": "1",
        "errors": [],
        "exit_code": 0,
        "status": "success",
    }


def test_health_reports_broken_interpreter(installed_pycowsay: Path, capsys: pytest.CaptureFixture[str]) -> None:
    remove_venv_interpreter("pycowsay")

    assert run_pipx_cli(["health"]) == 1

    assert capsys.readouterr().out == (f"pycowsay: interpreter is missing at {get_venv_paths(installed_pycowsay)[1]}\n")


@SKIP_IF_WINDOWS
def test_health_does_not_probe_a_changeable_interpreter(
    installed_pycowsay: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    interpreter: Final[Path] = get_venv_paths(installed_pycowsay)[1]
    interpreter.unlink()
    interpreter.touch(mode=0o700)
    interpreter.chmod(0o777)
    probe = mocker.patch.object(_HEALTH_MODULE, "run_subprocess", autospec=True)

    assert run_pipx_cli(["health", "pycowsay"]) == 1

    assert "cannot trust the Python interpreter" in capsys.readouterr().out
    probe.assert_not_called()


@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        pytest.param(
            [subprocess.CompletedProcess(["python", "--version"], 7, "", "failure")],
            "interpreter exited with status 7",
            id="exit-status",
        ),
        pytest.param(PermissionError("denied"), "interpreter could not start: denied", id="start-error"),
    ],
)
def test_health_reports_interpreter_failure(
    installed_pycowsay: Path,
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
    outcome: list[subprocess.CompletedProcess[str]] | OSError,
    error: str,
) -> None:
    mocker.patch.object(_HEALTH_MODULE, "run_subprocess", autospec=True, side_effect=outcome)

    assert run_pipx_cli(["health", "pycowsay"]) == 1

    assert capsys.readouterr().out == (f"pycowsay: {error} at {get_venv_paths(installed_pycowsay)[1]}\n")


@pytest.mark.parametrize(
    ("command", "output"),
    [
        pytest.param("health", ("missing: pipx does not manage this environment\n", ""), id="health"),
        pytest.param("repair", ("", "missing: pipx does not manage this environment\n"), id="repair"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_environment_maintenance_reports_unmanaged_package(
    capsys: pytest.CaptureFixture[str],
    command: str,
    output: tuple[str, str],
) -> None:
    assert run_pipx_cli([command, "missing"]) == 1

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == output


@pytest.mark.usefixtures("installed_pycowsay")
def test_repair_rebuilds_broken_interpreter(capsys: pytest.CaptureFixture[str]) -> None:
    remove_venv_interpreter("pycowsay")

    assert run_pipx_cli(["repair", "--python", sys.executable]) == 0
    capsys.readouterr()

    assert run_pipx_cli(["health", "pycowsay"]) == 0
    assert "pycowsay: healthy" in capsys.readouterr().out


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
def test_repair_preserves_uv_backend(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", "--backend", "uv", "--python", sys.executable, "pycowsay"]) == 0
    remove_venv_interpreter("pycowsay")
    capsys.readouterr()

    assert run_pipx_cli(["repair", "--python", sys.executable, "pycowsay"]) == 0
    capsys.readouterr()
    assert run_pipx_cli(["list", "--json"]) == 0

    assert json.loads(capsys.readouterr().out)["venvs"]["pycowsay"]["metadata"]["backend"] == "uv"


@pytest.mark.usefixtures("installed_pycowsay")
def test_repair_skips_healthy_interpreter(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["repair", "pycowsay"]) == 0

    assert capsys.readouterr().out == "pycowsay: healthy\n"


@pytest.mark.usefixtures("pipx_temp_env")
def test_repair_restores_shared_completions(local_completion_wheel: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", str(local_completion_wheel)])
    assert not run_pipx_cli(["install", str(local_completion_wheel), "--suffix=2"])
    assert not run_pipx_cli(["uninstall", "local-completion"])
    assert "pipx repair local-completion2" in capsys.readouterr().err

    assert not run_pipx_cli(["repair"])
    assert capsys.readouterr().out == "local-completion2: repaired\n"
    assert not run_pipx_cli(["list"])
    assert "      - bash-completion/completions/local-completion\n" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_repair_restores_missing_completions_despite_conflict(
    local_completion_wheel: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", str(local_completion_wheel)])
    missing = CTX.completion_dir / "bash-completion/completions/local-completion"
    missing.unlink()
    occupied = CTX.completion_dir / "zsh/site-functions/_local-completion"
    occupied.unlink()
    occupied.write_text("custom", encoding="utf-8")
    capsys.readouterr()

    assert run_pipx_cli(["repair", "--output", "json"]) == 1

    message = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert (missing.is_file(), occupied.read_text(encoding="utf-8"), message) == (
        True,
        "custom",
        f"Could not expose {occupied}",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_repair_leaves_manual_page_unexposed(local_manpage_wheel: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", str(local_manpage_wheel)])
    assert not run_pipx_cli(["unexpose", "local-manpage"])
    capsys.readouterr()

    assert not run_pipx_cli(["repair"])

    assert capsys.readouterr().out == "local-manpage: healthy\n"
    assert not (CTX.man_dir / "man1/local-manpage.1").exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_repair_restores_missing_manual_page(local_manpage_wheel: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", str(local_manpage_wheel)])
    page = CTX.man_dir / "man1/local-manpage.1"
    page.unlink()
    capsys.readouterr()

    assert not run_pipx_cli(["repair"])
    assert (capsys.readouterr().out, page.is_file()) == ("local-manpage: repaired\n", True)
    assert not run_pipx_cli(["repair"])
    assert capsys.readouterr().out == "local-manpage: healthy\n"


@pytest.mark.parametrize(
    ("prepare", "error"),
    [
        pytest.param(lambda _: None, "already exists and does not belong to local-manpage2", id="before-reinstall"),
        pytest.param(remove_venv_interpreter, "Could not expose", id="after-reinstall"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_repair_keeps_another_environments_manual_page(
    local_manpage_wheel: Path, capsys: pytest.CaptureFixture[str], prepare: Callable[[str], None], error: str
) -> None:
    assert not run_pipx_cli(["install", str(local_manpage_wheel)])
    assert not run_pipx_cli(["install", str(local_manpage_wheel), "--suffix=2"])
    prepare("local-manpage2")
    capsys.readouterr()

    assert run_pipx_cli(["repair", "local-manpage2", "--output", "json"]) == 1

    message = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert (error in message, str(CTX.man_dir / "man1/local-manpage.1") in message) == (True, True)
    assert not run_pipx_cli(["repair", "local-manpage"])
    assert capsys.readouterr().out == "local-manpage: healthy\n"


@pytest.mark.usefixtures("installed_pycowsay")
def test_repair_continues_when_a_saved_record_is_unreadable(capsys: pytest.CaptureFixture[str]) -> None:
    (CTX.venvs / "broken").mkdir()
    (CTX.venvs / ".broken.txn").mkdir()

    assert run_pipx_cli(["repair", "broken", "pycowsay"]) == 1

    output = capsys.readouterr()
    assert ("Expected a regular file." in " ".join(output.err.split()), "pycowsay: healthy" in output.out) == (
        True,
        True,
    )


def _kill_install(venv_dir: Path) -> None:
    (venv_dir / "pipx_metadata.json").unlink()
    (venv_dir / "pipx_unfinished").touch()


def _corrupt_record(venv_dir: Path) -> None:
    (venv_dir / "pipx_metadata.json").write_text("{", encoding="utf-8")


@pytest.mark.parametrize(
    "lose_record",
    [
        pytest.param(_kill_install, id="killed-install"),
        pytest.param(_corrupt_record, id="unreadable"),
        pytest.param(lambda root: (root / "pipx_metadata.json").unlink(), id="missing"),
    ],
)
@pytest.mark.usefixtures("installed_pycowsay")
def test_repair_refuses_lost_metadata(capsys: pytest.CaptureFixture[str], lose_record: Callable[[Path], None]) -> None:
    lose_record(CTX.venvs / "pycowsay")

    assert run_pipx_cli(["repair", "pycowsay"]) == 1

    captured = capsys.readouterr()
    assert "pycowsay: Not reinstalling pycowsay" in captured.err
    assert "has no internal pipx metadata" in captured.err


@pytest.mark.usefixtures("installed_pycowsay")
def test_health_reports_healthy_for_lost_metadata(capsys: pytest.CaptureFixture[str]) -> None:
    # health checks interpreter startability only, so a lost record shows up in `pipx list` and `pipx repair` instead
    (CTX.venvs / "pycowsay" / "pipx_metadata.json").unlink()

    assert run_pipx_cli(["health", "pycowsay"]) == 0

    assert capsys.readouterr().out == "pycowsay: healthy\n"


@pytest.mark.usefixtures("installed_pycowsay")
def test_repair_respects_pin(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["pin", "pycowsay"]) == 0
    remove_venv_interpreter("pycowsay")
    capsys.readouterr()

    assert run_pipx_cli(["repair", "pycowsay"]) == 1

    assert (
        "Package pycowsay is pinned. Run `pipx unpin pycowsay` to unpin it first."
        in capsys.readouterr().err.replace("\n", " ")
    )


@pytest.mark.usefixtures("installed_pycowsay")
def test_repair_verifies_rebuilt_interpreter(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> None:
    remove_venv_interpreter("pycowsay")
    capsys.readouterr()
    mocker.patch.object(
        _HEALTH_MODULE,
        "run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(["python", "--version"], 7, "", "failure"),
    )

    assert run_pipx_cli(["repair", "--python", sys.executable, "pycowsay"]) == 1

    assert "pycowsay: interpreter exited with status 7" in capsys.readouterr().err


@pytest.mark.usefixtures("installed_pycowsay")
def test_repair_json_stays_pure_when_it_reinstalls(capsys: pytest.CaptureFixture[str]) -> None:
    remove_venv_interpreter("pycowsay")

    assert not run_pipx_cli(["repair", "--python", sys.executable, "--output", "json"])

    captured = capsys.readouterr()
    document = json.loads(captured.out)  # the internal reinstall must not print human text before this
    assert (document["command"], document["status"], captured.err) == (["repair"], "success", "")


@pytest.mark.parametrize(
    ("healthy_suffixes", "status"),
    [
        pytest.param([], "error", id="all-broken"),
        pytest.param(["-other"], "partial", id="some-broken"),
    ],
)
@pytest.mark.usefixtures("installed_pycowsay")
def test_health_json_reports_broken_environment_as_error(
    capsys: pytest.CaptureFixture[str],
    healthy_suffixes: list[str],
    status: str,
) -> None:
    for suffix in healthy_suffixes:
        assert not run_pipx_cli(["install", "pycowsay", f"--suffix={suffix}"])
    remove_venv_interpreter("pycowsay")
    capsys.readouterr()

    assert run_pipx_cli(["health", "--output", "json"]) == 1

    document = json.loads(capsys.readouterr().out)
    assert (document["status"], document["errors"]) == (
        status,
        [
            {
                "code": "environment_unhealthy",
                "environment": "pycowsay",
                "message": "interpreter is missing",
                "package": None,
            }
        ],
    )


def test_health_allows_read_only_venv_lock(tmp_path: Path, mocker: MockerFixture) -> None:
    venv_dir = tmp_path / "venvs" / "example"
    venv_dir.mkdir(parents=True)
    container = VenvContainer(venv_dir.parent)
    lock = mocker.create_autospec(BaseFileLock, instance=True)
    lock.acquire.side_effect = PermissionError("read-only lock file")
    mocker.patch.object(container, "venv_lock", return_value=lock, autospec=True)

    result = _HEALTH_MODULE.health(container, [venv_dir])

    assert (result.exit_code, result.data.environments[0].error) == (1, "interpreter is missing")
    lock.release.assert_not_called()
