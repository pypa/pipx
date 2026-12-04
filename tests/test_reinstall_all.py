from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NoReturn

import pytest

from harness import (
    PIPX_METADATA_LEGACY_VERSIONS,
    SKIP_IF_WINDOWS,
    hold_first_venv_until_others_start,
    mock_legacy_venv,
    run_pipx_cli,
)
from package_info import PKG
from pipx import constants, shared_libs
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PipxMetadata
from pipx.shared_libs import SHARED_LIBS_MAX_AGE_SEC
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable])


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_keeps_injected_pin() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])
    assert not run_pipx_cli(["pin", "pycowsay", "--injected-only"])

    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable])

    assert PipxMetadata(CTX.venvs / "pycowsay").injected_packages["black"].pinned


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_none(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["reinstall-all"])

    assert "No packages reinstalled after running 'pipx reinstall-all'" in capsys.readouterr().out


@pytest.mark.parametrize("metadata_version", PIPX_METADATA_LEGACY_VERSIONS)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_legacy_venv(metadata_version: str | None) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mock_legacy_venv("pycowsay", metadata_version=metadata_version)

    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable])


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_suffix() -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_x"])

    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable])


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_suffix_legacy_venv() -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_x"])
    mock_legacy_venv("pycowsay_x", metadata_version="0.1")

    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable])


