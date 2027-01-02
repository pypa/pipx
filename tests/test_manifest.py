from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

import pytest

from harness import app_name, current_log_file, run_pipx_cli, write_wheel
from pipx.commands import manifest as manifest_module
from pipx.interpreter import get_default_python
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PackageInfo, PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture, MockType


_TWO_LOCKS_MANIFEST: Final[str] = """[project]
name = "pipx-tools"
version = "1"
dependencies = []

[dependency-groups]
black = ["black>=22,<23"]
pycowsay = ["pycowsay"]

[tool.pipx]
version = "1.0"

[tool.pipx.tools.black]
lock = "pylock.black.toml"

[tool.pipx.tools.pycowsay]
lock = "pylock.pycowsay.toml"
"""


@pytest.fixture
def write_manifest(tmp_path: Path) -> Callable[[str], Path]:
    def write(content: str) -> Path:
        (manifest := tmp_path / "pipx.toml").write_text(content, encoding="utf-8")
        return manifest

    return write


def _manifest(package: str = "black", environment: str = "black", tool: str = "") -> str:
    tool_table: Final[str] = f"\n[tool.pipx.tools.{environment}]\n{tool}" if tool else ""
    return f"""[project]
name = "pipx-tools"
version = "1"
dependencies = []
requires-python = ">=3.10"

[dependency-groups]
{environment} = [{package!r}]

[tool.pipx]
version = "1.0"
{tool_table}
"""


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_installs_declared_tool(
    write_manifest: Callable[[str], Path],
) -> None:
    manifest: Final[Path] = write_manifest(
        _manifest(
            "pycowsay==0.0.0.2",
            "pycowsay-managed",
            'suffix = "-managed"\napps = ["pycowsay"]\ninclude-dependencies = false\nexpose = true\n',
        )
    )

    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay-managed")
    assert (
        metadata.main_package.package_or_url,
        metadata.main_package.exposure.suffix,
        metadata.main_package.expected_apps,
        (CTX.bin_dir / app_name("pycowsay-managed")).is_file(),
    ) == ("pycowsay==0.0.0.2", "-managed", ["pycowsay"], True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_failure_wraps_its_message_and_shows_installer_output_once(
    write_manifest: Callable[[str], Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest: Final[Path] = write_manifest(_manifest("no-such-package-for-pipx", "no-such-package-for-pipx"))
    monkeypatch.setenv("COLUMNS", "40")

    assert run_pipx_cli(["manifest", "sync", str(manifest)])

    err: Final[str] = capsys.readouterr().err
    assert (err.count("ERROR: No matching distribution"), err.splitlines()[-2:]) == (
        1,
        ["Error installing", "no-such-package-for-pipx."],
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_json_failure_keeps_message_and_installer_output_apart(
    write_manifest: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay"))
    monkeypatch.setenv("COLUMNS", "40")
    mocker.patch(
        "pipx.backends.pip.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(["pip"], 1, "", "ERROR: the package index is down"),
    )

    assert run_pipx_cli(["manifest", "sync", str(manifest), "--output", "json"])

    message: Final[str] = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert message == "'pip' failed\nERROR: the package index is down"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["manifest", "sync", "{manifest}"], id="manifest-sync"),
        pytest.param(["install", "--upgrade", "pycowsay"], id="install-upgrade"),
        pytest.param(["install", "--force", "pycowsay"], id="install-force"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_update_refuses_unreadable_existing_metadata(
    command: list[str], write_manifest: Callable[[str], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    record: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    record.write_text("{", encoding="utf-8")
    manifest = write_manifest(_manifest("pycowsay", "pycowsay"))

    assert run_pipx_cli([arg.format(manifest=manifest) for arg in command]) == 1

    assert (
        "Not updating pycowsay. It has no internal pipx metadata" in " ".join(capsys.readouterr().err.split()),
        record.read_bytes(),
    ) == (
        True,
        b"{",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_again_keeps_a_file_it_did_not_expose(write_manifest: Callable[[str], Path]) -> None:
    manifest: Final[Path] = write_manifest(_manifest("pycowsay==0.0.0.2", "pycowsay"))
    CTX.bin_dir.mkdir(parents=True, exist_ok=True)
    (user_file := CTX.bin_dir / app_name("pycowsay")).write_text("mine", encoding="utf-8")
    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    assert (user_file.is_symlink(), user_file.read_text(encoding="utf-8")) == (False, "mine")


@pytest.mark.parametrize(
    ("extra_group", "default_python", "synced"),
    [
        pytest.param("", "missing-pipx-python", [], id="pinned-only"),
        pytest.param('isort = ["isort"]\n', sys.executable, ["isort"], id="unpinned-tool"),
    ],
)
def test_sync_manifest_skips_pinned_tool(
    write_manifest: Callable[[str], Path],
    installed_pycowsay: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    extra_group: str,
    default_python: str,
    synced: list[str],
) -> None:
    assert not run_pipx_cli(["pin", "pycowsay"])
    get_default_python.cache_clear()
    monkeypatch.setenv("PIPX_DEFAULT_PYTHON", default_python)
    metadata_file: Final[Path] = installed_pycowsay / PIPX_INFO_FILENAME
    before: Final[bytes] = metadata_file.read_bytes()
    package: Final[str] = f"pycowsay @ {write_wheel(tmp_path, 'pycowsay', '9.0').as_uri()}"
    manifest: Final[Path] = write_manifest(
        _manifest(package, "pycowsay", "expose = false\n").replace("[tool.pipx]", f"{extra_group}\n[tool.pipx]")
    )
    capsys.readouterr()

    assert not run_pipx_cli(["manifest", "sync", str(manifest), "--output", "json"])

    assert (metadata_file.read_bytes(), (CTX.bin_dir / app_name("pycowsay")).is_file()) == (before, True)
    captured = capsys.readouterr()
    assert "Skipping pinned environment pycowsay. Unpin it in this store to sync it." in captured.err
    assert json.loads(captured.out) == {
        "pipx_result_version": "1",
        "command": ["manifest", "sync"],
        "status": "success",
        "exit_code": 0,
        "data": {"environments": synced, "locks": []},
        "errors": [],
    }


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_reports_unavailable_default_python_for_the_tool_it_installs(
    write_manifest: Callable[[str], Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay"))
    get_default_python.cache_clear()
    monkeypatch.setenv("PIPX_DEFAULT_PYTHON", "missing-pipx-python")

    assert run_pipx_cli(["manifest", "sync", str(manifest), "--output", "json"])

    error: Final[dict[str, str]] = json.loads(capsys.readouterr().out)["errors"][0]
    assert (error["environment"], "'missing-pipx-python' found in PIPX_DEFAULT_PYTHON" in error["message"]) == (
        "pycowsay",
        True,
    )
    assert not (CTX.venvs / "pycowsay").exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_selects_dependency_apps(
    write_manifest: Callable[[str], Path],
    local_extras_wheel: Path,
) -> None:
    package: Final[str] = f"repeatme[tools] @ {local_extras_wheel.as_uri()}"
    manifest: Final[Path] = write_manifest(_manifest(package, "repeatme", 'include-resources-from = ["PyCowsay"]\n'))

    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "repeatme").main_package
    assert (
        metadata.exposure.include_resources_from,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.bin_dir / app_name("black")).exists(),
    ) == (["pycowsay"], True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_prunes_undeclared_tool(write_manifest: Callable[[str], Path]) -> None:
    assert not run_pipx_cli(["install", "black"])
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay"))

    assert not run_pipx_cli(["manifest", "sync", "--prune", str(manifest)])

    assert not (CTX.venvs / "black").exists()


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_reports_failed_prune(
    write_manifest: Callable[[str], Path],
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    blocked: Final[Path] = CTX.venvs / "stale"
    blocked.mkdir(parents=True)
    mocker.patch("pipx.commands.uninstall.rmdir_via_trash", autospec=True)
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay"))

    assert run_pipx_cli(["manifest", "sync", "--prune", str(manifest), "--output", "json"]) == 1

    assert json.loads(capsys.readouterr().out) == {
        "pipx_result_version": "1",
        "command": ["manifest", "sync"],
        "status": "partial",
        "exit_code": 1,
        "data": {"environments": ["pycowsay"], "locks": []},
        "errors": [
            {
                "code": "environment_uninstall_failed",
                "environment": "stale",
                "message": f"Failed to remove environment {blocked}.",
                "package": None,
            },
        ],
    }


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that bind the current user")
def test_sync_manifest_prunes_after_launcher_removal_fails(
    pinned_manifest: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", "black"])
    (removable := CTX.venvs / "stale").mkdir()
    capsys.readouterr()

    CTX.bin_dir.chmod(0o555)
    try:
        assert run_pipx_cli(["manifest", "sync", "--prune", str(pinned_manifest), "--output", "json"]) == 1
    finally:
        CTX.bin_dir.chmod(0o755)

    result = json.loads(capsys.readouterr().out)
    (error,) = result["errors"]
    assert (result["status"], error["code"], error["environment"], removable.exists()) == (
        "partial",
        "environment_uninstall_failed",
        "black",
        False,
    )


@pytest.fixture
def pinned_manifest(
    write_manifest: Callable[[str], Path], installed_pycowsay: Path, capsys: pytest.CaptureFixture[str]
) -> Path:
    assert not run_pipx_cli(["pin", installed_pycowsay.name])
    capsys.readouterr()
    return write_manifest(_manifest("pycowsay", "pycowsay"))


def test_sync_manifest_reports_ambiguous_prune_backup(
    pinned_manifest: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (CTX.trash / "stale-a-pipx-recovery").mkdir(parents=True)
    (CTX.trash / "stale-b-pipx-recovery").mkdir()

    assert run_pipx_cli(["manifest", "sync", "--prune", str(pinned_manifest), "--output", "json"]) == 1

    result = json.loads(capsys.readouterr().out)
    (error,) = result["errors"]
    assert (result["status"], error["code"], error["environment"]) == ("error", "environment_uninstall_failed", "stale")


def test_sync_manifest_counts_successful_prune_when_all_tools_are_pinned(
    pinned_manifest: Path,
    block_directory: Callable[[Path], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    block_directory(CTX.venvs / "blocked")
    (removable := CTX.venvs / "stale").mkdir()

    assert run_pipx_cli(["manifest", "sync", "--prune", str(pinned_manifest), "--output", "json"]) == 1

    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["data"]["environments"], removable.exists()) == ("partial", [], False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_prunes_undeclared_tool_with_pending_reinstall(write_manifest: Callable[[str], Path]) -> None:
    assert not run_pipx_cli(["install", "black"])
    venv_dir: Final[Path] = CTX.venvs / "black"
    CTX.trash.mkdir(exist_ok=True)
    backup: Final[Path] = venv_dir.rename(CTX.trash / "black-d9fca04d-pipx-recovery")
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay"))

    assert not run_pipx_cli(["manifest", "sync", "--prune", str(manifest)])

    assert (venv_dir.exists(), backup.exists(), (CTX.bin_dir / app_name("black")).exists()) == (False, False, False)


@pytest.mark.usefixtures("pipx_temp_env", "environment_to_hide")
def test_sync_manifest_hides_resources(
    write_manifest: Callable[[str], Path],
) -> None:
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay", "expose = false\n"))

    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    assert (
        PipxMetadata(CTX.venvs / "pycowsay").exposure_enabled,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
    ) == (False, False)


@pytest.fixture(params=[False, True], ids=["new", "previously-exposed"])
def environment_to_hide(request: pytest.FixtureRequest, pipx_temp_env: None) -> None:
    del pipx_temp_env
    if request.param:
        assert not run_pipx_cli(["install", "pycowsay"])


def test_sync_manifest_recovers_interrupted_removal_of_hidden_resources(
    installed_pycowsay: Path, write_manifest: Callable[[str], Path], mocker: MockerFixture
) -> None:
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay", "expose = false"))
    exposed: Final[Path] = CTX.bin_dir / app_name("pycowsay")
    interrupted = mocker.patch(
        "pipx.commands.common.safe_unlink", autospec=True, side_effect=PipxError("Cannot remove app")
    )

    assert run_pipx_cli(["manifest", "sync", str(manifest)])
    assert exposed.is_file()
    mocker.stop(interrupted)
    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    assert (PipxMetadata(installed_pycowsay).exposure_enabled, exposed.exists()) == (False, False)


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param([], id="exposed"),
        pytest.param([["unexpose", "pycowsay"]], id="unexposed"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_keeps_injected_apps(write_manifest: Callable[[str], Path], setup: list[list[str]]) -> None:
    for command in [["install", "pycowsay"], ["inject", "--include-apps", "pycowsay", "isort"], *setup]:
        assert not run_pipx_cli(command)
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay"))

    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    assert [(CTX.bin_dir / app_name(app)).is_file() for app in ("pycowsay", "isort")] == [True, True]


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize("setting", [pytest.param("", id="keep-exposed"), pytest.param("expose = false\n", id="hide")])
def test_sync_manifest_keeps_exposed_file_when_interrupted(
    write_manifest: Callable[[str], Path], mocker: MockerFixture, setting: str
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    exposed: Final[Path] = CTX.bin_dir / app_name("pycowsay")
    original: Final[os.stat_result] = exposed.lstat()
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay", setting))
    mocker.patch("pipx.venv.Venv.install_package", autospec=True, side_effect=KeyboardInterrupt)

    assert run_pipx_cli(["manifest", "sync", str(manifest)])

    current: Final[os.stat_result] = exposed.lstat()
    assert (
        PipxMetadata(CTX.venvs / "pycowsay").exposure_enabled,
        os.path.samestat(original, current),
        current.st_ctime_ns,
    ) == (True, True, original.st_ctime_ns)


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_restores_environment_after_missing_app(
    write_manifest: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay", 'apps = ["pycowsay"]\n'))
    assert not run_pipx_cli(["manifest", "sync", str(manifest)])
    (marker := CTX.venvs / "pycowsay" / "marker").touch()
    write_manifest(_manifest("pycowsay", "pycowsay", 'apps = ["missing"]\n'))
    capsys.readouterr()

    assert run_pipx_cli(["manifest", "sync", str(manifest)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (
        "Package pycowsay does not provide expected app missing" in capsys.readouterr().err,
        marker.exists(),
        metadata.main_package.expected_apps,
        metadata.exposure_enabled,
        (CTX.bin_dir / app_name("pycowsay")).is_file(),
    ) == (True, True, ["pycowsay"], True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_reapplies_lock(
    write_manifest: Callable[[str], Path],
    make_pylock: Callable[[str, str], Path],
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    manifest: Final[Path] = write_manifest(
        _manifest("pycowsay>=0", "pycowsay", f'apps = ["pycowsay"]\nlock = "{lock_file.name}"\n')
    )
    assert not run_pipx_cli(["manifest", "sync", str(manifest)])
    (marker := CTX.venvs / "pycowsay" / "marker").touch()

    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (metadata.package_version, metadata.lock_file, marker.exists()) == (
        "0.0.0.2",
        lock_file.resolve(),
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_uses_recovered_environment_state(
    write_manifest: Callable[[str], Path], make_pylock: Callable[[str, str], Path]
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    CTX.trash.mkdir(exist_ok=True)
    backup: Final[Path] = venv_dir.rename(CTX.trash / "pycowsay-d9fca04d-pipx-recovery")
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    manifest: Final[Path] = write_manifest(_manifest("pycowsay>=0", "pycowsay", f'lock = "{lock_file.name}"\n'))

    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    metadata: Final[PackageInfo] = PipxMetadata(venv_dir).main_package
    assert (metadata.lock_file, metadata.package_version, backup.exists()) == (lock_file.resolve(), "0.0.0.2", False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_clears_app_and_lock_state(
    write_manifest: Callable[[str], Path],
    make_pylock: Callable[[str, str], Path],
    package_cache_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli([
        "install",
        "--cooldown",
        "7",
        f"--pip-args=--no-index --find-links={package_cache_dir}",
        "pycowsay",
    ])
    manifest: Final[Path] = write_manifest(
        _manifest("pycowsay", "pycowsay", f'apps = ["pycowsay"]\nlock = "{lock_file.name}"\n')
    )
    caplog.clear()
    assert not run_pipx_cli(["manifest", "sync", str(manifest)])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    locked: Final[PackageInfo] = PipxMetadata(venv_dir).main_package
    assert (locked.lock_file, locked.cooldown_days, "--uploaded-prior-to" in caplog.text) == (
        lock_file.resolve(),
        7,
        False,
    )
    (marker := venv_dir / "marker").touch()
    write_manifest(_manifest("pycowsay", "pycowsay"))

    caplog.clear()
    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    metadata: Final[PackageInfo] = PipxMetadata(venv_dir).main_package
    assert (
        metadata.expected_apps,
        metadata.lock_file,
        metadata.cooldown_days,
        marker.exists(),
        "--uploaded-prior-to P7D" in caplog.text,
    ) == ([], None, 7, False, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_replays_recorded_install_options(
    write_manifest: Callable[[str], Path],
    package_cache_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pip_args: Final[list[str]] = ["--no-index", f"--find-links={package_cache_dir}"]
    assert not run_pipx_cli(["install", f"--pip-args={' '.join(pip_args)}", "--system-site-packages", "pycowsay"])
    manifest: Final[Path] = write_manifest(_manifest("pycowsay", "pycowsay"))
    caplog.clear()

    assert not run_pipx_cli(["manifest", "sync", str(manifest)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (
        f"--force-reinstall {' '.join(pip_args)} pycowsay" in caplog.text,
        metadata.main_package.pip_args,
        metadata.venv_args,
    ) == (True, pip_args, ["--system-site-packages"])


@pytest.mark.parametrize(
    ("content", "expected_error"),
    [
        pytest.param("invalid", "Cannot read manifest", id="toml"),
        pytest.param(f"{_manifest()}\n[extra]\n", "Unknown manifest table", id="root"),
        pytest.param("project = []\n", "Manifest project must be a table", id="project-type"),
        pytest.param(
            _manifest().replace("dependencies = []", "dependencies = []\nextra = true"),
            "Unknown manifest project key",
            id="project-key",
        ),
        pytest.param(
            _manifest().replace('name = "pipx-tools"', "name = 1"),
            "requires string name and version",
            id="project-name",
        ),
        pytest.param(
            _manifest().replace("dependencies = []", 'dependencies = ["black"]'),
            "project dependencies must be empty",
            id="project-dependencies",
        ),
        pytest.param(
            _manifest().replace('requires-python = ">=3.10"', "requires-python = true"),
            "requires-python must be a string",
            id="requires-python",
        ),
        pytest.param(
            _manifest().replace("black = ['black']", ""),
            "dependency-groups must be a non-empty table",
            id="groups-empty",
        ),
        pytest.param(
            _manifest().replace("black = ['black']", 'black = "black"'),
            "must contain one package requirement",
            id="group-type",
        ),
        pytest.param(
            _manifest().replace("black = ['black']", "black = ['black', 'ruff']"),
            "must contain one package requirement",
            id="group-size",
        ),
        pytest.param(
            _manifest().replace("black = ['black']", "black = [1]"),
            "must contain one package requirement",
            id="group-package",
        ),
        pytest.param(
            _manifest().replace('[tool.pipx]\nversion = "1.0"', "tool = []"),
            "Manifest tool must be a table",
            id="tool-type",
        ),
        pytest.param(f"{_manifest()}\n[tool.other]\n", "Unknown manifest tool table", id="tool-table"),
        pytest.param(f"{_manifest()}\n[tool]\nnab = true\n", "tool.nab must be a table", id="nab"),
        pytest.param(
            _manifest().replace('[tool.pipx]\nversion = "1.0"', "[tool.nab]"),
            "tool.pipx must be a table",
            id="pipx-missing",
        ),
        pytest.param(
            _manifest().replace('[tool.pipx]\nversion = "1.0"', "[tool]\npipx = true"),
            "tool.pipx must be a table",
            id="pipx-type",
        ),
        pytest.param(f"{_manifest()}unknown = true\n", "Unknown tool.pipx key", id="pipx-key"),
        pytest.param(_manifest().replace('version = "1.0"', 'version = "2.0"'), "Manifest version", id="version"),
        pytest.param(f"{_manifest()}tools = []\n", "tool.pipx.tools must be a table", id="tools-type"),
        pytest.param(
            f"{_manifest()}\n[tool.pipx.tools.ruff]\n",
            "Missing dependency groups for manifest tools",
            id="tool-group",
        ),
        pytest.param(
            f'{_manifest()}\n[tool.pipx.tools]\nblack = "black"\n',
            "Manifest tool black must be a table",
            id="tool-value",
        ),
        pytest.param(_manifest("black", "Black"), "must be normalized", id="name"),
        pytest.param(
            _manifest("black", "black", "unknown = true\n"),
            "Unknown key for manifest tool black",
            id="tool-key",
        ),
        pytest.param(_manifest("["), "invalid package requirement", id="package"),
        pytest.param(
            _manifest('black; python_version > "3.10"'),
            "cannot use an environment marker",
            id="marker",
        ),
        pytest.param(
            _manifest("black", "black-other", 'suffix = "-one"\n'),
            "must match package black",
            id="environment",
        ),
        pytest.param(_manifest("black", "black", "suffix = true\n"), "suffix must be a string", id="suffix"),
        pytest.param(
            _manifest("black", "black", 'apps = "black"\n'),
            "apps must be non-empty strings",
            id="apps-type",
        ),
        pytest.param(
            _manifest("black", "black", 'apps = [""]\n'),
            "apps must be non-empty strings",
            id="app-empty",
        ),
        pytest.param(
            _manifest("black", "black", 'apps = ["black", "black"]\n'),
            "apps must be unique",
            id="apps-duplicate",
        ),
        pytest.param(
            _manifest("black", "black", 'include-dependencies = "yes"\n'),
            "include-dependencies must be a boolean",
            id="include-dependencies",
        ),
        pytest.param(
            _manifest("black", "black", 'include-resources-from = "pycowsay"\n'),
            "include-resources-from must be non-empty strings",
            id="include-resources-from-type",
        ),
        pytest.param(
            _manifest("black", "black", 'include-resources-from = [""]\n'),
            "include-resources-from must be non-empty strings",
            id="include-resources-from-empty",
        ),
        pytest.param(
            _manifest("black", "black", 'include-resources-from = ["PyCowsay", "pycowsay"]\n'),
            "include-resources-from must be unique",
            id="include-resources-from-duplicate",
        ),
        pytest.param(
            _manifest(
                "black",
                "black",
                'include-dependencies = true\ninclude-resources-from = ["pycowsay"]\n',
            ),
            "cannot combine include-dependencies",
            id="include-resources-from-all",
        ),
        pytest.param(
            _manifest("black", "black", 'expose = "yes"\n'),
            "expose must be a boolean",
            id="expose",
        ),
        pytest.param(_manifest("black", "black", "lock = 1\n"), "lock must be a path string", id="lock-type"),
        pytest.param(
            _manifest("black", "black", 'lock = "black.lock"\n'),
            "lock must be named",
            id="lock-name",
        ),
        pytest.param(
            _manifest("black", "black", 'lock = "pylock.black.toml"\n'),
            "Lock file does not exist",
            id="lock-missing",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_rejects_invalid_input(
    write_manifest: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
    content: str,
    expected_error: str,
) -> None:
    assert run_pipx_cli(["manifest", "sync", str(write_manifest(content))])
    assert expected_error in capsys.readouterr().err


@pytest.mark.parametrize(
    ("create", "expected_error"),
    [
        pytest.param(lambda _: None, "does not exist", id="missing"),
        pytest.param(Path.mkdir, "Cannot read manifest", id="directory"),
        pytest.param(
            lambda path: path.write_bytes(b'[project]\nname = "\xe9"\n'),
            "Cannot read manifest",
            id="not-utf-8",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_rejects_unreadable_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    create: Callable[[Path], None],
    expected_error: str,
) -> None:
    create(manifest := tmp_path / "missing.toml")

    assert run_pipx_cli(["manifest", "sync", str(manifest)])

    assert expected_error in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_rejects_duplicate_locks(
    write_manifest: Callable[[str], Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "pylock.tools.toml").touch()
    manifest: Final[Path] = write_manifest(
        """[project]
name = "pipx-tools"
version = "1"
dependencies = []

[dependency-groups]
black = ["black"]
pycowsay = ["pycowsay"]

[tool.pipx]
version = "1.0"

[tool.pipx.tools.black]
lock = "pylock.tools.toml"

[tool.pipx.tools.pycowsay]
lock = "pylock.tools.toml"
"""
    )

    assert run_pipx_cli(["manifest", "sync", str(manifest)])
    assert "Lock files must be unique per tool" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_lock_manifest_generates_named_locks(
    write_manifest: Callable[[str], Path],
    tmp_path: Path,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest: Final[Path] = write_manifest(
        """[project]
name = "pipx-tools"
version = "1"
dependencies = []

[dependency-groups]
black = ["black>=22,<23"]
pycowsay = ["pycowsay"]

[tool.pipx]
version = "1.0"

[tool.pipx.tools.black]
lock = "locks/pylock.toml"

[tool.nab]
offline = false
"""
    )
    (lock_file := tmp_path / "locks" / "pylock.toml").parent.mkdir()
    lock_file.write_text("old\n", encoding="utf-8")
    observed: Final[list[tuple[str, list[str], str]]] = []

    def run_nab(command: list[str], *, check: bool, cwd: Path) -> subprocess.CompletedProcess[str]:
        del check, cwd
        generated_lock: Final[Path] = Path(command[command.index("--output") + 1])
        observed.append((
            Path(command[2]).read_text(encoding="utf-8"),
            command[3 : command.index("--output")],
            generated_lock.read_text(encoding="utf-8"),
        ))
        generated_lock.write_text('lock-version = "1.0"\ncreated-by = "nab"\n', encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    mocker.patch.object(manifest_module, "which_on_path", autospec=True, return_value="/usr/bin/nab")
    run: Final[MockType] = mocker.patch.object(manifest_module.subprocess, "run", autospec=True, side_effect=run_nab)

    assert not run_pipx_cli(["manifest", "lock", str(manifest)])

    assert (
        run.call_count,
        observed,
        lock_file.read_text(encoding="utf-8"),
        "locked" in capsys.readouterr().out,
    ) == (
        1,
        [
            (
                manifest.read_text(encoding="utf-8"),
                ["--groups", "black", "--project-default-group", "black"],
                "old\n",
            )
        ],
        'lock-version = "1.0"\ncreated-by = "nab"\n',
        True,
    )


class _NabRun(Protocol):
    def __call__(self, command: list[str], *, check: bool, cwd: Path) -> subprocess.CompletedProcess[str]: ...


def _nab_fails(command: list[str], *, check: bool, cwd: Path) -> subprocess.CompletedProcess[str]:
    del check, cwd
    return subprocess.CompletedProcess(command, 1)


def _nab_writes_nothing(command: list[str], *, check: bool, cwd: Path) -> subprocess.CompletedProcess[str]:
    del check, cwd
    Path(command[command.index("--output") + 1]).unlink()
    return subprocess.CompletedProcess(command, 0)


@pytest.mark.parametrize(
    ("run_nab", "expected_error"),
    [
        pytest.param(_nab_fails, "nab failed to lock black", id="failure"),
        pytest.param(_nab_writes_nothing, "nab did not create pylock.toml", id="missing-output"),
        pytest.param(OSError("unavailable"), "Cannot write manifest locks: unavailable", id="os-error"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_lock_manifest_preserves_existing_lock_after_failure(
    write_manifest: Callable[[str], Path],
    tmp_path: Path,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
    *,
    run_nab: _NabRun | OSError,
    expected_error: str,
) -> None:
    manifest: Final[Path] = write_manifest(_manifest("black", "black", 'lock = "pylock.toml"\n'))
    (lock_file := tmp_path / "pylock.toml").write_text("old\n", encoding="utf-8")
    mocker.patch.object(manifest_module, "which_on_path", autospec=True, return_value="/usr/bin/nab")
    mocker.patch.object(manifest_module.subprocess, "run", autospec=True, side_effect=run_nab)

    assert run_pipx_cli(["manifest", "lock", str(manifest)])

    assert (expected_error in capsys.readouterr().err, lock_file.read_text(encoding="utf-8")) == (True, "old\n")


@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock")
def test_lock_manifest_rolls_back_every_lock_when_one_replacement_fails(
    write_manifest: Callable[[str], Path],
    tmp_path: Path,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest: Final[Path] = write_manifest(f"{_TWO_LOCKS_MANIFEST}\n[tool.nab]\noffline = false\n")
    (tmp_path / "pylock.black.toml").write_text("old-black\n", encoding="utf-8")
    (tmp_path / "pylock.pycowsay.toml").write_text("old-pycowsay\n", encoding="utf-8")

    real_replace = Path.replace
    swap_ins: Final[list[Path]] = []

    def replace(self: Path, target: Path) -> Path:
        source, destination = Path(self), Path(target)
        if destination.name.startswith("pylock") and ".previous" not in destination.parts + source.parts:
            assert destination.read_text(encoding="utf-8") == f"old-{destination.name.split('.')[1]}\n"
            swap_ins.append(destination)
            if len(swap_ins) == 2:
                msg = "replace failed"
                raise OSError(msg)
        return real_replace(self, target)

    mocker.patch.object(Path, "replace", autospec=True, side_effect=replace)

    assert run_pipx_cli(["manifest", "lock", str(manifest)])

    assert (
        "Cannot write manifest locks" in capsys.readouterr().err,
        (tmp_path / "pylock.black.toml").read_text(encoding="utf-8"),
        (tmp_path / "pylock.pycowsay.toml").read_text(encoding="utf-8"),
    ) == (True, "old-black\n", "old-pycowsay\n")


@pytest.mark.parametrize(
    "previous", [pytest.param((), id="created"), pytest.param(("pylock.black.toml",), id="replaced")]
)
@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock")
def test_lock_manifest_rollback_keeps_an_edit_to_an_already_published_lock(
    write_manifest: Callable[[str], Path], tmp_path: Path, mocker: MockerFixture, previous: tuple[str, ...]
) -> None:
    manifest: Final[Path] = write_manifest(_TWO_LOCKS_MANIFEST)
    for name in (*previous, "pylock.pycowsay.toml"):
        (tmp_path / name).write_text("previous", encoding="utf-8")
    first: Final[Path] = tmp_path / "pylock.black.toml"
    second: Final[Path] = tmp_path / "pylock.pycowsay.toml"
    real_replace = Path.replace

    def replace_file(source: Path, target: Path) -> Path:
        if target == second:
            assert first.read_text(encoding="utf-8") == "new\n"
            published = first.stat()
            first.write_text("own\n", encoding="utf-8")
            os.utime(first, ns=(published.st_atime_ns, published.st_mtime_ns))
            msg = "disk full"
            raise OSError(msg)
        return real_replace(source, target)

    mocker.patch.object(Path, "replace", autospec=True, side_effect=replace_file)

    assert run_pipx_cli(["manifest", "lock", str(manifest)])
    assert (first.read_text(encoding="utf-8"), second.read_text(encoding="utf-8")) == ("own\n", "previous")


@pytest.mark.parametrize(
    "interrupt_after",
    [
        pytest.param(0, id="uninterrupted"),
        pytest.param(1, id="first-replacement"),
        pytest.param(2, id="last-replacement"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock", "signal_handlers")
def test_lock_manifest_keeps_all_locks_when_interrupted(
    write_manifest: Callable[[str], Path],
    tmp_path: Path,
    mocker: MockerFixture,
    interrupt_after: int,
) -> None:
    manifest: Final[Path] = write_manifest(_TWO_LOCKS_MANIFEST)
    locks: Final[list[Path]] = [tmp_path / "pylock.black.toml", tmp_path / "pylock.pycowsay.toml"]
    for lock in locks:
        lock.write_text("old\n", encoding="utf-8")

    real_replace = Path.replace
    replacements: Final[list[Path]] = []

    def replace(self: Path, target: Path) -> Path:
        result: Final[Path] = real_replace(self, target)
        if target in locks:
            replacements.append(target)
            if len(replacements) == interrupt_after:
                signal.raise_signal(signal.SIGINT)
        return result

    mocker.patch.object(Path, "replace", autospec=True, side_effect=replace)

    assert run_pipx_cli(["manifest", "lock", str(manifest)]) == bool(interrupt_after)
    assert [lock.read_text(encoding="utf-8") for lock in locks] == ["new\n", "new\n"]


@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock", "signal_handlers")
def test_lock_manifest_finishes_rollback_through_interrupt(
    write_manifest: Callable[[str], Path], tmp_path: Path, mocker: MockerFixture
) -> None:
    manifest: Final[Path] = write_manifest(_TWO_LOCKS_MANIFEST)
    locks: Final[list[Path]] = [tmp_path / "pylock.black.toml", tmp_path / "pylock.pycowsay.toml"]
    for lock in locks:
        lock.write_text("old\n", encoding="utf-8")
    real_replace = Path.replace

    def replace(self: Path, target: Path) -> Path:
        if target == locks[1] and self.parent.name != ".previous":
            msg = "replace failed"
            raise OSError(msg)
        result: Final[Path] = real_replace(self, target)
        if target == locks[0] and self.parent.name == ".previous":
            signal.raise_signal(signal.SIGINT)
        return result

    mocker.patch.object(Path, "replace", autospec=True, side_effect=replace)

    assert run_pipx_cli(["manifest", "lock", str(manifest)])
    assert [lock.read_text(encoding="utf-8") for lock in locks] == ["old\n", "old\n"]


@pytest.mark.usefixtures("pipx_temp_env", "signal_handlers")
def test_lock_manifest_interrupts_generation_before_replacing_locks(
    write_manifest: Callable[[str], Path], tmp_path: Path, mocker: MockerFixture
) -> None:
    manifest: Final[Path] = write_manifest(_TWO_LOCKS_MANIFEST)
    locks: Final[list[Path]] = [tmp_path / "pylock.black.toml", tmp_path / "pylock.pycowsay.toml"]
    for lock in locks:
        lock.write_text("old\n", encoding="utf-8")
    generated: Final[list[Path]] = []

    def run_nab(command: list[str], *, check: bool, cwd: Path) -> subprocess.CompletedProcess[str]:
        del check, cwd
        generated.append(Path(command[command.index("--output") + 1]))
        signal.raise_signal(signal.SIGINT)
        generated[-1].write_text("new\n", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    mocker.patch.object(manifest_module, "which_on_path", autospec=True, return_value="/usr/bin/nab")
    mocker.patch.object(manifest_module.subprocess, "run", autospec=True, side_effect=run_nab)

    assert run_pipx_cli(["manifest", "lock", str(manifest)])
    assert len(generated) == 1
    assert [lock.read_text(encoding="utf-8") for lock in locks] == ["old\n", "old\n"]


@pytest.fixture
def nab_writes_new_lock(mocker: MockerFixture) -> None:
    def run_nab(command: list[str], *, check: bool, cwd: Path) -> subprocess.CompletedProcess[str]:
        del check, cwd
        Path(command[command.index("--output") + 1]).write_text("new\n", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    mocker.patch.object(manifest_module, "which_on_path", autospec=True, return_value="/usr/bin/nab")
    mocker.patch.object(manifest_module.subprocess, "run", autospec=True, side_effect=run_nab)


@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock")
def test_lock_manifest_refuses_directory_target(
    write_manifest: Callable[[str], Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest: Final[Path] = write_manifest(_TWO_LOCKS_MANIFEST)
    (tmp_path / "pylock.black.toml").write_text("old-black\n", encoding="utf-8")
    (tmp_path / "pylock.pycowsay.toml").mkdir()

    assert run_pipx_cli(["manifest", "lock", str(manifest)])

    assert (
        "Cannot write manifest locks" in capsys.readouterr().err,
        (tmp_path / "pylock.black.toml").read_text(encoding="utf-8"),
        (tmp_path / "pylock.pycowsay.toml").is_dir(),
    ) == (True, "old-black\n", True)


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
@pytest.mark.parametrize("mode", [pytest.param(0o770, id="group"), pytest.param(0o1777, id="sticky")])
@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock")
def test_lock_manifest_requires_protected_output_directory(
    write_manifest: Callable[[str], Path], tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: int
) -> None:
    manifest: Final[Path] = write_manifest(_manifest(tool='lock = "locks/pylock.toml"'))
    directory: Final[Path] = tmp_path / "locks"
    directory.mkdir()
    directory.chmod(mode)
    lock: Final[Path] = directory / "pylock.toml"
    lock.write_text("previous", encoding="utf-8")

    assert run_pipx_cli(["manifest", "lock", str(manifest)])

    assert ("another account can change" in capsys.readouterr().err, lock.read_text(encoding="utf-8")) == (
        True,
        "previous",
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
@pytest.mark.parametrize(
    ("mode", "permitted"), [pytest.param(0o700, True, id="private"), pytest.param(0o770, False, id="shared")]
)
@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock")
def test_lock_manifest_checks_declared_directory_alias(
    write_manifest: Callable[[str], Path], tmp_path: Path, mode: int, permitted: bool
) -> None:
    manifest: Final[Path] = write_manifest(_manifest(tool='lock = "links/output/pylock.toml"'))
    (links := tmp_path / "links").mkdir()
    links.chmod(mode)
    (output := tmp_path / "output").mkdir()
    (links / "output").symlink_to(output, target_is_directory=True)

    assert run_pipx_cli(["manifest", "lock", str(manifest)]) == int(not permitted)
    assert (output / "pylock.toml").is_file() is permitted


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock")
def test_lock_manifest_accepts_owned_directory_below_sticky_parent(
    write_manifest: Callable[[str], Path], tmp_path: Path
) -> None:
    manifest: Final[Path] = write_manifest(_manifest(tool='lock = "locks/mine/pylock.toml"'))
    directory: Final[Path] = tmp_path / "locks"
    directory.mkdir()
    directory.chmod(0o1777)
    (directory / "mine").mkdir(mode=0o700)

    assert not run_pipx_cli(["manifest", "lock", str(manifest)])

    assert (directory / "mine" / "pylock.toml").read_text(encoding="utf-8") == "new\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
@pytest.mark.usefixtures("pipx_temp_env", "nab_writes_new_lock")
def test_lock_manifest_creates_protected_output_directories(
    write_manifest: Callable[[str], Path], tmp_path: Path
) -> None:
    manifest: Final[Path] = write_manifest(_manifest(tool='lock = "locks/tool/pylock.toml"'))
    previous_umask = os.umask(0)
    try:
        assert not run_pipx_cli(["manifest", "lock", str(manifest)])
    finally:
        os.umask(previous_umask)

    assert [(tmp_path / name).stat().st_mode & 0o777 for name in ("locks", "locks/tool")] == [0o755, 0o755]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
@pytest.mark.usefixtures("pipx_temp_env")
def test_lock_manifest_publishes_protected_files(
    write_manifest: Callable[[str], Path], tmp_path: Path, mocker: MockerFixture
) -> None:
    manifest: Final[Path] = write_manifest(_TWO_LOCKS_MANIFEST)
    previous: Final[Path] = tmp_path / "pylock.black.toml"
    previous.touch(mode=0o600)

    def run_nab(command: list[str], *, check: bool, cwd: Path) -> subprocess.CompletedProcess[str]:
        del check, cwd
        output: Final[Path] = Path(command[command.index("--output") + 1])
        output.write_text("resolved", encoding="utf-8")
        output.chmod(0o666)
        return subprocess.CompletedProcess(command, 0)

    mocker.patch.object(manifest_module, "which_on_path", autospec=True, return_value="/usr/bin/nab")
    mocker.patch.object(manifest_module.subprocess, "run", autospec=True, side_effect=run_nab)

    assert not run_pipx_cli(["manifest", "lock", str(manifest)])

    assert (previous.stat().st_mode & 0o777, (tmp_path / "pylock.pycowsay.toml").stat().st_mode & 0o777) == (
        0o600,
        0o644,
    )


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "resolving",
    [pytest.param("pylock.black.toml", id="earlier-group"), pytest.param("pylock.pycowsay.toml", id="own-group")],
)
def test_lock_manifest_preserves_a_concurrent_edit(
    write_manifest: Callable[[str], Path],
    tmp_path: Path,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
    resolving: str,
) -> None:
    manifest: Final[Path] = write_manifest(_TWO_LOCKS_MANIFEST)
    edited: Final[Path] = tmp_path / "pylock.pycowsay.toml"
    edited.write_text("previous", encoding="utf-8")

    def run_nab(command: list[str], *, check: bool, cwd: Path) -> subprocess.CompletedProcess[str]:
        del check, cwd
        output: Final[Path] = Path(command[command.index("--output") + 1])
        output.write_text("resolved", encoding="utf-8")
        if output.name == resolving:
            edited.write_text("manual edit", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    mocker.patch.object(manifest_module, "which_on_path", autospec=True, return_value="/usr/bin/nab")
    mocker.patch.object(manifest_module.subprocess, "run", autospec=True, side_effect=run_nab)

    assert run_pipx_cli(["manifest", "lock", str(manifest)])

    assert (
        "changed during resolution" in capsys.readouterr().err,
        (tmp_path / "pylock.black.toml").exists(),
        edited.read_text(encoding="utf-8"),
    ) == (True, False, "manual edit")


@pytest.mark.parametrize(
    "lock",
    [
        pytest.param("../outside/pylock.toml", id="parent"),
        pytest.param("{outside}/pylock.toml", id="absolute"),
        pytest.param("link/pylock.toml", id="symlink"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_lock_manifest_refuses_lock_outside_manifest_directory(
    tmp_path: Path,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
    lock: str,
) -> None:
    (manifest_dir := tmp_path / "manifest").mkdir()
    (outside := tmp_path / "outside").mkdir()
    (outside_lock := outside / "pylock.toml").write_text("old\n", encoding="utf-8")
    (manifest_dir / "link").symlink_to(outside, target_is_directory=True)
    (manifest := manifest_dir / "pipx.toml").write_text(
        _manifest(tool=f'lock = "{lock.format(outside=outside.as_posix())}"\n'), encoding="utf-8"
    )
    mocker.patch.object(manifest_module, "which_on_path", autospec=True, return_value="/usr/bin/nab")
    run: Final[MockType] = mocker.patch.object(manifest_module.subprocess, "run", autospec=True)

    assert run_pipx_cli(["manifest", "lock", str(manifest)])

    assert (
        "must be inside the manifest directory" in capsys.readouterr().err,
        run.called,
        outside_lock.read_text(encoding="utf-8"),
    ) == (True, False, "old\n")


@pytest.mark.parametrize(
    ("nab", "lock", "expected_error"),
    [
        pytest.param(None, 'lock = "pylock.toml"\n', "nab command is required", id="nab"),
        pytest.param("/usr/bin/nab", "", "does not declare any lock files", id="lock"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_lock_manifest_requires_nab_and_lock(
    write_manifest: Callable[[str], Path],
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
    *,
    nab: str | None,
    lock: str,
    expected_error: str,
) -> None:
    manifest: Final[Path] = write_manifest(_manifest("black", "black", lock))
    mocker.patch.object(manifest_module, "which_on_path", autospec=True, return_value=nab)

    assert run_pipx_cli(["manifest", "lock", str(manifest)])
    assert expected_error in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_sync_manifest_invalid_requirement_hides_url_credentials(
    write_manifest: Callable[[str], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    package: Final[str] = "internal-tool git+https://bot:s3cr3ttok@host/repo.git"

    assert run_pipx_cli(["manifest", "sync", str(write_manifest(_manifest(package, "internal")))])

    err: Final[str] = capsys.readouterr().err
    output: Final[str] = err + current_log_file().read_text(encoding="utf-8")
    assert (redact_url_credentials(package) in " ".join(err.split()), "s3cr3ttok" in output) == (True, False)
