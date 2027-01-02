from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from threading import Event
from typing import TYPE_CHECKING, Final

import pytest
from filelock import AcquireReturnProxy, FileLock

from harness import SKIP_IF_WINDOWS, run_pipx_cli
from pipx import paths, shared_libs
from pipx.backends.pip import PipBackend
from pipx.commands.outdated import inspect_outdated
from pipx.constants import PIPX_SHARED_PTH, WINDOWS
from pipx.options import OutdatedOptions
from pipx.pipx_metadata_file import PipxMetadata
from pipx.shared_libs import DISABLE_SHARED_LIBS_AUTO_UPGRADE, SHARED_LIBS_MAX_AGE_SEC, shared_pip_cooldown
from pipx.subprocess_runner import get_site_packages, run_subprocess
from pipx.util import PipxError
from pipx.venv import Venv, VenvContainer

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from concurrent.futures import Future
    from contextlib import AbstractContextManager
    from pathlib import Path

    from pytest_mock import MockerFixture, MockType
    from pytest_subprocess import FakeProcess


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_create_venv_lists_every_shared_site_packages_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # purelib and platlib coincide on the platforms CI runs, so pin a split layout to keep both lines under test
    shared_site_packages: Final[list[Path]] = [tmp_path / "shared" / "purelib", tmp_path / "shared" / "platlib"]
    monkeypatch.setattr(type(shared_libs.SHARED_LIBS), "site_packages", property(lambda _self: shared_site_packages))
    venv_root: Final[Path] = tmp_path / "venv"

    PipBackend().create_venv(
        venv_root, python=sys.executable, venv_args=[], pip_args=[], include_pip=False, verbose=False
    )

    pth_file: Final[Path] = next(venv_root.glob(f"**/{PIPX_SHARED_PTH}"))
    assert pth_file.read_text().splitlines() == [str(path) for path in shared_site_packages]


