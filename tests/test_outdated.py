from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from typing import TYPE_CHECKING, Final, Literal, TypeAlias

import pytest
from filelock import BaseFileLock
from packaging.utils import canonicalize_name

from harness import SKIP_IF_WINDOWS, mock_legacy_venv, remove_venv_interpreter, run_pipx_cli
from pipx.commands.outdated import inspect_outdated
from pipx.options import OutdatedOptions
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PipxMetadata
from pipx.shared_libs import (
    DISABLE_SHARED_LIBS_AUTO_UPGRADE,
    shared_libs_auto_upgrade_disabled,
    skip_shared_libs_maintenance,
)
from pipx.util import get_venv_paths
from pipx.venv import VenvContainer

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture, MockType


_JsonValue: TypeAlias = bool | int | float | str | list["_JsonValue"] | dict[str, "_JsonValue"] | None
_OUTDATED_PROCESS: Final[subprocess.CompletedProcess[str]] = subprocess.CompletedProcess(
    args=[],
    returncode=0,
    stdout=(
        '[{"name":"pycowsay","version":"0.0.0.2","latest_version":"1.0","latest_filetype":"wheel"},'
        '{"name":"packaging","version":"20","latest_version":"26","latest_filetype":"wheel"}]'
    ),
    stderr="",
)


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_backend(
    capsys: pytest.CaptureFixture[str],
    backend: str,
) -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--backend", backend])
    capsys.readouterr()

    assert not run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("pipx found no available upgrades.\n", "")


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_selected_package(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["install", "isort"])
    capsys.readouterr()
    list_outdated: Final[MockType] = mocker.patch(
        "pipx.backends.pip.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr=""),
    )

    assert not run_pipx_cli(["list", "pycowsay", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err, list_outdated.call_count) == ("pipx found no available upgrades.\n", "", 1)


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_skips_removed_environment(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()

    def remove_environment(_container: VenvContainer, venv_dir: Path) -> BaseFileLock:
        shutil.rmtree(venv_dir)
        return mocker.create_autospec(BaseFileLock, instance=True)

    lock: Final[MockType] = mocker.patch(
        "pipx.venv.VenvContainer.venv_lock", autospec=True, side_effect=remove_environment
    )

    assert not run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err, lock.call_count) == ("pipx found no index packages to check.\n", "", 1)


@pytest.mark.parametrize(
    ("outdated_environment", "expected"),
    [
        pytest.param(_OUTDATED_PROCESS, "pycowsay: 0.0.0.2 -> 1.0\n", id="outdated"),
        pytest.param(
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps([{"name": "pycowsay", "version": "0.0.0.2\t", "latest_version": "1.0\t"}]),
                stderr="",
            ),
            "pycowsay: 0.0.0.2\\t -> 1.0\\t\n",
            id="escaped-versions",
        ),
        pytest.param(
            subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr=""),
            "pipx found no available upgrades.\n",
            id="current",
        ),
    ],
    indirect=["outdated_environment"],
)
def test_list_outdated_text(
    outdated_environment: MockType,
    capsys: pytest.CaptureFixture[str],
    expected: str,
) -> None:
    assert not run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err, outdated_environment.call_count) == (expected, "", 1)


