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
from typing import TYPE_CHECKING, Final, NoReturn

import pytest

from harness import (
    PIPX_METADATA_LEGACY_VERSIONS,
    SKIP_IF_WINDOWS,
    hold_first_venv_until_others_start,
    mock_legacy_venv,
    run_pipx_cli,
    write_wheel,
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
def test_reinstall_all_json_failure_reports_unwrapped_message_then_installer_lines(
    make_project_with_dependency: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project: Final[Path] = make_project_with_dependency("pycowsay==0.0.0.2")
    assert not run_pipx_cli(["install", str(project)])
    pyproject: Final[Path] = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace("pycowsay==0.0.0.2", "no-such-dependency-for-pipx"),
        encoding="utf-8",
    )
    capsys.readouterr()
    monkeypatch.setenv("COLUMNS", "40")

    assert run_pipx_cli(["reinstall-all", "--output", "json"])

    first, _, installer_output = json.loads(capsys.readouterr().out)["errors"][0]["message"].partition("\n")
    assert (first, "no-such-dependency-for-pipx" in installer_output) == (
        f"Error installing empty-project from spec {str(project)!r}.",
        True,
    )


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


@pytest.mark.parametrize("metadata_version", [version for version in PIPX_METADATA_LEGACY_VERSIONS if version])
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
    fail_owner_rebuild_after_peer_checks_link: Callable[[Callable[[], None], BaseException], None],
    failure: BaseException,
) -> None:
    fail_owner_rebuild_after_peer_checks_link(lambda: None, failure)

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
def fail_owner_rebuild_after_peer_checks_link(
    shared_man_page_venvs: tuple[Path, Path], mocker: MockerFixture
) -> Callable[[Callable[[], None], BaseException], None]:
    _, owner = shared_man_page_venvs
    from pipx.commands import common  # ruff:ignore[import-outside-top-level]  # patch only the concurrent publication boundary

    reserves_link = common._backup_preserves_link  # ruff:ignore[private-member-access]  # observe publication while the owner is backed up
    check_upgrade_shared_libs = Venv.check_upgrade_shared_libs

    def arm(meanwhile: Callable[[], None], failure: BaseException) -> None:
        peer_checked_link: Final[threading.Event] = threading.Event()

        def observe_shared_link(venv_dir: Path, target: Path) -> bool:
            reserved: Final[bool] = reserves_link(venv_dir, target)
            if venv_dir == owner and reserved:
                peer_checked_link.set()
            return reserved

        def fail_after_peer_checks_link(venv: Venv, *, verbose: bool, pip_args: list[str]) -> None:
            if venv.root.name != owner.name or venv.root.exists():
                check_upgrade_shared_libs(venv, verbose=verbose, pip_args=pip_args)
                return
            assert peer_checked_link.wait(timeout=60)
            meanwhile()
            raise failure

        mocker.patch.object(common, "_backup_preserves_link", autospec=True, side_effect=observe_shared_link)
        mocker.patch.object(Venv, "check_upgrade_shared_libs", autospec=True, side_effect=fail_after_peer_checks_link)

    return arm


@SKIP_IF_WINDOWS
def test_reinstall_all_failed_rebuild_keeps_man_page_replaced_elsewhere(
    fail_owner_rebuild_after_peer_checks_link: Callable[[Callable[[], None], BaseException], None], tmp_path: Path
) -> None:
    man_page: Final[Path] = CTX.man_dir / "man6" / "pycowsay.6"
    (elsewhere := tmp_path / "pycowsay.6").touch()

    def replace_link() -> None:
        man_page.unlink()
        man_page.symlink_to(elsewhere)

    fail_owner_rebuild_after_peer_checks_link(replace_link, PipxError("rebuild failed"))

    assert run_pipx_cli(["reinstall-all"])

    assert man_page.resolve() == elsewhere.resolve()


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "after_removal", [pytest.param(lambda _: None, id="removed"), pytest.param(Path.touch, id="regular-file")]
)
def test_reinstall_all_failed_rebuild_survives_man_page_changed_after_peer_checks_it(
    fail_owner_rebuild_after_peer_checks_link: Callable[[Callable[[], None], BaseException], None],
    mocker: MockerFixture,
    capsys: pytest.CaptureFixture[str],
    after_removal: Callable[[Path], None],
) -> None:
    man_page: Final[Path] = CTX.man_dir / "man6" / "pycowsay.6"
    fail_owner_rebuild_after_peer_checks_link(lambda: None, PipxError("rebuild failed"))
    from pipx.commands import common  # ruff:ignore[import-outside-top-level]  # patch only the concurrent publication boundary

    observe_shared_link = common._backup_preserves_link  # ruff:ignore[private-member-access]  # the armed observer above

    def change_after_check(venv_dir: Path, target: Path) -> bool:
        reserved: Final[bool] = observe_shared_link(venv_dir, target)
        man_page.unlink(missing_ok=True)
        after_removal(man_page)
        return reserved

    mocker.patch.object(common, "_backup_preserves_link", new=change_after_check)

    assert run_pipx_cli(["reinstall-all"])

    assert (
        " ".join(capsys.readouterr().err.split()).count("changed while pipx checked it"),
        man_page.is_symlink(),
    ) == (1, False)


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


