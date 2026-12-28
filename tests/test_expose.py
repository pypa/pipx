from __future__ import annotations

import importlib
import json
import sys
from typing import TYPE_CHECKING, Final

import pytest

from harness import SKIP_IF_WINDOWS, app_name, mock_legacy_venv, run_pipx_cli
from package_info import PKG
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.util import PipxError

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture


def test_unexpose_hides_resources(installed_pycowsay: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["unexpose", "pycowsay"]) == 0

    assert (
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
        installed_pycowsay.exists(),
        PipxMetadata(installed_pycowsay).exposure_enabled,
        capsys.readouterr().out,
    ) == (False, False, True, False, "pycowsay: unexposed\n")


def test_expose_restores_resources(unexposed_pycowsay: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["expose", "pycowsay"]) == 0

    assert (
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
        PipxMetadata(unexposed_pycowsay).exposure_enabled,
        capsys.readouterr().out,
    ) == (True, True, True, "pycowsay: exposed\n")


@pytest.mark.parametrize("resource", [pytest.param("app", id="app"), pytest.param("man", id="man")])
def test_expose_rejects_outside_resource(
    unexposed_pycowsay: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], resource: str
) -> None:
    metadata: Final[PipxMetadata] = PipxMetadata(unexposed_pycowsay)
    resources = metadata.main_package.resources
    paths = {"app": resources.app_paths, "man": resources.man_paths}[resource]
    outside = tmp_path / paths[0].parent.name / paths[0].name
    outside.parent.mkdir()
    outside.touch()
    paths[0] = outside
    metadata.write()

    assert run_pipx_cli(["expose", "pycowsay"]) == 1

    assert "outside" in capsys.readouterr().err
    assert (
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
        PipxMetadata(unexposed_pycowsay).exposure_enabled,
    ) == (False, False, False)