@pytest.mark.parametrize(
    ("age_sec", "refreshed"),
    [
        pytest.param(dt.timedelta(days=1).total_seconds(), False, id="recent"),
        pytest.param(SHARED_LIBS_MAX_AGE_SEC + 60, True, id="stale"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_refreshes_shared_pip_only_when_stale(
    age_shared_pip: Callable[[float], float], age_sec: float, refreshed: bool
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    last_upgrade: Final[float] = age_shared_pip(age_sec)

    assert not run_pipx_cli(["reinstall-all"])

    assert (shared_libs.SHARED_LIBS.pip_path.stat().st_mtime != last_upgrade) is refreshed


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_restores_package_after_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    metadata_before: Final[str] = (venv_dir / PIPX_INFO_FILENAME).read_text()

    def interrupting_install(replacement_venv_dir: Path, *args: object, **kwargs: object) -> NoReturn:
        del args, kwargs
        assert not venv_dir.exists()
        replacement_venv_dir.mkdir()
        (replacement_venv_dir / "partial-install").write_text("new")
        raise KeyboardInterrupt

    monkeypatch.setattr(importlib.import_module("pipx.commands.reinstall"), "install", interrupting_install)

    assert run_pipx_cli(["reinstall-all", "--python", sys.executable])

    assert (
        "Interrupted; restored pycowsay." in capsys.readouterr().err,
        (venv_dir / PIPX_INFO_FILENAME).read_text(),
        (venv_dir / "partial-install").exists(),
        any(path.name.endswith("-pipx-reinstall") for path in CTX.venvs.iterdir()),
    ) == (True, metadata_before, False, False)


_TEST_REINSTALL_ALL_PRINTS_PROGRESS_IN_VENV_ORDER_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^installing ([\w-]+)", re.MULTILINE
)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_prints_progress_in_venv_order(
    capsys: pytest.CaptureFixture[str],
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None],
    venv_names: list[str],
) -> None:
    hold_first_venv_until_others_start(before_venv_subprocess, venv_names)

    assert not run_pipx_cli(["reinstall-all"])

    assert _TEST_REINSTALL_ALL_PRINTS_PROGRESS_IN_VENV_ORDER_PATTERN.findall(capsys.readouterr().err) == venv_names


@pytest.fixture
def venv_names(capsys: pytest.CaptureFixture[str]) -> list[str]:
    for spec in ("pycowsay", PKG["pbr"]["spec"], PKG["black"]["spec"]):
        assert not run_pipx_cli(["install", spec])
    capsys.readouterr()
    return [venv_dir.name for venv_dir in CTX.venvs.iterdir() if venv_dir.is_dir()]


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_reinstalls_the_rest_after_a_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], venv_names: list[str]
) -> None:
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / venv_names[0])
    metadata.main_package = replace(metadata.main_package, package_or_url=str(tmp_path / "missing"))
    metadata.write()

    exit_code: Final[int] = run_pipx_cli(["reinstall-all", "--output", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (
        exit_code,
        [environment["environment"] for environment in result["data"]["environments"]],
        [error["environment"] for error in result["errors"]],
    ) == (1, venv_names[1:], venv_names[:1])


@pytest.mark.usefixtures("pipx_temp_env", "venv_names")
def test_reinstall_all_refreshes_stale_shared_pip_once(
    capsys: pytest.CaptureFixture[str], age_shared_pip: Callable[[float], float]
) -> None:
    age_shared_pip(SHARED_LIBS_MAX_AGE_SEC + 60)

    assert not run_pipx_cli(["reinstall-all"])

    assert capsys.readouterr().err.count("upgrading shared libraries") == 1


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_restores_interrupted_venv_among_several(
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None], venv_names: list[str]
) -> None:
    interrupted: Final[Path] = CTX.venvs / venv_names[0]
    metadata_before: Final[str] = (interrupted / PIPX_INFO_FILENAME).read_text()
    before_venv_subprocess(interrupted, _interrupt)

    assert (run_pipx_cli(["reinstall-all"]), (interrupted / PIPX_INFO_FILENAME).read_text()) == (1, metadata_before)


def _interrupt() -> NoReturn:
    raise KeyboardInterrupt


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_reports_interrupted_venv_without_traceback(
    capsys: pytest.CaptureFixture[str],
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None],
    venv_names: list[str],
) -> None:
    before_venv_subprocess(CTX.venvs / venv_names[0], _interrupt)

    run_pipx_cli(["reinstall-all"])

    err: Final[str] = capsys.readouterr().err
    assert (f"Interrupted; restored {venv_names[0]}." in err, "Traceback" in err) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_retries_venv_briefly_held_open(mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    rename = Path.rename
    held: Final[list[Path]] = [CTX.venvs / "pycowsay"]

    def rename_once_released(source: Path, target: Path) -> Path:
        if source in held:
            held.remove(source)
            raise PermissionError(source)
        return rename(source, target)

    mocker.patch.object(Path, "rename", autospec=True, side_effect=rename_once_released)

    assert not run_pipx_cli(["reinstall-all"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_keeps_shared_man_page_with_its_owner(
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None],
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_x"])

    def slow_owner() -> None:
        # Let the suffixed environment finish before the owner.
        time.sleep(0.5)  # simplint: ignore[sleep-in-test]  # race ordering

    before_venv_subprocess(owner := CTX.venvs / "pycowsay", slow_owner)

    assert not run_pipx_cli(["reinstall-all"])

    assert (CTX.man_dir / "man6" / "pycowsay.6").resolve().is_relative_to(owner)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(PipxError("rebuild failed"), id="pipx-error"),
        pytest.param(OSError("disk full"), id="unexpected"),
        pytest.param(KeyboardInterrupt(), id="interrupt"),
    ],
)
def test_reinstall_all_failed_rebuild_gets_back_shared_man_page(
    shared_man_page_venvs: tuple[Path, Path],
    fail_owner_rebuild_after_takeover: Callable[[Callable[[], None], BaseException], None],
    failure: BaseException,
) -> None:
    fail_owner_rebuild_after_takeover(lambda: None, failure)

    with suppress(OSError):
        run_pipx_cli(["reinstall-all"])

    assert (CTX.man_dir / "man6" / "pycowsay.6").resolve().is_relative_to(shared_man_page_venvs[1])


@pytest.fixture
def shared_man_page_venvs(pipx_temp_env: None) -> tuple[Path, Path]:  # ruff:ignore[unused-function-argument]  # it sets the pipx home
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_x"])
    earlier, owner = (venv_dir.resolve() for venv_dir in CTX.venvs.iterdir() if venv_dir.is_dir())
    (CTX.man_dir / "man6" / "pycowsay.6").unlink()
    (CTX.man_dir / "man6" / "pycowsay.6").symlink_to(owner / "share" / "man" / "man6" / "pycowsay.6")
    return earlier, owner


@pytest.fixture
def fail_owner_rebuild_after_takeover(
    shared_man_page_venvs: tuple[Path, Path], mocker: MockerFixture
) -> Callable[[Callable[[], None], BaseException], None]:
    earlier, owner = shared_man_page_venvs
    man_page: Final[Path] = CTX.man_dir / "man6" / "pycowsay.6"
    symlink_to = Path.symlink_to
    check_upgrade_shared_libs = Venv.check_upgrade_shared_libs

    def arm(meanwhile: Callable[[], None], failure: BaseException) -> None:
        taken_over: Final[threading.Event] = threading.Event()

        def link_and_signal(path: Path, target: Path, target_is_directory: bool = False) -> None:
            symlink_to(path, target, target_is_directory)
            if path == man_page and Path(target).resolve().is_relative_to(earlier):
                taken_over.set()

        def fail_once_taken_over(venv: Venv, *, verbose: bool, pip_args: list[str]) -> None:
            # until the rebuild creates the owner's venv again, its man page dangles and the earlier task takes it
            if venv.root.name != owner.name or venv.root.exists():
                check_upgrade_shared_libs(venv, verbose=verbose, pip_args=pip_args)
                return
            assert taken_over.wait(timeout=60)
            meanwhile()
            raise failure

        mocker.patch.object(Path, "symlink_to", autospec=True, side_effect=link_and_signal)
        mocker.patch.object(Venv, "check_upgrade_shared_libs", autospec=True, side_effect=fail_once_taken_over)

    return arm


@SKIP_IF_WINDOWS
def test_reinstall_all_failed_rebuild_keeps_man_page_replaced_elsewhere(
    fail_owner_rebuild_after_takeover: Callable[[Callable[[], None], BaseException], None], tmp_path: Path
) -> None:
    man_page: Final[Path] = CTX.man_dir / "man6" / "pycowsay.6"
    (elsewhere := tmp_path / "pycowsay.6").touch()

    def replace_link() -> None:
        man_page.unlink()
        man_page.symlink_to(elsewhere)

    fail_owner_rebuild_after_takeover(replace_link, PipxError("rebuild failed"))

    assert run_pipx_cli(["reinstall-all"])

    assert man_page.resolve() == elsewhere.resolve()


@SKIP_IF_WINDOWS
def test_reinstall_all_failed_rebuild_keeps_shared_man_page_nobody_took(
    shared_man_page_venvs: tuple[Path, Path], before_venv_subprocess: Callable[[Path, Callable[[], None]], None]
) -> None:
    def fail() -> NoReturn:
        msg = "rebuild failed"
        raise PipxError(msg)

    before_venv_subprocess(shared_man_page_venvs[1] / "bin", fail)

    assert run_pipx_cli(["reinstall-all"])

    assert (CTX.man_dir / "man6" / "pycowsay.6").resolve().is_relative_to(shared_man_page_venvs[1])


@pytest.mark.skipif(constants.WINDOWS, reason="os.kill with SIGINT terminates the process on Windows")
@pytest.mark.usefixtures("pipx_temp_env", "signal_handlers")
def test_reinstall_all_restores_running_venvs_on_sigint_to_pipx_alone(
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None], venv_names: list[str]
) -> None:
    venv_dirs: Final[list[Path]] = [CTX.venvs / name for name in venv_names]
    for venv_dir in venv_dirs:
        (venv_dir / "marker").touch()

    def interrupt() -> None:
        # signals this process only, as kill -INT <pid> does, so the running pip and venv children carry on
        os.kill(os.getpid(), signal.SIGINT)

    def hold() -> None:
        # until pipx has acted on the signal and restored the first venv, or another one could finish first and rightly
        # keep its new venv
        deadline: Final[float] = time.monotonic() + 5
        while not (venv_dirs[0] / "marker").exists() and time.monotonic() < deadline:
            time.sleep(0.01)  # simplint: ignore[sleep-in-test]  # marker poll

    before_venv_subprocess(venv_dirs[0], interrupt)
    for venv_dir in venv_dirs[1:]:
        before_venv_subprocess(venv_dir, hold)

    exit_code: Final[int] = run_pipx_cli(["reinstall-all"])

    assert (exit_code, [(venv_dir / "marker").exists() for venv_dir in venv_dirs]) == (1, [True] * len(venv_dirs))