@pytest.fixture
def canonical_reinstall_environment(
    tmp_path: Path,
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # CLI commands need the temporary environment
) -> Path:
    wheel: Final[Path] = write_wheel(tmp_path, "my_tool", "1.0")
    assert not run_pipx_cli(["install", "--backend", "pip", str(wheel), "--pip-args=--no-cache-dir"])
    return CTX.venvs / "my-tool"


@pytest.fixture
def legacy_reinstall_environment(canonical_reinstall_environment: Path, pin_canonical: bool) -> Path:
    canonical_venv_dir: Final[Path] = canonical_reinstall_environment
    legacy_venv_dir: Final[Path] = canonical_venv_dir.with_name("my_tool")
    shutil.copytree(canonical_venv_dir, legacy_venv_dir, symlinks=True)
    legacy: Final[PipxMetadata] = PipxMetadata(legacy_venv_dir)
    legacy.main_package = replace(legacy.main_package, pip_args=[])
    legacy.write()
    if pin_canonical:
        assert not run_pipx_cli(["pin", canonical_venv_dir.name])
    return legacy_venv_dir


@pytest.mark.parametrize(
    ("pin_canonical", "skip"),
    [
        pytest.param(False, [], id="plain"),
        pytest.param(True, [], id="pinned"),
        pytest.param(False, ["--skip", "my-tool"], id="skipped"),
    ],
)
def test_reinstall_all_refuses_legacy_name_of_another_venv(
    canonical_reinstall_environment: Path,
    legacy_reinstall_environment: Path,
    skip: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    legacy_record: Final[Path] = legacy_reinstall_environment / PIPX_INFO_FILENAME
    original: Final[bytes] = legacy_record.read_bytes()

    assert run_pipx_cli(["reinstall-all", "--python", sys.executable, *skip]) == 1

    assert (
        legacy_record.read_bytes(),
        PipxMetadata(canonical_reinstall_environment).main_package.pip_args,
        "Not reinstalling my_tool: another environment already uses my-tool." in capsys.readouterr().err,
    ) == (
        original,
        ["--no-cache-dir"],
        True,
    )


@SKIP_IF_WINDOWS
def test_reinstall_all_refuses_distinct_link_to_canonical_venv(
    canonical_reinstall_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    canonical: Final[Path] = canonical_reinstall_environment
    legacy: Final[Path] = canonical.with_name("my_tool")
    legacy.symlink_to(canonical, target_is_directory=True)

    assert run_pipx_cli(["reinstall-all", "--skip", canonical.name]) == 1

    assert (
        legacy.readlink(),
        (canonical / PIPX_INFO_FILENAME).is_file(),
        "Not reinstalling my_tool: another environment already uses my-tool." in capsys.readouterr().err,
    ) == (canonical, True, True)


@pytest.fixture
def uppercase_reinstall_environment(canonical_reinstall_environment: Path) -> Path:
    canonical: Final[Path] = canonical_reinstall_environment
    uppercase: Final[Path] = canonical.with_name("MY-TOOL")
    if not uppercase.is_dir():
        pytest.skip("requires case-insensitive paths")
    canonical.rename(canonical.with_name("reinstall-test-intermediate")).rename(uppercase)
    return uppercase


def test_reinstall_all_detects_case_variant_of_canonical_name(
    uppercase_reinstall_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uppercase: Final[Path] = uppercase_reinstall_environment
    legacy: Final[Path] = uppercase.with_name("my_tool")
    shutil.copytree(uppercase, legacy, symlinks=True)
    metadata: Final[PipxMetadata] = PipxMetadata(uppercase)
    metadata.main_package = replace(metadata.main_package, pinned=True)
    metadata.write()

    assert run_pipx_cli(["reinstall-all", "--python", sys.executable]) == 1

    error: Final[str] = capsys.readouterr().err
    assert (
        (legacy / PIPX_INFO_FILENAME).is_file(),
        PipxMetadata(uppercase).main_package.pinned,
        "Not reinstalling my_tool: another environment already uses my-tool." in error,
        "Package MY-TOOL is pinned." in error,
    ) == (True, True, True, True)


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize("skip", [pytest.param("my_tool", id="directory"), pytest.param("my-tool", id="normalized")])
def test_reinstall_all_skips_legacy_environment_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], skip: str
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", str(write_wheel(tmp_path, "my_tool", "1.0"))])
    legacy: Final[Path] = (CTX.venvs / "my-tool").rename(CTX.venvs / "my_tool")
    record: Final[bytes] = (legacy / PIPX_INFO_FILENAME).read_bytes()
    capsys.readouterr()

    assert not run_pipx_cli(["reinstall-all", "--skip", skip])

    captured = capsys.readouterr()
    assert (
        (legacy / PIPX_INFO_FILENAME).read_bytes(),
        legacy.is_dir(),
        "No packages reinstalled after running 'pipx reinstall-all'" in captured.out,
        captured.err,
    ) == (record, True, True, "")


def test_reinstall_all_migrates_legacy_name_when_destination_is_free(canonical_reinstall_environment: Path) -> None:
    canonical: Final[Path] = canonical_reinstall_environment
    legacy: Final[Path] = canonical.rename(canonical.with_name("my_tool"))

    assert not run_pipx_cli(["reinstall-all", "--python", sys.executable])

    assert ((canonical / PIPX_INFO_FILENAME).is_file(), legacy.exists()) == (True, False)