@pytest.fixture
def unexposed_pycowsay(installed_pycowsay: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    assert run_pipx_cli(["unexpose", "pycowsay"]) == 0
    capsys.readouterr()
    return installed_pycowsay


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_preserves_unexposed_state(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", "isort==5.6.4"]) == 0
    assert run_pipx_cli(["unexpose", "isort"]) == 0
    venv_dir: Final[Path] = CTX.venvs / "isort"
    previous_version: Final[str] = PipxMetadata(venv_dir).main_package.package_version
    capsys.readouterr()

    assert run_pipx_cli(["upgrade", "isort"]) == 0
    capsys.readouterr()

    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    assert (
        metadata.main_package.package_version != previous_version,
        (CTX.bin_dir / app_name("isort")).exists(),
        metadata.exposure_enabled,
    ) == (True, False, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_install_upgrade_preserves_unexposed_state(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["install", PKG["black"]["spec"]]) == 0
    assert run_pipx_cli(["unexpose", "black"]) == 0
    capsys.readouterr()

    assert run_pipx_cli(["install", "--upgrade", "black==22.10.0"]) == 0

    assert (
        "upgraded package black from 22.8.0 to 22.10.0" in capsys.readouterr().out,
        (CTX.bin_dir / app_name("black")).exists(),
        PipxMetadata(CTX.venvs / "black").exposure_enabled,
    ) == (True, False, False)


def test_force_install_preserves_unexposed_state(
    unexposed_pycowsay: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["install", "--force", "pycowsay"]) == 0

    assert (
        "installed package pycowsay" in capsys.readouterr().out,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        PipxMetadata(unexposed_pycowsay).exposure_enabled,
    ) == (True, False, False)


def test_reinstall_preserves_unexposed_state(
    unexposed_pycowsay: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (marker := unexposed_pycowsay / "marker").touch()

    assert run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"]) == 0
    capsys.readouterr()

    assert (
        marker.exists(),
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        PipxMetadata(unexposed_pycowsay).exposure_enabled,
    ) == (False, False, False)


def test_unexposed_environment_does_not_expose_injected_apps(
    unexposed_pycowsay: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["inject", "--include-apps", "pycowsay", "isort"]) == 0
    capsys.readouterr()

    metadata: Final[PipxMetadata] = PipxMetadata(unexposed_pycowsay)
    assert (
        "isort" in metadata.injected_packages,
        (CTX.bin_dir / app_name("isort")).exists(),
        metadata.exposure_enabled,
    ) == (True, False, False)


def test_install_all_preserves_unexposed_state(
    unexposed_pycowsay: Path,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    assert run_pipx_cli(["list", "--json"]) == 0
    (spec_path := tmp_path / "pipx.json").write_text(capsys.readouterr().out, encoding="utf-8")
    assert run_pipx_cli(["uninstall", "pycowsay"]) == 0
    capsys.readouterr()

    assert run_pipx_cli(["install-all", str(spec_path)]) == 0
    capsys.readouterr()

    assert (
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        PipxMetadata(unexposed_pycowsay).exposure_enabled,
    ) == (False, False)


@pytest.mark.usefixtures("unexposed_pycowsay")
def test_list_reports_unexposed_environment(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["list"]) == 0

    output: Final[str] = capsys.readouterr().out
    assert ("apps and manual pages are not exposed" in output, "symlink missing" in output) == (True, False)


@pytest.mark.usefixtures("installed_pycowsay")
def test_unexpose_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["unexpose", "pycowsay", "--output", "json"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "command": ["unexpose"],
        "data": {
            "environments": [{"environment": "pycowsay", "status": "unexposed"}],
        },
        "pipx_result_version": "1",
        "errors": [],
        "exit_code": 0,
        "status": "success",
    }


@pytest.mark.usefixtures("unexposed_pycowsay")
def test_expose_reports_collisions_as_partial(capsys: pytest.CaptureFixture[str]) -> None:
    (blocker := CTX.bin_dir / app_name("pycowsay")).write_text("not managed by pipx", encoding="utf-8")

    assert run_pipx_cli(["expose", "pycowsay", "--output", "json"]) == 1

    envelope = json.loads(capsys.readouterr().out)
    assert (
        envelope["status"],
        envelope["command"],
        [error["code"] for error in envelope["errors"]],
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
        blocker.read_text(encoding="utf-8"),
    ) == ("partial", ["expose"], ["environment_expose_conflict"], True, "not managed by pipx")


def test_expose_rolls_back_metadata_when_all_resources_collide(
    unexposed_pycowsay: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (app_blocker := CTX.bin_dir / app_name("pycowsay")).write_text("not managed by pipx", encoding="utf-8")
    man_target: Final[Path] = CTX.man_dir / "man6" / "pycowsay.6"
    man_target.parent.mkdir(parents=True, exist_ok=True)
    man_target.write_text("not managed by pipx", encoding="utf-8")

    assert run_pipx_cli(["expose", "pycowsay", "--output", "json"]) == 1

    envelope = json.loads(capsys.readouterr().out)
    assert (
        envelope["status"],
        envelope["data"]["environments"],
        [error["code"] for error in envelope["errors"]],
        PipxMetadata(unexposed_pycowsay).exposure_enabled,
        app_blocker.read_text(encoding="utf-8"),
        man_target.read_text(encoding="utf-8"),
    ) == (
        "error",
        [{"environment": "pycowsay", "status": "unexposed"}],
        ["environment_expose_conflict", "environment_expose_conflict"],
        False,
        "not managed by pipx",
        "not managed by pipx",
    )


def test_expose_keeps_metadata_when_already_exposed_and_all_resources_collide(
    installed_pycowsay: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app: Final[Path] = CTX.bin_dir / app_name("pycowsay")
    man: Final[Path] = CTX.man_dir / "man6" / "pycowsay.6"
    app.unlink()
    man.unlink()
    app.write_text("not managed by pipx", encoding="utf-8")
    man.write_text("not managed by pipx", encoding="utf-8")

    assert run_pipx_cli(["expose", "pycowsay", "--output", "json"]) == 1

    envelope = json.loads(capsys.readouterr().out)
    assert (
        envelope["status"],
        envelope["data"]["environments"],
        PipxMetadata(installed_pycowsay).exposure_enabled,
    ) == (
        "error",
        [{"environment": "pycowsay", "status": "exposed"}],
        True,
    )


@pytest.mark.parametrize(
    "missing_app",
    [
        pytest.param("app_removed_after_cleared_collision", id="after-cleared-collision"),
        pytest.param("app_removed_by_hand", id="after-manual-delete"),
    ],
)
def test_expose_relinks_missing_app(
    request: pytest.FixtureRequest, capsys: pytest.CaptureFixture[str], missing_app: str
) -> None:
    app: Final[Path] = request.getfixturevalue(missing_app)

    assert (run_pipx_cli(["expose", "pycowsay"]), app.exists(), capsys.readouterr().out) == (
        0,
        True,
        "pycowsay: exposed\n",
    )


@pytest.fixture
def app_removed_after_cleared_collision(unexposed_pycowsay: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    (app := CTX.bin_dir / app_name(unexposed_pycowsay.name)).write_text("not managed by pipx", encoding="utf-8")
    assert run_pipx_cli(["expose", "pycowsay"]) == 1
    capsys.readouterr()
    app.unlink()
    return app


@pytest.fixture
def app_removed_by_hand(installed_pycowsay: Path) -> Path:
    (app := CTX.bin_dir / app_name(installed_pycowsay.name)).unlink()
    return app


@pytest.mark.parametrize(
    ("command", "state", "message"),
    [
        pytest.param("expose", "installed_pycowsay", "pycowsay: already exposed\n", id="expose"),
        pytest.param("unexpose", "unexposed_pycowsay", "pycowsay: already unexposed\n", id="unexpose"),
    ],
)
def test_exposure_command_is_idempotent(
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
    command: str,
    state: str,
    message: str,
) -> None:
    request.getfixturevalue(state)

    assert run_pipx_cli([command, "pycowsay"]) == 0

    assert capsys.readouterr().out == message


def test_legacy_environment_defaults_to_exposed(installed_pycowsay: Path) -> None:
    mock_legacy_venv("pycowsay", "0.3")

    assert PipxMetadata(installed_pycowsay).exposure_enabled is True


@pytest.mark.usefixtures("pipx_temp_env")
def test_exposure_command_reports_unreadable_metadata(
    capsys: pytest.CaptureFixture[str],
) -> None:
    (CTX.venvs / "broken").mkdir(parents=True)

    assert run_pipx_cli(["expose", "broken"]) == 1

    assert capsys.readouterr().err == "pipx cannot read metadata for package broken\n"


@pytest.mark.parametrize("command", [pytest.param("expose", id="expose"), pytest.param("unexpose", id="unexpose")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_exposure_command_reports_missing_environment(
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    assert run_pipx_cli([command, "missing"]) == 1

    assert capsys.readouterr().err == "pipx does not manage package missing\n"


@pytest.mark.parametrize(
    ("command", "fixture_name", "expected_enabled"),
    [
        pytest.param("expose", "unexposed_pycowsay", False, id="expose"),
        pytest.param("unexpose", "installed_pycowsay", True, id="unexpose"),
    ],
)
def test_exposure_commands_report_metadata_write_failure(
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
    command: str,
    fixture_name: str,
    *,
    expected_enabled: bool,
) -> None:
    venv_dir: Final[Path] = request.getfixturevalue(fixture_name)
    mocker.patch("pipx.pipx_metadata_file.NamedTemporaryFile", autospec=True, side_effect=PermissionError("read-only"))

    exit_code: Final[int] = run_pipx_cli([command, "pycowsay", "--output", "json"])

    document = json.loads(capsys.readouterr().out)
    assert (
        exit_code,
        document["status"],
        "Unable to write pipx_metadata.json for pycowsay" in document["errors"][0]["message"],
        PipxMetadata(venv_dir).exposure_enabled,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.man_dir / "man6" / "pycowsay.6").exists(),
    ) == (1, "error", True, expected_enabled, expected_enabled, expected_enabled)


@pytest.mark.parametrize(
    ("fixture_name", "expected_enabled"),
    [
        pytest.param("unexposed_pycowsay", False, id="unexposed"),
        pytest.param("installed_pycowsay", True, id="already-exposed"),
    ],
)
def test_expose_keeps_recorded_exposure_when_resource_linking_fails(
    request: pytest.FixtureRequest,
    mocker: MockerFixture,
    fixture_name: str,
    *,
    expected_enabled: bool,
) -> None:
    venv_dir: Final[Path] = request.getfixturevalue(fixture_name)
    mocker.patch.object(
        importlib.import_module("pipx.commands.expose"),
        "expose_package_resources",
        autospec=True,
        side_effect=PipxError("cannot link"),
    )

    assert run_pipx_cli(["expose", "pycowsay"]) == 1

    assert PipxMetadata(venv_dir).exposure_enabled is expected_enabled


def test_unexpose_rolls_back_metadata_when_unlink_fails(
    installed_pycowsay: Path,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(
        importlib.import_module("pipx.commands.expose"),
        "safe_unlink",
        autospec=True,
        side_effect=OSError("read-only bin"),
    )

    with pytest.raises(OSError, match="read-only bin"):
        run_pipx_cli(["unexpose", "pycowsay"])

    assert PipxMetadata(installed_pycowsay).exposure_enabled is True


def test_expose_skips_metadata_write_when_already_exposed(
    installed_pycowsay: Path,
    mocker: MockerFixture,
) -> None:
    app: Final[Path] = CTX.bin_dir / app_name("pycowsay")
    app.unlink()
    mocker.patch("pipx.pipx_metadata_file.NamedTemporaryFile", autospec=True, side_effect=PermissionError("read-only"))

    assert run_pipx_cli(["expose", "pycowsay"]) == 0

    assert (app.exists(), PipxMetadata(installed_pycowsay).exposure_enabled) == (True, True)


@SKIP_IF_WINDOWS
def test_expose_keeps_recorded_exposure_when_linking_fails_after_a_link(unexposed_pycowsay: Path) -> None:
    man_section: Final[Path] = CTX.man_dir / "man6"
    man_section.mkdir(parents=True, exist_ok=True)
    man_section.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            run_pipx_cli(["expose", "pycowsay"])
    finally:
        man_section.chmod(0o700)

    assert (
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        PipxMetadata(unexposed_pycowsay).exposure_enabled,
    ) == (True, True)