@pytest.fixture
def outdated_environment(
    request: pytest.FixtureRequest,
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # required so the temp env is active while the environment is built
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> MockType:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()
    process: Final[subprocess.CompletedProcess[str]] = getattr(request, "param", _OUTDATED_PROCESS)
    return mocker.patch("pipx.backends.pip.run_subprocess", autospec=True, return_value=process)


@pytest.mark.usefixtures("outdated_environment")
def test_list_outdated_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["list", "--outdated", "--output", "json"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        _outdated_result(
            packages_checked=1,
            packages=(
                {
                    "environment": "pycowsay",
                    "injected": False,
                    "latest_version": "1.0",
                    "package": "pycowsay",
                    "pinned": False,
                    "version": "0.0.0.2",
                },
            ),
        ),
        "",
    )


def _outdated_result(
    *,
    packages_checked: int = 0,
    packages: tuple[dict[str, _JsonValue], ...] = (),
    skipped: tuple[dict[str, _JsonValue], ...] = (),
    failures: tuple[dict[str, _JsonValue], ...] = (),
    status: Literal["success", "partial", "error"] = "success",
) -> dict[str, _JsonValue]:
    return {
        "command": ["list"],
        "data": {
            "packages_checked": packages_checked,
            "packages": list(packages),
            "skipped": list(skipped),
        },
        "errors": [
            {
                "code": "environment_outdated_check_failed",
                "environment": failure["environment"],
                "message": failure["error"],
                "package": None,
            }
            for failure in failures
        ],
        "exit_code": 1 if failures else 0,
        "pipx_result_version": "1",
        "status": status,
    }


def test_list_outdated_reports_pinned(
    outdated_environment: MockType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["pin", "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err, outdated_environment.call_count) == (
        "pycowsay [pinned]: 0.0.0.2 -> 1.0\n",
        "",
        1,
    )


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param([], "pycowsay: 0.0.0.2 -> 1.0\n", id="main-only"),
        pytest.param(
            ["--include-injected"],
            "black (injected in pycowsay): 23 -> 24\npycowsay: 0.0.0.2 -> 1.0\n",
            id="include-injected",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_filters_injected(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
    options: list[str],
    expected: str,
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", "black"])
    capsys.readouterr()
    mocker.patch(
        "pipx.backends.pip.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=(
                '[{"name":"pycowsay","version":"0.0.0.2","latest_version":"1.0"},'
                '{"name":"black","version":"23","latest_version":"24"}]'
            ),
            stderr="",
        ),
    )

    assert not run_pipx_cli(["list", "--outdated", *options])

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (expected, "")


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.parametrize(
    ("options", "managed"),
    [
        pytest.param([], {"pycowsay"}, id="main-only"),
        pytest.param(["--include-injected"], {"pycowsay", "black"}, id="include-injected"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_excludes_unmanaged_distributions(
    capfd: pytest.CaptureFixture[str],
    mocker: MockerFixture,
    backend: str,
    options: list[str],
    managed: set[str],
) -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--backend", backend])
    assert not run_pipx_cli(["inject", "pycowsay", "black"])
    capfd.readouterr()
    assert not run_pipx_cli(["runpip", "pycowsay", "list", "--format=json"])
    installed: Final[set[str]] = {canonicalize_name(entry["name"]) for entry in json.loads(capfd.readouterr().out)}
    run_subprocess: Final[MockType] = mocker.patch(
        f"pipx.backends.{backend}.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr=""),
    )

    assert not run_pipx_cli(["list", "--outdated", *options])

    assert [
        arg.removeprefix("--exclude=")
        for arg in map(str, run_subprocess.call_args.args[0])
        if arg.startswith("--exclude=")
    ] == sorted(installed - managed)


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_uv_skips_invalid_distribution_names(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--backend", "uv"])
    # pip renames a distribution being replaced to ``~<name>`` and leaves it behind when interrupted
    next((CTX.venvs / "pycowsay").rglob("pycowsay-*.dist-info")).with_name("~arkdown-3.4.dist-info").mkdir()
    capsys.readouterr()

    assert not run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("pipx found no available upgrades.\n", "")


@pytest.mark.parametrize(
    ("outdated_environment", "expected_error"),
    [
        pytest.param(
            subprocess.CompletedProcess(args=["pip", "list"], returncode=1, stdout="", stderr="index unavailable"),
            "Package backend exited with code 1.\nstderr: index unavailable",
            id="exit-code",
        ),
        pytest.param(
            subprocess.CompletedProcess(args=["pip", "list"], returncode=0, stdout="not json", stderr=""),
            "Package backend returned invalid JSON for an outdated query.",
            id="invalid-json",
        ),
        pytest.param(
            subprocess.CompletedProcess(args=["pip", "list"], returncode=0, stdout='[{"name":"demo"}]', stderr=""),
            "Package backend returned invalid JSON for an outdated query.",
            id="missing-key",
        ),
        pytest.param(
            subprocess.CompletedProcess(args=["pip", "list"], returncode=0, stdout="null", stderr=""),
            "Package backend returned invalid JSON for an outdated query.",
            id="null",
        ),
    ],
    indirect=["outdated_environment"],
)
def test_list_outdated_json_reports_backend_failure(
    outdated_environment: MockType,
    capsys: pytest.CaptureFixture[str],
    expected_error: str,
) -> None:
    assert run_pipx_cli(["list", "--outdated", "--json"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err, outdated_environment.call_count) == (
        _outdated_result(
            packages_checked=1,
            failures=({"environment": "pycowsay", "error": expected_error},),
            status="error",
        ),
        "",
        1,
    )


@pytest.mark.parametrize(
    "outdated_environment",
    [
        pytest.param(
            subprocess.CompletedProcess(args=["pip", "list"], returncode=1, stdout="", stderr="index\tunavailable"),
            id="exit-code",
        )
    ],
    indirect=True,
)
def test_list_outdated_reports_backend_failure(
    outdated_environment: MockType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err, outdated_environment.call_count) == (
        "",
        "pycowsay: Package backend exited with code 1.\nstderr: index\\tunavailable\n",
        1,
    )


def test_list_outdated_json_reports_non_index_skip(
    non_index_environment: MockType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["list", "--outdated", "--json"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err, non_index_environment.call_count) == (
        _outdated_result(skipped=({"environment": "pycowsay", "package": "pycowsay", "reason": "non-index"},)),
        "",
        0,
    )


@pytest.fixture
def non_index_environment(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # required so the temp env is active while the environment is built
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> MockType:
    assert not run_pipx_cli(["install", "pycowsay"])
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(metadata.main_package, package_or_url="git+https://example.com/pycowsay.git")
    metadata.write()
    capsys.readouterr()
    return mocker.patch("pipx.backends.pip.run_subprocess", autospec=True)


def test_list_outdated_reports_no_index_packages(
    non_index_environment: MockType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err, non_index_environment.call_count) == (
        "pipx found no index packages to check.\n",
        "",
        0,
    )


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "editable", [pytest.param("--editable", id="pipx-flag"), pytest.param("--pip-args=-e", id="short-pip-option")]
)
def test_list_outdated_json_reports_editable_skip(
    capsys: pytest.CaptureFixture[str],
    empty_project: Path,
    editable: str,
) -> None:
    assert not run_pipx_cli(["install", editable, str(empty_project)])
    capsys.readouterr()

    assert not run_pipx_cli(["list", "--outdated", "--json"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        _outdated_result(skipped=({"environment": "empty-project", "package": "empty-project", "reason": "editable"},)),
        "",
    )


def test_list_outdated_json_reports_corrupt_package(
    corrupt_environment: MockType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["list", "--outdated", "--json"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err, corrupt_environment.call_count) == (
        _outdated_result(
            failures=({"environment": "pycowsay", "error": "Package pycowsay has corrupt pipx metadata."},),
            status="error",
        ),
        "",
        0,
    )


@pytest.fixture
def corrupt_environment(outdated_environment: MockType) -> MockType:
    metadata_path: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["main_package"]["package_or_url"] = None
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    return outdated_environment


def test_list_outdated_reports_corrupt_package(
    corrupt_environment: MockType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err, corrupt_environment.call_count) == (
        "",
        "pycowsay: Package pycowsay has corrupt pipx metadata.\n",
        0,
    )


@pytest.mark.usefixtures("missing_metadata_environment")
def test_list_outdated_json_reports_missing_metadata(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["list", "--outdated", "--json"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        _outdated_result(
            failures=({"environment": "pycowsay", "error": "Missing internal pipx metadata."},),
            status="error",
        ),
        "",
    )


@pytest.fixture
def missing_metadata_environment(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # required so the temp env is active while the environment is built
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mock_legacy_venv("pycowsay")
    capsys.readouterr()


@pytest.mark.usefixtures("missing_metadata_environment")
def test_list_outdated_reports_missing_metadata(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "pycowsay: Missing internal pipx metadata.\n")


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_reports_missing_interpreter(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    remove_venv_interpreter("pycowsay")
    capsys.readouterr()

    assert run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (
        "",
        (
            f"pycowsay: Invalid python interpreter {get_venv_paths(CTX.venvs / 'pycowsay')[1]}. "
            "To fix, execute: pipx reinstall-all\n"
        ),
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_escapes_missing_interpreter_path(capsys: pytest.CaptureFixture[str]) -> None:
    (directory := CTX.venvs / "demo\u200b").mkdir(parents=True)

    assert run_pipx_cli(["list", "--outdated"]) == 1

    interpreter = str(get_venv_paths(directory)[1]).replace("\u200b", r"\u200b")
    assert capsys.readouterr().err == (
        f"demo\\u200b: Invalid python interpreter {interpreter}. To fix, execute: pipx reinstall-all\n"
    )


@pytest.mark.parametrize(
    "option",
    [
        pytest.param("--pinned", id="pinned"),
        pytest.param("--short", id="short"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_list_outdated_rejects_other_filters(
    capsys: pytest.CaptureFixture[str],
    option: str,
) -> None:
    assert run_pipx_cli(["list", "--outdated", option])

    assert capsys.readouterr().err == "--outdated cannot be combined with --short or --pinned.\n"


@SKIP_IF_WINDOWS
def test_list_outdated_refuses_find_links_others_can_change(
    outdated_environment: MockType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (shared := tmp_path.resolve() / "shared").mkdir()
    shared.chmod(0o777)
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(metadata.main_package, pip_args=["--find-links", str(shared)])
    metadata.write()

    assert run_pipx_cli(["list", "--outdated"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err, outdated_environment.call_count) == (
        "",
        (
            f"pycowsay: refusing to check pycowsay for updates through the recorded --find-links {shared}: another "
            f"account can change {shared}, and with it the versions reported. Move the file or directory to a place "
            "only you and root can change.\n"
        ),
        0,
    )


def test_list_outdated_passes_recorded_connection_options(outdated_environment: MockType, tmp_path: Path) -> None:
    cert: Final[str] = str(tmp_path.resolve() / "ca.pem")
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(
        metadata.main_package,
        pip_args=[
            "--index-url",
            "https://index.example/simple",
            "--proxy",
            "http://proxy.example:3128",
            "--cert",
            cert,
        ],
    )
    metadata.write()

    assert not run_pipx_cli(["list", "--outdated"])

    command: Final[list[str]] = [str(arg) for arg in outdated_environment.call_args.args[0]]
    first_index_option: Final[int] = command.index("--format=json") + 1
    assert command[first_index_option : first_index_option + 6] == [
        "--index-url",
        "https://index.example/simple",
        "--proxy",
        "http://proxy.example:3128",
        "--cert",
        cert,
    ]


@pytest.mark.parametrize(
    "outdated_environment",
    [pytest.param(subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr=""), id="current")],
    indirect=True,
)
def test_upgrade_all_checks_with_given_connection_options(
    outdated_environment: MockType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli([
        "upgrade-all",
        "--pip-args=--proxy=http://proxy.example:3128 --timeout 5 --cert=ca.pem --client-cert client.pem",
    ])

    command: Final[list[str]] = [str(arg) for arg in outdated_environment.call_args.args[0]]
    first_index_option: Final[int] = command.index("--format=json") + 1
    assert command[first_index_option : first_index_option + 6] == [
        "--proxy=http://proxy.example:3128",
        "--timeout",
        "5",
        f"--cert={tmp_path.resolve() / 'ca.pem'}",
        "--client-cert",
        str(tmp_path.resolve() / "client.pem"),
    ]


@pytest.mark.parametrize(
    ("pip_arg", "message"),
    [
        pytest.param("--find-links=", "--find-links is empty. Pass a path or leave the option out.", id="empty-path"),
        pytest.param("--proxy", "Missing value for '--proxy' in --pip-args.", id="missing-proxy"),
    ],
)
def test_list_outdated_refuses_invalid_recorded_options(
    outdated_environment: MockType, capsys: pytest.CaptureFixture[str], pip_arg: str, message: str
) -> None:
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(metadata.main_package, pip_args=[pip_arg])
    metadata.write()

    assert run_pipx_cli(["list", "--outdated"]) == 1

    assert (capsys.readouterr().err, outdated_environment.call_count) == (
        f"pycowsay: {message}\n",
        0,
    )


@pytest.mark.usefixtures("outdated_environment")
def test_upgrade_all_missing_index_value(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["upgrade-all", "--pip-args=--index-url"]) == 1

    assert "Missing value for '--index-url' in --pip-args." in capsys.readouterr().err


def test_outdated_workers_preserve_maintenance_settings(
    mocker: MockerFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(DISABLE_SHARED_LIBS_AUTO_UPGRADE, raising=False)
    assert not shared_libs_auto_upgrade_disabled()

    def check_maintenance(_container: VenvContainer, _path: Path) -> BaseFileLock:
        assert shared_libs_auto_upgrade_disabled()
        return mocker.create_autospec(BaseFileLock, instance=True)

    lock: Final[MockType] = mocker.patch.object(
        VenvContainer, "venv_lock", autospec=True, side_effect=check_maintenance
    )
    paths: Final[list[Path]] = [tmp_path / "a", tmp_path / "b"]
    with skip_shared_libs_maintenance(enabled=True):
        inspect_outdated(VenvContainer(tmp_path), OutdatedOptions(include_injected=False), venv_dirs=paths)
    assert sorted(call.args[1] for call in lock.call_args_list) == paths


def test_outdated_list_read_only_venv_lock(tmp_path: Path, mocker: MockerFixture) -> None:
    container, venv_dir = _read_only_lock_container(tmp_path, mocker)

    data = inspect_outdated(
        container,
        OutdatedOptions(include_injected=False, upgradable_only=False),
        venv_dirs=[venv_dir],
    )

    assert [failure.environment for failure in data.failures] == ["example"]


def _read_only_lock_container(tmp_path: Path, mocker: MockerFixture) -> tuple[VenvContainer, Path]:
    venv_dir = tmp_path / "example"
    venv_dir.mkdir()
    container = VenvContainer(tmp_path)
    lock = mocker.create_autospec(BaseFileLock, instance=True)
    lock.acquire.side_effect = PermissionError("read-only lock file")
    mocker.patch.object(container, "venv_lock", return_value=lock, autospec=True)
    return container, venv_dir


def test_outdated_upgrade_read_only_venv_lock(tmp_path: Path, mocker: MockerFixture) -> None:
    container, venv_dir = _read_only_lock_container(tmp_path, mocker)

    with pytest.raises(PermissionError, match="read-only lock file"):
        inspect_outdated(
            container,
            OutdatedOptions(include_injected=False, upgradable_only=True),
            venv_dirs=[venv_dir],
        )