@pytest.mark.parametrize(
    "guard",
    [
        pytest.param([], id="plain"),
        pytest.param(["pin"], id="pinned"),
        pytest.param(["skip"], id="skipped"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_reinstall_all_refuses_legacy_name_of_another_venv(guard: list[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--pip-args=--no-cache-dir"])
    canonical_venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    legacy_venv_dir: Final[Path] = CTX.venvs / "PyCowsay"
    if legacy_venv_dir.exists():
        pytest.skip("the file system ignores case, so a legacy name cannot sit beside the canonical one")
    shutil.copytree(canonical_venv_dir, legacy_venv_dir, symlinks=True)
    legacy_record: Final[dict[str, Any]] = json.loads((legacy_venv_dir / PIPX_INFO_FILENAME).read_text())
    legacy_record["main_package"]["pip_args"] = []
    (legacy_venv_dir / PIPX_INFO_FILENAME).write_text(json.dumps(legacy_record))
    if "pin" in guard:
        assert not run_pipx_cli(["pin", "pycowsay"])
    skip: Final[list[str]] = ["--skip", "pycowsay"] if "skip" in guard else []

    assert run_pipx_cli(["reinstall-all", "--python", sys.executable, *skip])

    assert json.loads((legacy_venv_dir / PIPX_INFO_FILENAME).read_text()) == legacy_record
    assert PipxMetadata(canonical_venv_dir).main_package.pip_args == ["--no-cache-dir"]