@pytest.mark.parametrize(
    ("pip_args", "shared_pip_args"),
    [
        pytest.param(["-r", "requirements.txt"], [], id="requirement-file"),
        pytest.param(["-rrequirements.txt"], [], id="requirement-file-attached"),
        pytest.param(["-qr", "requirements.txt"], ["-q"], id="requirement-file-with-short-flag"),
        pytest.param(["--requirement=requirements.txt"], [], id="requirement-file-equals"),
        pytest.param(["--group", "pyproject.toml:dev"], [], id="dependency-group"),
        pytest.param(["--prefix=/private/venv", "--root=/", "--no-cache-dir"], ["--no-cache-dir"], id="private-script"),
        pytest.param(["-e", "project"], [], id="editable"),
        pytest.param(["--editable=project"], [], id="editable-equals"),
        pytest.param(["corelib"], [], id="bare-requirement"),
        pytest.param(["corelib @ file:///wheels/corelib-1.0-py3-none-any.whl"], [], id="direct-reference"),
        pytest.param(["--pre", "--"], ["--pre"], id="option-terminator"),
        pytest.param(["--pre", "--", "corelib"], ["--pre"], id="operand-after-terminator"),
        pytest.param(["--pre", "--", "--no-index"], ["--pre"], id="option-shaped-operand"),
        pytest.param(["--log", "--", "--pre"], ["--log", "--", "--pre"], id="terminator-as-option-value"),
        pytest.param(
            ["--pre", "-r", "requirements.txt", "--index-url", "https://index.example/simple", "corelib"],
            ["--pre", "--index-url", "https://index.example/simple"],
            id="keeps-index-and-other-options",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_create_venv_keeps_requirements_out_of_shared_libs(
    tmp_path: Path, mocker: MockerFixture, pip_args: list[str], shared_pip_args: list[str]
) -> None:
    create: Final[MockType] = mocker.patch.object(type(shared_libs.SHARED_LIBS), "create", autospec=True)
    mocker.patch(
        "pipx.backends.pip.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
    )
    mocker.patch(
        "pipx.backends.pip.get_site_packages", autospec=True, return_value=[tmp_path / "venv" / "site-packages"]
    )
    mocker.patch("pipx.backends.pip.write_shared_pth", autospec=True)

    PipBackend().create_venv(
        tmp_path / "venv", python=sys.executable, venv_args=[], pip_args=pip_args, include_pip=False, verbose=False
    )

    assert create.call_args.kwargs["pip_args"] == shared_pip_args


@pytest.mark.usefixtures("pipx_temp_env")
def test_check_upgrade_shared_libs_keeps_requirements_out_of_shared_libs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    (site_packages := tmp_path / "venv" / "lib" / "python" / "site-packages").mkdir(parents=True)
    (site_packages / PIPX_SHARED_PTH).write_text("")
    monkeypatch.setattr(type(shared_libs.SHARED_LIBS), "is_valid", property(lambda _self: True))
    monkeypatch.setattr(type(shared_libs.SHARED_LIBS), "needs_upgrade", property(lambda _self: True))
    upgrade: Final[MockType] = mocker.patch.object(shared_libs.SHARED_LIBS, "upgrade", autospec=True)

    Venv(tmp_path / "venv").check_upgrade_shared_libs(
        verbose=False, pip_args=["--no-index", "-r", "requirements.txt", "corelib"]
    )

    assert upgrade.call_args.kwargs["pip_args"] == ["--no-index"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_check_upgrade_shared_libs_reports_invalid_shared_libs_with_the_hint_on_its_own_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    monkeypatch.setenv("COLUMNS", "40")
    venv_dir: Final[Path] = tmp_path / "python-language-server"
    (site_packages := venv_dir / "lib" / "python" / "site-packages").mkdir(parents=True)
    (site_packages / PIPX_SHARED_PTH).write_text("")
    monkeypatch.setattr(type(shared_libs.SHARED_LIBS), "is_valid", property(lambda _self: False))
    mocker.patch.object(shared_libs.SHARED_LIBS, "create", autospec=True)

    with pytest.raises(PipxError) as error:
        Venv(venv_dir).check_upgrade_shared_libs(verbose=False, pip_args=[])

    assert (error.value.raw_message, str(error.value).splitlines()[-1]) == (
        (
            f"Error: pipx's shared venv {shared_libs.SHARED_LIBS.root} is invalid and needs re-installation. "
            "To fix this, install or reinstall a package. For example:\n  pipx install python-language-server --force"
        ),
        "  pipx install python-language-server --force",
    )


@pytest.mark.usefixtures("shared_pip_layout")
def test_shared_pip_repair_keeps_requirements_in_the_app(tmp_path: Path, mocker: MockerFixture) -> None:
    failed: Final[subprocess.CompletedProcess[str]] = subprocess.CompletedProcess(
        args=[], returncode=1, stdout="", stderr=""
    )
    succeeded: Final[subprocess.CompletedProcess[str]] = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="", stderr=""
    )
    install: Final[MockType] = mocker.patch(
        "pipx.backends.pip.run_subprocess", autospec=True, side_effect=[failed, succeeded]
    )
    maintenance: Final[MockType] = mocker.patch(
        "pipx.shared_libs.run_subprocess",
        autospec=True,
        side_effect=[
            failed,
            failed,
            subprocess.CompletedProcess(args=[], returncode=0, stdout="bundled-pip.whl", stderr=""),
            succeeded,
        ],
    )

    result: Final[subprocess.CompletedProcess[str]] = PipBackend().install(
        venv_root=tmp_path / "app",
        venv_python=tmp_path / "app-python",
        requirements=["example-app"],
        pip_args=["--no-index", "-r", "app-requirements.txt"],
        verbose=True,
    )

    assert (
        result.returncode,
        [call.args[0][-4:] for call in install.call_args_list],
        maintenance.call_args.args[0][7:],
    ) == (
        0,
        [["--no-index", "-r", "app-requirements.txt", "example-app"]] * 2,
        ["--no-index", "--force-reinstall", "pip >= 26.2.2"],
    )


@pytest.mark.parametrize(
    ("mtime_minus_now", "needs_upgrade"),
    [
        pytest.param(-SHARED_LIBS_MAX_AGE_SEC - 5 * 60, True, id="older-than-max-age"),
        pytest.param(-SHARED_LIBS_MAX_AGE_SEC + 5 * 60, False, id="younger-than-max-age"),
    ],
)
@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_auto_update_shared_libs(mtime_minus_now: float, needs_upgrade: bool) -> None:
    now: Final[float] = time.time()
    shared_libs.SHARED_LIBS.create(verbose=True, pip_args=[])
    shared_libs.SHARED_LIBS.has_been_updated_this_run = False

    os.utime(shared_libs.SHARED_LIBS.pip_path, (now, mtime_minus_now + now))

    assert shared_libs.SHARED_LIBS.needs_upgrade is needs_upgrade


@pytest.mark.skipif(not WINDOWS, reason="Windows-specific test")
@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        pytest.param("pythonw.exe", False, id="missing-interpreter"),
        pytest.param("python.exe", True, id="existing-interpreter"),
    ],
)
@pytest.mark.usefixtures("shared_pip_layout")
def test_shared_libs_validity_checks_base_interpreter(tmp_path: Path, installed: str, expected: bool) -> None:
    (home := tmp_path / "base-python").mkdir()
    (home / installed).touch()
    (shared_libs.SHARED_LIBS.root / "pyvenv.cfg").write_text(f"home = {home}\nversion = 3.14.0\n", encoding="utf-8")

    assert shared_libs.SHARED_LIBS.is_valid is expected


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("shared_pip_layout")
def test_shared_libs_validity_ignores_base_interpreter_off_windows() -> None:
    (shared_libs.SHARED_LIBS.root / "pyvenv.cfg").write_text("home = /nonexistent\n", encoding="utf-8")

    assert shared_libs.SHARED_LIBS.is_valid


@pytest.mark.parametrize(
    "pip_args",
    [
        pytest.param([], id="default"),
        pytest.param(["setuptools"], id="installed-with-pip"),
    ],
)
@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_shared_libs_excludes_setuptools(pip_args: list[str]) -> None:
    shared_libs.SHARED_LIBS.create(verbose=True, pip_args=pip_args)
    listing: Final[str] = subprocess.run(
        [str(shared_libs.SHARED_LIBS.python_path), "-m", "pip", "list", "--format=json"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    installed: Final[set[str]] = {pkg["name"].lower() for pkg in json.loads(listing)}
    assert ("pip" in installed, "setuptools" in installed) == (True, False)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="venvs bundle setuptools before Python 3.12")
@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_shared_libs_create_does_not_warn_about_missing_setuptools(capfd: pytest.CaptureFixture[str]) -> None:
    shared_libs.SHARED_LIBS.create(verbose=False, pip_args=[])
    assert "Skipping setuptools" not in capfd.readouterr().err


@pytest.mark.skipif(sys.version_info < (3, 12), reason="venvs bundle setuptools before Python 3.12")
@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_shared_libs_create_skips_setuptools_uninstall_when_absent(mocker: MockerFixture) -> None:
    spy: Final[MockType] = mocker.patch("pipx.shared_libs.run_subprocess", autospec=True, side_effect=run_subprocess)

    shared_libs.SHARED_LIBS.create(pip_args=[], verbose=False)

    assert [call.args[0] for call in spy.call_args_list if "uninstall" in call.args[0]] == []


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_shared_libs_create_without_bundled_pip_wheel(mocker: MockerFixture) -> None:
    def hide_bundled_pip(
        cmd: Sequence[str | Path],
        *,
        log_cmd_str: str | None = None,
        log_stdout: bool = True,
        log_stderr: bool = True,
        run_dir: str | None = None,
        env_overrides: dict[str, str | None] | None = None,
        managed_venv_write: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        process: Final[subprocess.CompletedProcess[str]] = run_subprocess(
            cmd,
            log_cmd_str=log_cmd_str,
            log_stdout=log_stdout,
            log_stderr=log_stderr,
            run_dir=run_dir,
            env_overrides=env_overrides,
            managed_venv_write=managed_venv_write,
        )
        if "--without-pip" in cmd:
            process.stdout = ""
        return process

    mocker.patch("pipx.shared_libs.run_subprocess", autospec=True, side_effect=hide_bundled_pip)

    shared_libs.SHARED_LIBS.create(pip_args=[], verbose=False)

    assert shared_libs.SHARED_LIBS.is_valid


@pytest.mark.parametrize("has_wheel", [pytest.param(True, id="wheel"), pytest.param(False, id="ensurepip-only")])
@pytest.mark.parametrize(
    ("version", "kept"),
    [pytest.param("26.1.2", False, id="below-floor"), pytest.param("26.2.2", True, id="at-floor")],
)
@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_install_recovers_after_first_shared_pip_download_fails(
    version: str, package_cache_dir: Path, mocker: MockerFixture, *, kept: bool, has_wheel: bool
) -> None:
    bundled: Final[Path] = next(package_cache_dir.glob(f"pip-{version}-*.whl"))

    def bundle_pip(
        cmd: Sequence[str | Path],
        *,
        log_cmd_str: str | None = None,
        log_stdout: bool = True,
        log_stderr: bool = True,
        run_dir: str | None = None,
        env_overrides: dict[str, str | None] | None = None,
        managed_venv_write: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        if "ensurepip" in cmd:
            if "--version" in cmd:
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=f"pip {version}\n", stderr="")
            cmd = [cmd[0], "-m", "pip", "install", "--no-index", bundled]
            env_overrides = {"PYTHONPATH": str(bundled)}
        process: Final[subprocess.CompletedProcess[str]] = run_subprocess(
            cmd,
            log_cmd_str=log_cmd_str,
            log_stdout=log_stdout,
            log_stderr=log_stderr,
            run_dir=run_dir,
            env_overrides=env_overrides,
            managed_venv_write=managed_venv_write,
        )
        if "--without-pip" in cmd:
            process.stdout = str(bundled) if has_wheel else ""
        return process

    mocker.patch("pipx.shared_libs.run_subprocess", autospec=True, side_effect=bundle_pip)
    command: Final[list[str]] = ["install", "--backend", "pip", "pycowsay"]

    assert run_pipx_cli([*command, "--pip-args=--no-index"]) == 1
    assert shared_libs.SHARED_LIBS.is_valid is kept
    assert not run_pipx_cli(command)


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_shared_libs_create_preserves_pip_args() -> None:
    pip_args: Final[list[str]] = ["--disable-pip-version-check"]
    shared_libs.SHARED_LIBS.create(pip_args=pip_args, verbose=False)
    assert (pip_args, shared_libs.SHARED_LIBS.is_valid) == (["--disable-pip-version-check"], True)


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_shared_libs_create_without_index_when_auto_upgrade_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DISABLE_SHARED_LIBS_AUTO_UPGRADE, "1")

    shared_libs.SHARED_LIBS.create(pip_args=["--no-index"], verbose=False)

    assert shared_libs.SHARED_LIBS.is_valid


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_global_install_creates_shared_libs_in_global_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_GLOBAL_SHARED_LIBS", None)

    assert not run_pipx_cli(["install", "--global", "pycowsay"])

    assert (shared_libs.SHARED_LIBS.root, shared_libs.SHARED_LIBS.is_valid) == (
        (tmp_path / "global" / "pipxhome" / "shared").resolve(),
        True,
    )


@pytest.fixture
# The dependency creates a fresh shared-library environment first.
def shared_pip_layout(pipx_ultra_temp_env: None) -> dict[str, Path]:  # ruff:ignore[unused-function-parameter]
    # empty files stand in for pip, sparing a pip install per test
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", shared_libs.SHARED_LIBS.root], check=True)
    shared_libs.SHARED_LIBS.pip_path.touch()
    pip_main: Final[Path] = shared_libs.SHARED_LIBS.site_packages[0] / "pip" / "_internal" / "cli" / "main.py"
    pip_main.parent.mkdir(parents=True)
    pip_main.touch()
    return {
        "python": shared_libs.SHARED_LIBS.python_path,
        "pip-script": shared_libs.SHARED_LIBS.pip_path,
        "pip-module": pip_main,
    }


@pytest.mark.usefixtures("shared_pip_layout")
def test_shared_libs_validity_accepts_complete_layout() -> None:
    assert shared_libs.SHARED_LIBS.is_valid


@pytest.mark.usefixtures("shared_pip_layout")
def test_shared_libs_needs_repair_when_site_packages_cannot_be_found(mocker: MockerFixture) -> None:
    mocker.patch.object(
        type(shared_libs.SHARED_LIBS),
        "site_packages",
        new_callable=mocker.PropertyMock,
        side_effect=PipxError("No site-packages"),
    )

    assert (shared_libs.SHARED_LIBS.is_valid, shared_libs.SHARED_LIBS.needs_upgrade) == (False, True)


@pytest.mark.parametrize(
    ("version", "valid"),
    [
        pytest.param("3.9.25", False, id="too-old"),
        pytest.param("3.10.0", True, id="minimum"),
        pytest.param("3.15.0", True, id="current"),
        pytest.param("unknown", True, id="unrecognized"),
        pytest.param("", True, id="missing"),
    ],
)
@pytest.mark.usefixtures("shared_pip_layout")
def test_shared_libs_checks_python_compatibility(version: str, *, valid: bool) -> None:
    (shared_libs.SHARED_LIBS.root / "pyvenv.cfg").write_text(f"version = {version}\n" * bool(version), encoding="utf-8")

    assert shared_libs.SHARED_LIBS.is_valid is valid


@pytest.fixture
def legacy_shared_pip(
    pipx_ultra_temp_env: None,  # ruff:ignore[unused-function-parameter]  # activate isolated paths before venv creation
) -> Path:
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", shared_libs.SHARED_LIBS.root], check=True)
    site_packages: Final[Path] = get_site_packages(shared_libs.SHARED_LIBS.python_path)[0]
    if not WINDOWS:
        legacy_site_packages: Final[Path] = shared_libs.SHARED_LIBS.root / "lib" / "python3.9" / "site-packages"
        legacy_site_packages.parent.mkdir()
        site_packages.rename(legacy_site_packages)
        site_packages.parent.rmdir()
    (pip_main := shared_libs.SHARED_LIBS.site_packages[0] / "pip" / "_internal" / "cli" / "main.py").parent.mkdir(
        parents=True
    )
    pip_main.touch()
    shared_libs.SHARED_LIBS.pip_path.touch()
    (shared_libs.SHARED_LIBS.root / "pyvenv.cfg").write_text("version = 3.9.25\n", encoding="utf-8")
    return shared_libs.SHARED_LIBS.site_packages[0]


def test_upgrade_shared_rebuilds_old_python_and_refreshes_existing_app(
    legacy_shared_pip: Path, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    app: Final[Path] = tmp_path / "app"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", app], check=True)
    venv: Final[Venv] = Venv(app)
    shared_pth: Final[Path] = venv.site_packages[0] / PIPX_SHARED_PTH
    shared_pth.write_text(f"{legacy_shared_pip}\n", encoding="utf-8")

    assert run_pipx_cli(["upgrade-shared"]) == 0
    capfd.readouterr()
    assert venv.run_pip_get_exit_code(["--version"]) == 0

    assert (
        shared_libs.SHARED_LIBS.site_packages,
        shared_pth.read_text(encoding="utf-8"),
        "pip 26." in capfd.readouterr().out,
    ) == (
        get_site_packages(shared_libs.SHARED_LIBS.python_path),
        "".join(f"{path}\n" for path in get_site_packages(shared_libs.SHARED_LIBS.python_path)),
        True,
    )


@pytest.mark.usefixtures("legacy_shared_pip")
def test_shared_libs_refuses_incompatible_default_before_clearing(mocker: MockerFixture) -> None:
    mocker.patch(
        "pipx.requires_python.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="3.9.25\n", stderr=""),
    )
    (sentinel := shared_libs.SHARED_LIBS.root / "sentinel").touch()

    with pytest.raises(PipxError, match=r"Shared pip requires Python 3\.10 or newer"):
        shared_libs.SHARED_LIBS.create(pip_args=[], verbose=False)

    assert sentinel.is_file()


@pytest.mark.parametrize(
    "removed",
    [
        pytest.param("python", id="python-missing"),
        pytest.param("pip-script", id="pip-script-missing"),
        pytest.param("pip-module", id="pip-module-missing"),
    ],
)
def test_shared_libs_validity_checks_files(shared_pip_layout: dict[str, Path], removed: str) -> None:
    shared_pip_layout[removed].unlink()

    assert not shared_libs.SHARED_LIBS.is_valid


def test_shared_libs_validity_check_is_cached(shared_pip_layout: dict[str, Path]) -> None:
    assert shared_libs.SHARED_LIBS.is_valid
    shared_pip_layout["pip-module"].unlink()

    assert shared_libs.SHARED_LIBS.is_valid


@pytest.mark.parametrize(
    ("version", "needs_upgrade"),
    [
        pytest.param("26.2.1", True, id="below-floor"),
        pytest.param("26.2.2", False, id="at-floor"),
    ],
)
@pytest.mark.usefixtures("shared_pip_layout")
def test_fresh_shared_pip_needs_upgrade_below_floor(version: str, *, needs_upgrade: bool) -> None:
    (dist_info := shared_libs.SHARED_LIBS.site_packages[0] / f"pip-{version}.dist-info").mkdir()
    (dist_info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: pip\nVersion: {version}\n", encoding="utf-8")

    assert shared_libs.SHARED_LIBS.needs_upgrade is needs_upgrade


def test_install_rebuilds_shared_libs_missing_pip_before_running_pip(
    shared_pip_layout: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    shared_pip_layout["pip-module"].unlink()

    return_code: Final[int] = run_pipx_cli(["install", "--backend", "pip", "pycowsay"])

    assert (return_code, "does not import" in caplog.text) == (0, False)


def _truncate_pip_main() -> None:
    (shared_libs.SHARED_LIBS.site_packages[0] / "pip" / "_internal" / "cli" / "main.py").write_text("")


def _remove_shared_libs() -> None:
    shutil.rmtree(shared_libs.SHARED_LIBS.root)


@pytest.mark.parametrize(
    "break_shared_libs",
    [pytest.param(_truncate_pip_main, id="truncated-pip-module"), pytest.param(_remove_shared_libs, id="removed")],
)
@pytest.mark.usefixtures("shared_pip_layout")
def test_install_rebuilds_shared_libs_broken_after_validation(break_shared_libs: Callable[[], None]) -> None:
    assert shared_libs.SHARED_LIBS.is_valid
    break_shared_libs()

    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_install_failure_with_working_pip_keeps_shared_libs() -> None:
    shared_libs.SHARED_LIBS.create(pip_args=[], verbose=False)
    (sentinel := shared_libs.SHARED_LIBS.root / "sentinel").touch()

    return_code: Final[int] = run_pipx_cli(["install", "--backend", "pip", "pipx-package-does-not-exist"])

    assert (return_code, sentinel.exists()) == (1, True)


def test_shared_libs_upgrade_enforces_pip_floor(upgrade_subprocess: MockType) -> None:
    shared_libs.SHARED_LIBS.upgrade(pip_args=["pip==20"], verbose=True, raises=True)

    install_command: Final[list[str]] = upgrade_subprocess.call_args.args[0]
    assert (upgrade_subprocess.call_count, "pip==20" in install_command, "pip >= 26.2.2" in install_command) == (
        1,
        True,
        True,
    )


@pytest.mark.parametrize("action", [pytest.param("create", id="reuse"), pytest.param("upgrade", id="upgrade")])
def test_shared_libs_will_not_use_an_outdated_pip_to_repair_itself(action: str, upgrade_subprocess: MockType) -> None:
    (metadata := shared_libs.SHARED_LIBS.site_packages[0] / "pip-24.0.dist-info").mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: pip\nVersion: 24.0\n", encoding="utf-8")

    with pytest.raises(PipxError) as error:
        getattr(shared_libs.SHARED_LIBS, action)(pip_args=[], verbose=False)

    assert "must be at least version 26.2.2." in error.value.raw_message
    assert [call.args[0][1:] for call in upgrade_subprocess.call_args_list] == [
        ["-c", "from pip._internal.cli.main import main"],
        ["-I", "-m", "ensurepip", "--version"],
    ]


@pytest.mark.parametrize(
    ("command", "attempts"),
    [
        pytest.param(["runpip", "pycowsay", "list"], 0, id="runpip"),
        pytest.param(["upgrade-all", "--skip-maintenance"], 0, id="maintenance-disabled"),
        pytest.param(["upgrade-all"], 1, id="repair-incomplete"),
    ],
)
@pytest.mark.usefixtures("app_with_outdated_shared_pip")
def test_shared_pip_floor_error_reports_version_and_bundled_repair(
    command: list[str],
    attempts: int,
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
    shared_python_command: str,
) -> None:
    runner = mocker.patch(
        "pipx.shared_libs.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="pip 27.0\n", stderr=""),
    )
    capsys.readouterr()

    assert run_pipx_cli(command) == 1

    commands = [call.args[0][1:] for call in runner.call_args_list]
    assert commands.count(["-m", "ensurepip", "--upgrade", "--default-pip"]) == attempts
    assert (
        f"Shared pip at {shared_libs.SHARED_LIBS.root} is version 24.0 and must be at least version 26.2.2. "
        "Install an updated pip from a trusted local wheel, or select the uv backend. "
        f"To repair it with the bundled pip, run: {shared_python_command} -I -m ensurepip --upgrade --default-pip"
    ) in " ".join(capsys.readouterr().err.split())


@pytest.fixture
def shared_python_command(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("COLUMNS", "1000")
    python = str(shared_libs.SHARED_LIBS.python_path)
    if WINDOWS:
        escaped = python.replace("'", "''")
        return f"& '{escaped}'"
    return shlex.quote(python)


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_upgrade_all_repairs_shared_pip_from_recorded_wheels(
    tmp_path: Path, package_cache_dir: Path, fake_process: FakeProcess
) -> None:
    fake_process.allow_unregistered(True)
    shutil.copy(next(package_cache_dir.glob("pycowsay-*.whl")), tmp_path)
    shutil.copy(next(package_cache_dir.glob("pip-26.2.2-*.whl")), tmp_path)
    args = f"--pip-args=--no-index --find-links='{tmp_path}'"
    assert not run_pipx_cli(["install", "--backend", "pip", args, "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", "colorama"])
    old_pip = next(package_cache_dir.glob("pip-26.1.2-*.whl"))
    subprocess.run([shared_libs.SHARED_LIBS.python_path, "-m", "pip", "install", "--no-index", old_pip], check=True)

    fake_process.register(
        [str(shared_libs.SHARED_LIBS.python_path), "-I", "-m", "ensurepip", "--version"], stdout="pip 26.1.2\n"
    )
    assert not run_pipx_cli(["upgrade-all", "--include-injected"])

    assert [path.name for path in shared_libs.SHARED_LIBS.site_packages[0].glob("pip-*.dist-info")] == [
        "pip-26.2.2.dist-info"
    ]


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_upgrade_all_reports_shared_pip_floor_error_once(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay", "--suffix=_b"])
    assert not run_pipx_cli(["inject", "pycowsay", "colorama"])
    app = PipxMetadata(paths.CTX.venvs / "pycowsay")
    app.injected_packages["colorama"] = replace(app.injected_packages["colorama"], package_or_url=None)
    app.write()
    (metadata := shared_libs.SHARED_LIBS.site_packages[0] / "pip-24.0.dist-info").mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: pip\nVersion: 24.0\n", encoding="utf-8")
    probe = mocker.patch(
        "pipx.shared_libs.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="pip 25.1.1\n", stderr=""),
    )
    capsys.readouterr()

    assert run_pipx_cli(["upgrade-all", "--include-injected", "--quiet"]) == 1

    stderr: Final[str] = capsys.readouterr().err
    assert (stderr.count("Shared pip at"), "24.0" in stderr, "colorama has corrupt" in stderr) == (1, True, True)
    assert [call.args[0][1:] for call in probe.call_args_list] == [["-I", "-m", "ensurepip", "--version"]]


@pytest.mark.usefixtures("app_with_outdated_shared_pip")
def test_upgrade_all_keeps_pip_repair_output(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str], package_cache_dir: Path
) -> None:
    mocker.patch(
        "pipx.shared_libs.run_subprocess",
        autospec=True,
        side_effect=[
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
            subprocess.CompletedProcess(args=["pip", "install"], returncode=1, stdout="", stderr="broken wheel"),
        ],
    )
    capsys.readouterr()

    args = f"--pip-args=--no-index --find-links='{package_cache_dir}'"
    assert run_pipx_cli(["upgrade-all", "--output", "json", args]) == 1

    assert json.loads(capsys.readouterr().out)["errors"][0]["message"].splitlines()[-1] == "broken wheel"


@pytest.fixture
def app_with_outdated_shared_pip(
    pipx_ultra_temp_env: None,  # ruff:ignore[unused-function-parameter]  # install in a fresh shared environment
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    (metadata := shared_libs.SHARED_LIBS.site_packages[0] / "pip-24.0.dist-info").mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: pip\nVersion: 24.0\n", encoding="utf-8")


@pytest.fixture(params=[pytest.param(False, id="missing-launcher"), pytest.param(True, id="new-root")])
def unavailable_shared_pip(
    request: pytest.FixtureRequest,
    app_with_outdated_shared_pip: None,  # ruff:ignore[unused-function-parameter]  # initialize the app first
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if request.param:
        monkeypatch.setattr(paths, "OVERRIDE_PIPX_SHARED_LIBS", shared_libs.SHARED_LIBS.root.with_name("new-shared"))
    else:
        shared_libs.SHARED_LIBS.pip_path.unlink()
        mocker.patch.object(
            type(shared_libs.SHARED_LIBS), "is_valid", new_callable=mocker.PropertyMock, return_value=False
        )


@pytest.mark.usefixtures("unavailable_shared_pip")
def test_runpip_checks_the_recorded_shared_pip_if_the_configured_one_is_unavailable(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    installer: Final[MockType] = mocker.patch.object(PipBackend, "run_raw_pip", autospec=True)
    capsys.readouterr()

    assert run_pipx_cli(["runpip", "pycowsay", "list"]) == 1

    assert "must be at least version 26.2.2." in " ".join(capsys.readouterr().err.split())
    installer.assert_not_called()


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("app_with_outdated_shared_pip")
def test_reinstall_can_switch_to_uv_with_outdated_shared_pip(mocker: MockerFixture) -> None:
    upgrade: Final[MockType] = mocker.patch.object(
        type(shared_libs.SHARED_LIBS), "upgrade", autospec=True, side_effect=PipxError("cannot repair shared pip")
    )

    assert not run_pipx_cli(["reinstall", "--backend", "uv", "pycowsay"])

    assert Venv(paths.CTX.venvs / "pycowsay").backend_name == "uv"
    upgrade.assert_not_called()


@pytest.fixture
# The dependency creates a fresh shared-library environment first.
def upgrade_subprocess(pipx_ultra_temp_env: None, mocker: MockerFixture) -> MockType:  # ruff:ignore[unused-function-parameter]
    shared_libs.SHARED_LIBS.create(verbose=True, pip_args=[])
    shared_libs.SHARED_LIBS.has_been_updated_this_run = False
    return mocker.patch(
        "pipx.shared_libs.run_subprocess",
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        autospec=True,
    )


def test_shared_libs_upgrade_runs_pip_in_shared_root(upgrade_subprocess: MockType) -> None:
    shared_libs.SHARED_LIBS.upgrade(pip_args=["--find-links", "wheels"], verbose=True, raises=True)

    assert upgrade_subprocess.call_args.kwargs["run_dir"] == str(shared_libs.SHARED_LIBS.root)


def test_shared_libs_upgrade_resolves_relative_cert_against_cwd(
    upgrade_subprocess: MockType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    shared_libs.SHARED_LIBS.upgrade(pip_args=["--cert=ca.pem"], verbose=True, raises=True)

    assert f"--cert={(tmp_path / 'ca.pem').resolve()}" in upgrade_subprocess.call_args.args[0]


@pytest.mark.usefixtures("shared_pip_layout")
def test_shared_libs_upgrade_serializes_concurrent_calls(mocker: MockerFixture) -> None:
    (metadata := shared_libs.SHARED_LIBS.site_packages[0] / "pip-26.2.2.dist-info").mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: pip\nVersion: 26.2.2\n", encoding="utf-8")
    first_started: Final[Event] = Event()
    release_first: Final[Event] = Event()
    second_started: Final[Event] = Event()

    def run_upgrade(
        _command: Sequence[str | Path], **_kwargs: dict[str, str | None] | None
    ) -> subprocess.CompletedProcess[str]:
        if first_started.is_set():
            second_started.set()
        else:
            first_started.set()
            if not release_first.wait(5):
                msg = "concurrent shared library test did not release the first upgrade"
                raise TimeoutError(msg)
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    mocker.patch("pipx.shared_libs.run_subprocess", autospec=True, side_effect=run_upgrade)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_upgrade: Final[Future[None]] = executor.submit(
            shared_libs.SHARED_LIBS.upgrade, pip_args=[], verbose=True, raises=True
        )
        assert first_started.wait(5)
        second_upgrade: Final[Future[None]] = executor.submit(
            shared_libs.SHARED_LIBS.upgrade, pip_args=[], verbose=True, raises=True
        )
        try:
            assert not second_started.wait(0.5)
        finally:
            release_first.set()
        first_upgrade.result(timeout=5)
        second_upgrade.result(timeout=5)


@pytest.mark.parametrize(
    ("env_value", "expected_calls"),
    [
        pytest.param("1", 0, id="disabled"),
        pytest.param("0", 1, id="enabled"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_disable_shared_libs_auto_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, env_value: str, expected_calls: int
) -> None:
    (site_packages := tmp_path / "venv" / "lib" / "python" / "site-packages").mkdir(parents=True)
    (site_packages / PIPX_SHARED_PTH).write_text("")
    venv: Final[Venv] = Venv(tmp_path / "venv")
    monkeypatch.setenv(DISABLE_SHARED_LIBS_AUTO_UPGRADE, env_value)
    monkeypatch.setattr(type(shared_libs.SHARED_LIBS), "is_valid", property(lambda _self: True))
    monkeypatch.setattr(type(shared_libs.SHARED_LIBS), "needs_upgrade", property(lambda _self: True))
    upgrade: Final[MockType] = mocker.patch.object(shared_libs.SHARED_LIBS, "upgrade", autospec=True)

    venv.check_upgrade_shared_libs(verbose=True, pip_args=[])

    assert upgrade.call_count == expected_calls


# rebuilds the shared libraries and reinstalls two venvs: just over 10 s on a free-threaded 2-core CI runner
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_reinstall_all_rebuilds_broken_shared_pip_once(caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay", "--suffix=_a"])
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay", "--suffix=_b"])
    _truncate_pip_main()
    caplog.clear()

    exit_code: Final[int] = run_pipx_cli(["reinstall-all"])

    assert (exit_code, caplog.text.count("does not import")) == (0, 1)


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_runpip_skips_rebuild_when_another_process_repaired_shared_pip(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    pip_main: Final[Path] = shared_libs.SHARED_LIBS.site_packages[0] / "pip" / "_internal" / "cli" / "main.py"
    source: Final[str] = pip_main.read_text()
    pip_main.write_text("")
    acquire = FileLock.acquire

    def repaired_while_waiting(lock: FileLock) -> AcquireReturnProxy:
        if lock.lock_file.endswith(f"{shared_libs.SHARED_LIBS.root.name}.lock"):
            pip_main.write_text(source)
        return acquire(lock)

    mocker.patch.object(FileLock, "acquire", autospec=True, side_effect=repaired_while_waiting)
    caplog.clear()

    exit_code: Final[int] = run_pipx_cli(["runpip", "pycowsay", "list"])

    assert (exit_code, "does not import" in caplog.text) == (0, False)


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_install_cooldown_applies_to_new_shared_pip(package_cache_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    # pip filters an index by its upload-time metadata, which the test index lacks; local files pass the filter
    pip_args: Final[str] = f"--no-index --find-links={package_cache_dir}"

    assert not run_pipx_cli(["install", "--backend", "pip", "--cooldown", "7", f"--pip-args={pip_args}", "pycowsay"])

    assert [
        message.partition(" -m pip ")[2]
        for record in caplog.records
        if (message := record.getMessage()).startswith(f"running {shared_libs.SHARED_LIBS.python_path} -m pip")
        and " install " in message
    ] == [
        f"--no-input --disable-pip-version-check install --upgrade {pip_args} --force-reinstall -q pip == 26.2.2",
        f"--no-input --disable-pip-version-check install --upgrade {pip_args} --uploaded-prior-to P7D -q pip >= 26.2.2",
    ]


@pytest.mark.parametrize(
    ("cooldown_days", "pip_args", "expected_args"),
    [
        pytest.param(7, [], ["--uploaded-prior-to", "P7D"], id="pipx-cooldown"),
        pytest.param(7, ["--uploaded-prior-to=P30D"], ["--uploaded-prior-to", "P7D"], id="app-cutoff"),
        pytest.param(
            None,
            ["--force-reinstall", "--uploaded-prior-to=P30D"],
            ["--force-reinstall", "--uploaded-prior-to=P30D"],
            id="explicit-shared-cutoff",
        ),
    ],
)
def test_shared_libs_upgrade_under_cooldown_filters_by_upload_time(
    upgrade_subprocess: MockType, cooldown_days: int | None, pip_args: list[str], expected_args: list[str]
) -> None:
    with shared_pip_cooldown(cooldown_days):
        shared_libs.SHARED_LIBS.upgrade(pip_args=pip_args, verbose=True, raises=True)

    assert [call.args[0][5:] for call in upgrade_subprocess.call_args_list] == [
        ["install", "--upgrade", *expected_args, "pip >= 26.2.2"]
    ]


def test_shared_bootstrap_with_capable_bundled_pip_keeps_the_explicit_cutoff(mocker: MockerFixture) -> None:
    installer: Final[MockType] = mocker.patch.object(type(shared_libs.SHARED_LIBS), "_run_pip_install", autospec=True)
    args: Final[list[str]] = ["--force-reinstall", "--uploaded-prior-to=P30D"]
    bundled: Final[str] = "pip-26.1-py3-none-any.whl"

    shared_libs.SHARED_LIBS._install_pip(  # ruff:ignore[private-member-access]  # pass a specific bundled wheel
        pip_args=args, verbose=True, raises=True, pythonpath=bundled
    )

    installer.assert_called_once_with(
        shared_libs.SHARED_LIBS, args, "pip >= 26.2.2", verbose=True, raises=True, pythonpath=bundled
    )


def test_parallel_outdated_checks_keep_shared_pip_cooldown(
    upgrade_subprocess: MockType, tmp_path: Path, mocker: MockerFixture
) -> None:
    def upgrade_before_check(_container: VenvContainer, _path: Path) -> AbstractContextManager[None]:
        shared_libs.SHARED_LIBS.upgrade(pip_args=[], verbose=True, raises=True)
        return nullcontext()

    mocker.patch.object(VenvContainer, "venv_lock", autospec=True, side_effect=upgrade_before_check)
    with shared_pip_cooldown(7):
        inspect_outdated(
            VenvContainer(tmp_path), OutdatedOptions(include_injected=False), venv_dirs=[tmp_path / "a", tmp_path / "b"]
        )

    assert [call.args[0][5:] for call in upgrade_subprocess.call_args_list] == [
        ["install", "--upgrade", "--uploaded-prior-to", "P7D", "pip >= 26.2.2"]
    ]


@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param(["--editable", "--pre"], ["install", "--upgrade", "pip >= 26.2.2"], id="long-separated"),
        pytest.param(["-qe", "--pre"], ["install", "--upgrade", "-q", "pip >= 26.2.2"], id="short-clustered"),
        pytest.param(
            ["--edit", "--pre", "--pre"],
            ["install", "--upgrade", "--pre", "pip >= 26.2.2"],
            id="abbreviated",
        ),
    ],
)
def test_shared_libs_upgrade_drops_editable_with_value(
    upgrade_subprocess: MockType, pip_args: list[str], expected: list[str]
) -> None:
    shared_libs.SHARED_LIBS.upgrade(pip_args=pip_args, verbose=True, raises=True)

    assert [call.args[0][5:] for call in upgrade_subprocess.call_args_list] == [expected]


def test_shared_libs_upgrade_under_cooldown_drops_bare_editable(upgrade_subprocess: MockType) -> None:
    with shared_pip_cooldown(7):
        shared_libs.SHARED_LIBS.upgrade(pip_args=["--editable"], verbose=True, raises=True)

    assert [call.args[0][5:] for call in upgrade_subprocess.call_args_list] == [
        ["install", "--upgrade", "--uploaded-prior-to", "P7D", "pip >= 26.2.2"]
    ]


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_shared_libs_create_under_cooldown_keeps_floor_when_index_lacks_upload_times() -> None:
    with shared_pip_cooldown(7):
        shared_libs.SHARED_LIBS.create(pip_args=[], verbose=False)

    assert sorted(path.name for path in shared_libs.SHARED_LIBS.site_packages[0].glob("pip-*.dist-info")) == [
        "pip-26.2.2.dist-info"
    ]
