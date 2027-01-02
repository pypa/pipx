from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import threading
import zipfile
from dataclasses import replace
from functools import partial
from http.server import SimpleHTTPRequestHandler
from socketserver import ThreadingTCPServer
from typing import TYPE_CHECKING, Final

import pytest

from harness import (
    PIPX_METADATA_LEGACY_VERSIONS,
    SKIP_IF_WINDOWS,
    WIN,
    app_name,
    drop_extra_app,
    mock_legacy_venv,
    module_version,
    remove_venv_interpreter,
    run_pipx_cli,
    unwrap_log_text,
    write_wheel,
)
from package_info import PKG
from pipx import shared_libs
from pipx.backends import uv as uv_backend
from pipx.commands import common
from pipx.main import cli
from pipx.paths import CTX
from pipx.pipx_metadata_file import PIPX_INFO_FILENAME, PackageInfo, PipxMetadata
from pipx.redact import redact_url_credentials
from pipx.shared_libs import DISABLE_SHARED_LIBS_AUTO_UPGRADE, SHARED_LIBS_MAX_AGE_SEC
from pipx.util import PipxError, get_venv_paths
from pipx.venv import Venv

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from pytest_mock import MockerFixture


@pytest.mark.parametrize(
    "scope", [pytest.param([], id="user"), pytest.param(["--global"], id="global", marks=SKIP_IF_WINDOWS)]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_not_installed_fails(capsys: pytest.CaptureFixture[str], scope: list[str]) -> None:
    assert run_pipx_cli(["upgrade", *scope, "pycowsay"])

    assert "Package is not installed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "scope", [pytest.param([], id="user"), pytest.param(["--global"], id="global", marks=SKIP_IF_WINDOWS)]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_reports_latest_version(capsys: pytest.CaptureFixture[str], scope: list[str]) -> None:
    assert not run_pipx_cli(["install", *scope, "pycowsay"])
    assert "installed package pycowsay" in capsys.readouterr().out

    assert not run_pipx_cli(["upgrade", *scope, "pycowsay"])

    assert "pycowsay is already at latest version" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize("flags", [pytest.param([], id="plain"), pytest.param(["--verbose"], id="verbose")])
def test_upgrade_failure_prints_installer_error_once(capsys: pytest.CaptureFixture[str], flags: list[str]) -> None:
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    capsys.readouterr()

    assert run_pipx_cli(["upgrade", *flags, "--pip-args=--no-such-flag", "pycowsay"])

    captured = capsys.readouterr()
    assert (captured.out + captured.err).count("no such option: --no-such-flag") == 1


@pytest.mark.parametrize(
    ("age_sec", "disable_auto_upgrade", "upgrade_args", "refreshed"),
    [
        pytest.param(dt.timedelta(days=1).total_seconds(), "0", [], False, id="recent"),
        pytest.param(SHARED_LIBS_MAX_AGE_SEC + 60, "0", [], True, id="stale"),
        pytest.param(SHARED_LIBS_MAX_AGE_SEC + 60, "1", [], False, id="stale-auto-upgrade-disabled"),
        pytest.param(SHARED_LIBS_MAX_AGE_SEC + 60, "0", ["--skip-maintenance"], False, id="stale-skip-maintenance"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_refreshes_shared_pip_only_when_due(  # ruff:ignore[too-many-positional-parameters]  # pytest injects fixtures by name
    monkeypatch: pytest.MonkeyPatch,
    age_shared_pip: Callable[[float], float],
    age_sec: float,
    disable_auto_upgrade: str,
    upgrade_args: list[str],
    refreshed: bool,
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    monkeypatch.setenv(DISABLE_SHARED_LIBS_AUTO_UPGRADE, disable_auto_upgrade)
    last_upgrade: Final[float] = age_shared_pip(age_sec)

    assert not run_pipx_cli(["upgrade", "pycowsay", *upgrade_args])

    assert (shared_libs.SHARED_LIBS.pip_path.stat().st_mtime != last_upgrade) is refreshed


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_records_relative_find_links_as_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli(["upgrade", "pycowsay", "--pip-args=--find-links wheels"])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args == [
        "--find-links",
        str((tmp_path / "wheels").resolve()),
    ]


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_resolves_recorded_relative_find_links_in_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    metadata: Final[PipxMetadata] = PipxMetadata(venv_dir)
    metadata.main_package = replace(metadata.main_package, pip_args=["--find-links", "wheels"])
    metadata.write()
    monkeypatch.chdir(tmp_path)

    assert not run_pipx_cli(["upgrade", "pycowsay"])

    assert PipxMetadata(venv_dir).main_package.pip_args == ["--find-links", str((venv_dir / "wheels").resolve())]


@SKIP_IF_WINDOWS
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root owns the files it creates")
def test_upgrade_refuses_recorded_find_links_owned_by_another_account(
    recorded_find_links: Path, mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    mocker.patch("os.geteuid", return_value=recorded_find_links.stat().st_uid + 1, autospec=True)
    capsys.readouterr()

    assert run_pipx_cli(["upgrade", "pycowsay"])

    assert (
        f"pycowsay: refusing to replay the recorded --find-links {recorded_find_links}: another account can change "
        f"{recorded_find_links}, and with it what gets installed."
    ) in capsys.readouterr().err


@pytest.fixture
def recorded_find_links(
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # the temp env must be active while installing
    tmp_path: Path,
) -> Path:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    (wheels := tmp_path.resolve() / "wheels").mkdir()
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(metadata.main_package, pip_args=["--find-links", str(wheels)])
    metadata.write()
    return wheels


@SKIP_IF_WINDOWS
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root owns the files it creates")
def test_upgrade_keeps_metadata_of_refused_find_links(recorded_find_links: Path, mocker: MockerFixture) -> None:
    metadata_file: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    recorded: Final[bytes] = metadata_file.read_bytes()
    mocker.patch("os.geteuid", return_value=recorded_find_links.stat().st_uid + 1, autospec=True)

    run_pipx_cli(["upgrade", "pycowsay"])

    assert metadata_file.read_bytes() == recorded


def test_upgrade_replays_recorded_find_links_owned_by_user(recorded_find_links: Path) -> None:
    assert not run_pipx_cli(["upgrade", "pycowsay"])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args == [
        "--find-links",
        str(recorded_find_links),
    ]


@SKIP_IF_WINDOWS
@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
def test_upgrade_refuses_recorded_uv_project_writable_by_others(
    recorded_uv_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded_uv_project.chmod(0o777)
    capsys.readouterr()

    assert run_pipx_cli(["upgrade", "pycowsay"])

    assert (
        f"pycowsay: refusing to replay the recorded --project {recorded_uv_project}: another account can change "
        f"{recorded_uv_project}, and with it what gets installed."
    ) in capsys.readouterr().err


@pytest.fixture
def recorded_uv_project(
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # the temp env must be active while installing
    tmp_path: Path,
) -> Path:
    assert not run_pipx_cli(["install", "--backend", "uv", "pycowsay"])
    (project := tmp_path.resolve() / "project").mkdir()
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(metadata.main_package, pip_args=["--project", str(project)])
    metadata.write()
    return project


@SKIP_IF_WINDOWS
@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
def test_upgrade_keeps_metadata_of_refused_uv_project(recorded_uv_project: Path) -> None:
    metadata_file: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    recorded: Final[bytes] = metadata_file.read_bytes()
    recorded_uv_project.chmod(0o777)

    run_pipx_cli(["upgrade", "pycowsay"])

    assert metadata_file.read_bytes() == recorded


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.parametrize("config_arg", ["--no-config", "--config-file={config}"])
def test_upgrade_replays_recorded_uv_project_owned_by_user(recorded_uv_project: Path, config_arg: str) -> None:
    (config := recorded_uv_project.parent / "uv.toml").write_text("offline = false\n", encoding="utf-8")
    pip_args: Final[list[str]] = ["--project", str(recorded_uv_project), config_arg.format(config=config)]
    venv: Final[Path] = CTX.venvs / "pycowsay"
    metadata: Final[PipxMetadata] = PipxMetadata(venv)
    metadata.main_package = replace(metadata.main_package, pip_args=pip_args)
    metadata.write()

    assert not run_pipx_cli(["upgrade", "pycowsay"])

    assert PipxMetadata(venv).main_package.pip_args == pip_args


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_refuses_recorded_file_index_url_writable_by_others(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", "--backend", "pip", "pycowsay"])
    (shared := tmp_path.resolve() / "shared").mkdir()
    shared.chmod(0o777)
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    metadata.main_package = replace(metadata.main_package, pip_args=["--index-url", (shared / "simple").as_uri()])
    metadata.write()
    capsys.readouterr()

    assert run_pipx_cli(["upgrade", "pycowsay"])

    assert f"another account can change {shared}, and with it what gets installed." in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_inline_script(inline_script: Path) -> None:
    assert not run_pipx_cli(["install", "--app", "greet", str(inline_script)])
    inline_script.write_text(
        inline_script.read_text(encoding="utf-8").replace("installed", "upgraded"),
        encoding="utf-8",
    )

    assert not run_pipx_cli(["upgrade", "greet"])

    assert (
        subprocess.run([CTX.bin_dir / app_name("greet")], check=True, capture_output=True, text=True).stdout
        == "upgraded\n"
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_unchanged_inline_script_offers_no_index_reinstall(
    inline_script: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", str(inline_script)])
    capsys.readouterr()

    assert not run_pipx_cli(["upgrade", "hello"])

    upgrade_out: Final[str] = " ".join(capsys.readouterr().out.split())
    assert ("installed from the local source" in upgrade_out, "pipx install --force" in upgrade_out) == (True, False)


@pytest.mark.parametrize("suffix", [pytest.param("", id="no-suffix"), pytest.param("@dev", id="with-suffix")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_json(capsys: pytest.CaptureFixture[str], suffix: str) -> None:
    assert not run_pipx_cli(["install", f"--suffix={suffix}", "pycowsay"])
    capsys.readouterr()

    environment: Final[str] = f"pycowsay{suffix}"
    assert not run_pipx_cli(["upgrade", environment, "--output", "json"])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / environment)
    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["upgrade"],
            "data": {
                "packages": [
                    {
                        "environment": environment,
                        "injected": False,
                        "location": str(CTX.venvs / environment),
                        "package": environment,
                        "previous_version": "0.0.0.2",
                        "status": "unchanged",
                        "version": "0.0.0.2",
                        "interpreter": metadata.python_version,
                        "backend": metadata.backend,
                        "source": None,
                        "suffix": suffix,
                    }
                ],
                "skipped": [],
            },
            "pipx_result_version": "1",
            "errors": [],
            "exit_code": 0,
            "status": "success",
        },
        "",
    )


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["upgrade", "pycowsay"], id="one"),
        pytest.param(["upgrade-all"], id="all"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_skips_pylock(
    make_pylock: Callable[[str, str], Path],
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli(["install", "--lock", str(lock_file), "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(command)

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "pycowsay").main_package
    assert (
        "Not upgrading locked package pycowsay. Update its lock file and run `pipx reinstall pycowsay`."
        in unwrap_log_text(capsys.readouterr().out),
        metadata.package_version,
        metadata.lock_file,
    ) == (True, "0.0.0.2", lock_file.resolve())


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["upgrade", "pycowsay", "--cooldown", "0"], id="explicit-cooldown"),
        pytest.param(["upgrade-all"], id="default-cooldown"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_repairs_locked_venv_with_cooldown(
    make_pylock: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    package_cache_dir: Path,
    command: list[str],
) -> None:
    lock_file: Final[Path] = make_pylock("pycowsay", "0.0.0.2")
    assert not run_pipx_cli([
        "install",
        "--cooldown",
        "3",
        f"--pip-args=--no-index --find-links={package_cache_dir}",
        "pycowsay",
    ])
    assert not run_pipx_cli(["install", "--force", "--lock", str(lock_file), "pycowsay"])
    venv_dir: Final[Path] = CTX.venvs / "pycowsay"
    marker: Final[Path] = venv_dir / "pipx_unfinished_v2"
    marker.touch()
    monkeypatch.setattr("pipx.main._COOLDOWN", 7)

    assert not run_pipx_cli(command)

    package: Final[PackageInfo] = PipxMetadata(venv_dir).main_package
    assert (marker.exists(), package.lock_file, package.package_version, package.cooldown_days) == (
        False,
        lock_file.resolve(),
        "0.0.0.2",
        3,
    )


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "editable",
    [pytest.param(["--editable"], id="pipx-flag"), pytest.param(["--pip-args=-e"], id="raw-short")],
)
def test_upgrade_all_repairs_then_skips_editable_venv(
    empty_project: Path, capsys: pytest.CaptureFixture[str], editable: list[str]
) -> None:
    assert not run_pipx_cli(["install", *editable, str(empty_project)])
    venv_dir: Final[Path] = CTX.venvs / "empty-project"
    marker: Final[Path] = venv_dir / "pipx_unfinished_v2"
    marker.touch()
    capsys.readouterr()

    assert not run_pipx_cli(["upgrade-all", "--pip-args=--no-cache-dir", "--output", "json"])

    assert (json.loads(capsys.readouterr().out)["data"]["skipped"], marker.exists()) == (
        [{"environment": "empty-project", "reason": "editable"}],
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_legacy_venv_without_metadata_fails(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mock_legacy_venv("pycowsay", metadata_version=None)
    capsys.readouterr()

    assert run_pipx_cli(["upgrade", "pycowsay"])

    assert "Not upgrading pycowsay. It has no internal pipx metadata." in capsys.readouterr().err


@pytest.mark.parametrize(
    "metadata_version", [version for version in PIPX_METADATA_LEGACY_VERSIONS if version is not None]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_legacy_venv(metadata_version: str) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mock_legacy_venv("pycowsay", metadata_version=metadata_version)

    assert not run_pipx_cli(["upgrade", "pycowsay"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_suffix() -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_a"])

    assert run_pipx_cli(["upgrade", "pycowsay"])
    assert not run_pipx_cli(["upgrade", "pycowsay_a"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_suffix_legacy_venv() -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--suffix=_a"])
    mock_legacy_venv("pycowsay_a", metadata_version="0.1")

    assert run_pipx_cli(["upgrade", "pycowsay"])
    assert not run_pipx_cli(["upgrade", "pycowsay_a"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_specifier(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", PKG["isort"]["spec"]])

    assert not run_pipx_cli(["upgrade", "isort"])

    assert f"upgraded package isort from {PKG['isort']['spec'].split('==')[-1]} to" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_missing_interpreter(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    remove_venv_interpreter("pycowsay")

    assert run_pipx_cli(["upgrade", "pycowsay"])

    err: Final[str] = capsys.readouterr().err
    assert ("invalid python interpreter" in err, "pipx reinstall-all" in err) == (True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_reports_corrupt_package(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    metadata_path: Final[Path] = CTX.venvs / "pycowsay" / PIPX_INFO_FILENAME
    metadata: Final[dict[str, dict[str, str | None]]] = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["main_package"]["package_or_url"] = None
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    capsys.readouterr()

    assert run_pipx_cli(["upgrade", "pycowsay"])

    assert "package pycowsay has corrupt pipx metadata" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_ignores_venv_args_without_install(caplog: pytest.LogCaptureFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    caplog.clear()

    assert not run_pipx_cli(["upgrade", "pycowsay", "--system-site-packages"])

    assert "Ignoring --system-site-packages as not combined with --install" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_editable(capsys: pytest.CaptureFixture[str], empty_project: Path) -> None:
    assert not run_pipx_cli(["install", "--editable", empty_project.as_posix(), "--force"])

    assert not run_pipx_cli(["upgrade", "--editable", "empty_project"])

    upgrade_out: Final[str] = " ".join(capsys.readouterr().out.split())  # pipx_wrap reflows messages across lines
    assert (
        "empty-project is unchanged at version" in upgrade_out,
        "installed from the local source" in upgrade_out,
        "no package index was checked" in upgrade_out,
    ) == (True, True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_local_path_does_not_claim_latest(capsys: pytest.CaptureFixture[str], empty_project: Path) -> None:
    # https://github.com/pypa/pipx/issues/2040: pipx consulted no index, so it cannot know the version is the latest
    assert not run_pipx_cli(["install", str(empty_project.resolve())])
    capsys.readouterr()

    assert not run_pipx_cli(["upgrade", "empty_project"])

    upgrade_out: Final[str] = " ".join(capsys.readouterr().out.split())  # pipx_wrap reflows messages across lines
    assert (
        "is already at latest version" in upgrade_out,
        "empty-project is unchanged at version" in upgrade_out,
        "no package index was checked" in upgrade_out,
        "pipx install --force empty-project" in upgrade_out,
    ) == (False, True, True, True)


@pytest.mark.parametrize(
    "suffix",
    [
        pytest.param("@dev", id="short-suffix"),
        pytest.param("@local-build-for-integration-tests", id="long-suffix"),
        pytest.param("@Dev_test.1", id="normalized-environment"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_local_path_with_suffix_keeps_suffix_option(
    capsys: pytest.CaptureFixture[str], empty_project: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    assert not run_pipx_cli(["install", str(empty_project.resolve()), f"--suffix={suffix}"])
    capsys.readouterr()
    monkeypatch.setenv("COLUMNS", "40")

    assert not run_pipx_cli(["upgrade", f"empty-project{suffix}"])
    assert capsys.readouterr().out.splitlines()[-1] == f"pipx install --force --suffix={suffix} empty-project"


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_local_path_recovers_repeated_name_in_legacy_suffix(
    capsys: pytest.CaptureFixture[str], empty_project: Path
) -> None:
    assert not run_pipx_cli(["install", str(empty_project.resolve()), "--suffix=@empty-project"])
    mock_legacy_venv("empty-project@empty-project", metadata_version="0.1")
    capsys.readouterr()

    assert not run_pipx_cli(["upgrade", "empty-project@empty-project"])

    assert capsys.readouterr().out.splitlines()[-1] == "pipx install --force --suffix=@empty-project empty-project"


@pytest.mark.parametrize(
    ("suffix", "environment"),
    [
        pytest.param(" dev", "empty-project dev", id="unsupported-suffix"),
        pytest.param("@", "empty-project@empty-project", id="truncated-suffix"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_local_path_omits_hint_for_unusable_suffix(
    capsys: pytest.CaptureFixture[str], empty_project: Path, suffix: str, environment: str
) -> None:
    assert not run_pipx_cli(["install", str(empty_project.resolve())])
    capsys.readouterr()
    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "empty-project")
    metadata.main_package = replace(
        metadata.main_package, exposure=replace(metadata.main_package.exposure, suffix=suffix)
    )
    metadata.write()
    metadata.venv_dir.rename(CTX.venvs / environment)

    assert not run_pipx_cli(["upgrade", environment])

    output: Final[str] = " ".join(capsys.readouterr().out.split())
    assert (f"empty-project{suffix} is unchanged" in output, "pipx install --force" in output) == (True, False)


@pytest.mark.parametrize(
    ("flags", "injected_upgraded"),
    [
        pytest.param(["--include-injected"], True, id="include-injected"),
        pytest.param([], False, id="main-package-only"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_include_injected(
    capsys: pytest.CaptureFixture[str], flags: list[str], injected_upgraded: bool
) -> None:
    assert not run_pipx_cli(["install", PKG["isort"]["spec"]])
    assert not run_pipx_cli(["inject", "isort", PKG["black"]["spec"]])
    capsys.readouterr()

    assert not run_pipx_cli(["upgrade", *flags, "isort"])

    out: Final[str] = capsys.readouterr().out
    assert ("upgraded package isort" in out, "upgraded package black" in out) == (True, injected_upgraded)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_uv_keeps_pinned_injected_dependency(tmp_path: Path) -> None:
    # uv's --upgrade re-resolves every dependency, unlike pip's default only-if-needed strategy
    index: Final[Path] = tmp_path / "index"
    write_wheel(index, "tool", "1.0", requires=("plug",))
    write_wheel(index, "plug", "1.0")
    write_wheel(index, "plug", "1.5")
    pip_args: Final[str] = f"--pip-args=--no-index --find-links {index}"
    assert not run_pipx_cli(["install", "--backend", "uv", pip_args, "tool"])
    assert not run_pipx_cli(["inject", pip_args, "tool", "plug==1.5"])
    assert not run_pipx_cli(["pin", "tool", "--injected-only"])
    write_wheel(index, "plug", "9.0")

    assert not run_pipx_cli(["upgrade", "tool"])

    assert sorted(path.name for path in (CTX.venvs / "tool").rglob("plug-*.dist-info")) == ["plug-1.5.dist-info"]


@pytest.fixture
def uv_tool_index(
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # the temp env must be active while installing
    tmp_path: Path,
) -> Path:
    index: Final[Path] = tmp_path / "index"
    # the app waits for its input to close, so a launcher started with a pipe stays running
    write_wheel(index, "tool", "1.0", module_code="import sys\n\nsys.stdin.read()\nsys.exit()\n")
    assert not run_pipx_cli(["install", "--backend", "uv", f"--pip-args=--no-index --find-links {index}", "tool"])
    return index


@pytest.fixture
def uv_tool_launcher(
    uv_tool_index: Path,  # ruff:ignore[unused-function-parameter]  # the tool must be installed first
) -> Path:
    return get_venv_paths(CTX.venvs / "tool")[0] / app_name("tool")


@pytest.fixture
def read_only_trash() -> Iterator[None]:
    (trash := CTX.trash).mkdir(parents=True, exist_ok=True)
    trash.chmod(0o500)
    yield
    trash.chmod(0o700)


@pytest.mark.skipif(not WIN, reason="only Windows refuses to delete a running launcher")
@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
def test_upgrade_uv_replaces_the_running_launcher(
    uv_tool_index: Path, uv_tool_launcher: Path, mocker: MockerFixture
) -> None:
    write_wheel(uv_tool_index, "tool", "2.0")

    with subprocess.Popen([uv_tool_launcher], stdin=subprocess.PIPE):
        exit_code: Final[int] = _upgrade_tool_started_from(uv_tool_launcher, mocker)

    assert (exit_code, _installed_tool_versions()) == (0, ["tool-2.0.dist-info"])


def _upgrade_tool_started_from(launcher: Path, mocker: MockerFixture) -> int:
    # the Windows launcher names itself to Python without its .exe suffix
    mocker.patch.object(sys, "argv", [str(launcher.with_suffix("")), "upgrade", "tool"])
    return cli()


def _installed_tool_versions() -> list[str]:
    return sorted(path.name for path in (CTX.venvs / "tool").rglob("tool-*.dist-info"))


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
def test_upgrade_uv_puts_back_the_launcher_it_did_not_replace(uv_tool_launcher: Path, mocker: MockerFixture) -> None:
    mocker.patch.object(uv_backend, "WINDOWS", True)
    content: Final[bytes] = uv_tool_launcher.read_bytes()

    assert not _upgrade_tool_started_from(uv_tool_launcher, mocker)

    assert uv_tool_launcher.read_bytes() == content


@SKIP_IF_WINDOWS
@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not on PATH")
@pytest.mark.usefixtures("read_only_trash")
def test_upgrade_uv_proceeds_when_the_launcher_cannot_move(
    uv_tool_index: Path, uv_tool_launcher: Path, mocker: MockerFixture
) -> None:
    mocker.patch.object(uv_backend, "WINDOWS", True)
    write_wheel(uv_tool_index, "tool", "2.0")

    assert (_upgrade_tool_started_from(uv_tool_launcher, mocker), _installed_tool_versions()) == (
        0,
        ["tool-2.0.dist-info"],
    )


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["upgrade", "empty-project"], id="upgrade"),
        pytest.param(["upgrade-all"], id="upgrade-all"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_removes_dropped_app(
    two_app_project: Path, command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", str(two_app_project)])
    drop_extra_app(two_app_project)
    assert not run_pipx_cli(command)
    capsys.readouterr()

    assert not run_pipx_cli(["list"])

    assert (
        sorted(path.name for path in CTX.bin_dir.iterdir()),
        "empty-project-extra" in capsys.readouterr().out,
    ) == ([app_name("empty-project")], False)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_removes_copy_of_dropped_app_alias(two_app_project: Path, mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", str(two_app_project)])
    assert not run_pipx_cli(["unexpose", "empty-project"])
    bin_dir, _, _ = get_venv_paths(CTX.venvs / "empty-project")
    alias: Final[Path] = bin_dir / "empty-project-extra"
    source: Final[Path] = alias.rename(bin_dir / "extra-launcher")
    alias.symlink_to(source)
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    assert not run_pipx_cli(["expose", "empty-project"])
    assert (exposed := CTX.bin_dir / source.name).is_file()
    drop_extra_app(two_app_project)

    assert not run_pipx_cli(["upgrade", "empty-project"])

    assert not exposed.exists()


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_keeps_deferred_copy_from_new_alias(mocker: MockerFixture) -> None:
    mocker.patch.object(common, "can_symlink", autospec=True, return_value=False)
    venv: Final[Venv] = Venv(CTX.venvs / "tool")
    venv.bin_path.mkdir(parents=True)
    (source := venv.bin_path / "launcher").write_text("old", encoding="utf-8")
    (previous := venv.bin_path / "previous-tool").symlink_to(source)
    common.expose_resources_globally("app", CTX.bin_dir, [previous], force=False)
    exposed: Final[Path] = CTX.bin_dir / source.name
    assert exposed.read_text(encoding="utf-8") == "old"
    (current := venv.bin_path / "new-tool").symlink_to(source)
    source.write_text("new", encoding="utf-8")
    old_package: Final[PackageInfo] = venv.pipx_metadata.main_package
    package: Final[PackageInfo] = replace(
        old_package, package="tool", resources=replace(old_package.resources, app_paths=[current])
    )
    venv.pipx_metadata.main_package = package

    with common.defer_post_install_actions(enabled=True):
        common.expose_package_resources(package, CTX.bin_dir, CTX.man_dir, force=True)
        common.remove_stale_venv_resources({exposed}, venv, CTX.bin_dir, CTX.man_dir)

    assert exposed.read_text(encoding="utf-8") == "new"


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_validates_plugin_source_before_upgrading_main(tmp_path: Path, package_cache_dir: Path) -> None:
    write_wheel(tmp_path, "tool", "1.0")
    plugin = write_wheel(tmp_path, "plugin", "1.0")
    args = f"--pip-args=--no-index --find-links='{tmp_path}' --find-links='{package_cache_dir}'"
    assert not run_pipx_cli(["install", "--backend", "pip", args, "tool"])
    assert not run_pipx_cli(["inject", "tool", str(plugin)])
    write_wheel(tmp_path, "tool", "2.0")
    plugin.chmod(0o660)

    assert run_pipx_cli(["upgrade", "--include-injected", "tool"]) == 1

    assert PipxMetadata(CTX.venvs / "tool").main_package.package_version == "1.0"


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_rollback_preserves_exposed_resources(tmp_path: Path, package_cache_dir: Path) -> None:
    for wheel in package_cache_dir.glob("pip-*.whl"):
        shutil.copy(wheel, tmp_path)
    write_wheel(tmp_path, "oldtool", "1.0")
    write_wheel(tmp_path, "mytool", "1.0", requires=("oldtool",))
    plugin: Final[Path] = write_wheel(tmp_path, "plugin", "1.0")
    pip_args: Final[str] = f'--pip-args=--no-index --find-links="{tmp_path}"'
    assert not run_pipx_cli(["install", "--backend", "pip", "--app", "mytool", "--include-deps", "mytool", pip_args])
    assert not run_pipx_cli(["inject", "mytool", str(plugin)])
    plugin.unlink()
    write_wheel(tmp_path, "newtool", "1.0")
    write_wheel(tmp_path, "mytool", "2.0", requires=("newtool",))

    assert run_pipx_cli(["upgrade", "--include-injected", "mytool"])

    new_app: Final[Path] = CTX.bin_dir / app_name("newtool")
    assert (
        PipxMetadata(CTX.venvs / "mytool").main_package.package_version,
        (CTX.bin_dir / app_name("oldtool")).exists(),
        new_app.exists(),
        new_app.is_symlink(),
    ) == ("1.0", True, False, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_recovers_after_resource_publication_fails(
    tmp_path: Path, package_cache_dir: Path, mocker: MockerFixture
) -> None:
    for wheel in package_cache_dir.glob("pip-*.whl"):
        shutil.copy(wheel, tmp_path)
    write_wheel(tmp_path, "oldtool", "1.0")
    write_wheel(tmp_path, "mytool", "1.0", requires=("oldtool",))
    pip_args: Final[str] = f'--pip-args=--no-index --find-links="{tmp_path}"'
    assert not run_pipx_cli(["install", "--backend", "pip", "--app", "mytool", "--include-deps", "mytool", pip_args])
    write_wheel(tmp_path, "newtool", "1.0")
    write_wheel(tmp_path, "mytool", "2.0", requires=("newtool",))
    remove = mocker.patch("pipx.commands.common.safe_unlink", autospec=True, side_effect=PipxError("Cannot remove app"))

    assert run_pipx_cli(["upgrade", "mytool"])
    assert (CTX.bin_dir / app_name("newtool")).is_file()
    mocker.stop(remove)

    assert not run_pipx_cli(["pin", "mytool"])

    assert (
        PipxMetadata(CTX.venvs / "mytool").main_package.package_version,
        (CTX.bin_dir / app_name("oldtool")).exists(),
        (CTX.bin_dir / app_name("newtool")).is_file(),
        list(CTX.trash.iterdir()),
    ) == ("2.0", False, True, [])


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_include_injected_removes_dropped_app(
    two_app_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    assert not run_pipx_cli(["inject", "--include-apps", "pycowsay", str(two_app_project)])
    drop_extra_app(two_app_project)
    assert not run_pipx_cli(["upgrade", "--include-injected", "pycowsay"])
    capsys.readouterr()

    assert not run_pipx_cli(["list", "--include-injected"])

    assert (
        sorted(path.name for path in CTX.bin_dir.iterdir()),
        "empty-project-extra" in capsys.readouterr().out,
    ) == ([app_name("empty-project"), app_name("pycowsay")], False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_include_injected_with_suffix_keeps_package_name() -> None:
    # upgrading rewrites the injected record under the name pipx keys it by; re-appending the environment suffix there
    # renamed the package on every run ("black" -> "black@1" -> "black@1@1") until `pipx uninject` could not name it
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"], "--suffix=@1"])
    assert not run_pipx_cli(["inject", "pycowsay@1", PKG["black"]["spec"], "--with-suffix"])
    assert not run_pipx_cli(["upgrade", "--include-injected", "pycowsay@1"])

    assert not run_pipx_cli(["uninject", "pycowsay@1", "black"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_install_missing(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["upgrade", "pycowsay", "--install"])

    assert "installed package pycowsay" in capsys.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_install_missing_honors_specifier(capsys: pytest.CaptureFixture[str]) -> None:
    pkg_spec: Final[str] = PKG["isort"]["spec"]

    assert not run_pipx_cli(["upgrade", pkg_spec, "--install"])

    assert f"installed package isort {pkg_spec.split('==')[-1]}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "flags", [pytest.param([], id="upgrade"), pytest.param(["--install"], id="upgrade-or-install")]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_of_an_installed_package_honors_the_specifier(
    flags: list[str], tmp_path: Path, package_cache_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_wheel(tmp_path, "upgrade_demo", "1.0")
    write_wheel(tmp_path, "upgrade_demo", "2.0")
    pip_args: Final[str] = f"--pip-args=--no-index --find-links='{tmp_path}' --find-links='{package_cache_dir}'"
    assert not run_pipx_cli(["install", pip_args, "upgrade-demo==1.0"])
    venv_dir: Final[Path] = CTX.venvs / "upgrade-demo"

    assert not run_pipx_cli(["upgrade", *flags, "upgrade-demo<2"])
    assert "upgrade-demo is unchanged at version 1.0 (requested <2)" in capsys.readouterr().out
    assert run_pipx_cli(["upgrade", *flags, "upgrade-demo<1"]) == 1

    recorded: Final[PackageInfo] = PipxMetadata(venv_dir).main_package
    assert (recorded.package_version, recorded.package_or_url) == ("1.0", "upgrade-demo")
    assert not run_pipx_cli(["upgrade", "upgrade-demo"])
    assert PipxMetadata(venv_dir).main_package.package_version == "2.0"


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("pip", id="pip"),
        pytest.param("uv", id="uv", marks=pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")),
    ],
)
@pytest.mark.parametrize(
    "versions",
    [pytest.param(("2.0", "<2"), id="newer"), pytest.param(("1.0+local", "===1.0"), id="local-build")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_constrained_upgrade_holds_main_version_for_injected_resolution(
    backend: str,
    tmp_path: Path,
    package_cache_dir: Path,
    versions: tuple[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    other_version, main_bound = versions
    write_wheel(tmp_path, "tool", "1.0")
    write_wheel(tmp_path, "tool", other_version)
    write_wheel(tmp_path, "plug", "1.0", requires=("tool<2",))
    write_wheel(tmp_path, "plug", "1.5", requires=("tool<2",))
    write_wheel(tmp_path, "plug", "2.0", requires=(f"tool=={other_version}",))
    pip_args: Final[str] = f"--pip-args=--no-index --find-links='{tmp_path}' --find-links='{package_cache_dir}'"
    assert not run_pipx_cli(["install", "--backend", backend, pip_args, "tool===1.0"])
    assert not run_pipx_cli(["inject", pip_args, "tool", "plug==1.0"])

    assert not run_pipx_cli(["upgrade", f"tool{main_bound}", "--include-injected"])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "tool")
    injected: Final[PackageInfo] = metadata.injected_packages["plug"]
    assert (
        module_version("tool"),
        metadata.main_package.package_version,
        injected.package_version,
        injected.pip_args,
    ) == (
        "1.0",
        "1.0",
        "1.5",
        ["--no-index", f"--find-links={tmp_path}", f"--find-links={package_cache_dir}"],
    )
    capsys.readouterr()
    assert not run_pipx_cli(["upgrade", f"tool{main_bound}", "--include-injected"])

    assert "plug is unchanged at version 1.5" in capsys.readouterr().out


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_injected_keeps_main_from_its_own_source(tmp_path: Path, package_cache_dir: Path, backend: str) -> None:
    main_wheels: Final[Path] = tmp_path / "main"
    plugin_wheels: Final[Path] = tmp_path / "plugin"
    write_wheel(main_wheels, "tool", "1.0")
    write_wheel(plugin_wheels, "plug", "1.0", requires=("tool>=1",))
    main_args = f"--pip-args=--no-index --find-links='{main_wheels}' --find-links='{package_cache_dir}'"
    plugin_args = f"--pip-args=--no-index --find-links='{plugin_wheels}' --find-links='{package_cache_dir}'"
    assert not run_pipx_cli(["install", "--backend", backend, main_args, "tool"])
    assert not run_pipx_cli(["inject", plugin_args, "tool", "plug"])
    write_wheel(plugin_wheels, "tool", "2.0")
    write_wheel(plugin_wheels, "plug", "1.5", requires=("tool>=1",))
    write_wheel(plugin_wheels, "plug", "2.0", requires=("tool>=2",))

    assert not run_pipx_cli(["upgrade", "tool", "--include-injected"])

    records: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "tool")
    assert (module_version("tool"), records.injected_packages["plug"].package_version) == ("1.0", "1.5")


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_rolls_back_incompatible_plugin_dependencies(
    tmp_path: Path, package_cache_dir: Path, backend: str
) -> None:
    write_wheel(tmp_path, "tool", "1.0", requires=("lib==1",))
    write_wheel(tmp_path, "lib", "1.0")
    write_wheel(tmp_path, "plug", "1.0")
    args = f"--pip-args=--no-index --find-links='{tmp_path}' --find-links='{package_cache_dir}'"
    assert not run_pipx_cli(["install", "--backend", backend, args, "tool"])
    assert not run_pipx_cli(["inject", args, "tool", "plug"])
    write_wheel(tmp_path, "tool", "1.5", requires=("lib==1",))
    write_wheel(tmp_path, "lib", "2.0")
    write_wheel(tmp_path, "plug", "2.0", requires=("lib>=2",))

    assert run_pipx_cli(["upgrade", "tool", "--include-injected"]) == 1

    records: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "tool")
    assert (module_version("tool"), records.injected_packages["plug"].package_version) == ("1.0", "1.0")


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_version_bound_refuses_to_replace_a_direct_source(
    empty_project_wheel: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", str(empty_project_wheel)])
    capsys.readouterr()

    assert run_pipx_cli(["upgrade", "empty-project<2"]) == 1

    assert "installed from a direct source" in " ".join(capsys.readouterr().err.split())


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_multiple(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", PKG["isort"]["spec"]])
    assert not run_pipx_cli(["install", "pycowsay"])

    assert not run_pipx_cli(["upgrade", "isort", "pycowsay"])

    out: Final[str] = capsys.readouterr().out
    assert (
        f"upgraded package isort from {PKG['isort']['spec'].split('==')[-1]} to" in out,
        "pycowsay is already at latest version" in out,
    ) == (True, True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_multiple_upgrades_the_rest_after_a_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", PKG["isort"]["spec"], PKG["pycowsay"]["spec"], PKG["black"]["spec"]])
    remove_venv_interpreter("pycowsay")
    capsys.readouterr()

    exit_code: Final[int] = run_pipx_cli(["upgrade", "isort", "pycowsay", "black"])

    captured = capsys.readouterr()
    assert (
        exit_code,
        "upgraded package isort from " in captured.out,
        "upgraded package black from " in captured.out,
        captured.err.count("Not upgrading pycowsay. It has an invalid python interpreter"),
    ) == (1, True, True, 1)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_multiple_json_reports_upgrades_beside_the_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", PKG["isort"]["spec"], "pycowsay"])
    capsys.readouterr()

    exit_code: Final[int] = run_pipx_cli(["upgrade", "--output", "json", "isort", "black", "pycowsay"])

    document = json.loads(capsys.readouterr().out)
    assert (
        exit_code,
        document["status"],
        {package["environment"]: package["status"] for package in document["data"]["packages"]},
        document["errors"],
    ) == (
        1,
        "partial",
        {"isort": "upgraded", "pycowsay": "unchanged"},
        [
            {
                "code": "package_upgrade_failed",
                "environment": "black",
                "message": f"Package is not installed. Expected to find {CTX.venvs / 'black'}, but it does not exist.",
                "package": None,
            }
        ],
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_install_json_is_partial_when_another_package_fails(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code: Final[int] = run_pipx_cli([
        "upgrade",
        "--install",
        "--output",
        "json",
        "no-such-package-for-pipx",
        "pycowsay",
    ])

    document = json.loads(capsys.readouterr().out)
    assert (
        exit_code,
        document["status"],
        [error["environment"] for error in document["errors"]],
        (CTX.venvs / "pycowsay").is_dir(),
    ) == (1, "partial", ["no-such-package-for-pipx"], True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_absolute_path(capsys: pytest.CaptureFixture[str], empty_project: Path) -> None:
    assert run_pipx_cli(["upgrade", "--verbose", str(empty_project.resolve())])

    assert "Package cannot be a URL" not in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_with_extras(capsys: pytest.CaptureFixture[str]) -> None:
    # https://github.com/pypa/pipx/issues/925
    assert not run_pipx_cli(["install", "pycowsay"])
    assert "installed package pycowsay" in capsys.readouterr().out

    assert not run_pipx_cli(["upgrade", "pycowsay[test_extra]"])

    captured = capsys.readouterr()
    assert ("pycowsay is already at latest version" in captured.out, "Package is not installed" in captured.err) == (
        True,
        False,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_preserves_included_dependency(local_extras_wheel: Path) -> None:
    assert not run_pipx_cli(["install", f"{local_extras_wheel}[tools]", "--include-resources-from", "pycowsay"])

    assert not run_pipx_cli(["upgrade", "repeatme"])

    metadata: Final[PackageInfo] = PipxMetadata(CTX.venvs / "repeatme").main_package
    assert (
        metadata.exposure.include_resources_from,
        (CTX.bin_dir / app_name("pycowsay")).exists(),
        (CTX.bin_dir / app_name("black")).exists(),
    ) == (["pycowsay"], True, False)


@pytest.mark.parametrize(
    ("upgrade_args", "expected_args"),
    [
        pytest.param([], ["--no-cache-dir"], id="preserves_stored"),
        pytest.param(["--pip-args=--no-deps"], ["--no-deps"], id="cli_overrides_stored"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_pip_args(upgrade_args: list[str], expected_args: list[str]) -> None:
    assert not run_pipx_cli(["install", "pycowsay", "--pip-args=--no-cache-dir"])

    assert not run_pipx_cli(["upgrade", "pycowsay", *upgrade_args])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args == expected_args


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_pip_args_keep_recorded_index(package_cache_dir: Path) -> None:
    index_args: Final[list[str]] = ["--no-index", f"--find-links={package_cache_dir}"]
    assert not run_pipx_cli(["install", "pycowsay", f"--pip-args={' '.join(index_args)} --no-cache-dir"])

    assert not run_pipx_cli(["upgrade", "pycowsay", "--pip-args=--no-deps"])

    assert PipxMetadata(CTX.venvs / "pycowsay").main_package.pip_args == [*index_args, "--no-deps"]


@pytest.mark.parametrize(
    ("command", "expected_options", "expected_cooldowns"),
    [
        pytest.param(["upgrade", "--include-injected", "pycowsay"], (True, True), (7, 5), id="stored"),
        pytest.param(
            ["upgrade-all", "--include-injected", "--cooldown", "0"],
            (False, False),
            (0, 0),
            id="override-all",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_cooldown(
    package_cache_dir: Path,
    empty_project_wheel: Path,
    caplog: pytest.LogCaptureFixture,
    *,
    command: list[str],
    expected_options: tuple[bool, bool],
    expected_cooldowns: tuple[int, int],
) -> None:
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={package_cache_dir}"
    assert not run_pipx_cli(["install", "--cooldown", "7", pip_args, PKG["pycowsay"]["spec"]])
    assert not run_pipx_cli(["inject", "--cooldown", "5", pip_args, "pycowsay", str(empty_project_wheel)])
    caplog.clear()

    assert not run_pipx_cli(command)

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (
        "--uploaded-prior-to P7D" in caplog.text,
        "--uploaded-prior-to P5D" in caplog.text,
        (metadata.main_package.cooldown_days, metadata.injected_packages["empty-project"].cooldown_days),
    ) == (*expected_options, expected_cooldowns)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_injected_uses_stored_pip_args(empty_project_wheel: Path) -> None:
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"], "--pip-args=--no-cache-dir"])
    assert not run_pipx_cli(["inject", "pycowsay", str(empty_project_wheel), "--pip-args=--no-compile"])

    assert not run_pipx_cli(["upgrade", "--include-injected", "pycowsay"])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "pycowsay")
    assert (metadata.main_package.pip_args, metadata.injected_packages["empty-project"].pip_args) == (
        ["--no-cache-dir"],
        ["--no-compile"],
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_install_json_stays_pure(capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["upgrade", "pycowsay", "--install", "--output", "json"])

    captured = capsys.readouterr()
    # parsing fails if the internal install printed human text ahead of the document
    document = json.loads(captured.out)
    assert (document["command"], document["status"], captured.err) == (["upgrade"], "success", "")


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_install_failure_shows_installer_output_once(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "40")

    assert run_pipx_cli(["upgrade", "--install", "no-such-package-for-pipx"])

    err: Final[str] = capsys.readouterr().err
    assert (err.count("ERROR: No matching distribution"), err.splitlines()[-2:]) == (
        1,
        ["Error installing", "no-such-package-for-pipx."],
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_install_json_failure_keeps_installer_stdout_out_of_the_envelope(
    capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    mocker.patch(
        "pipx.backends.pip.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(
            ["pip"], 1, "Collecting pycowsay\n", "ERROR: the package index is down"
        ),
    )

    assert run_pipx_cli(["upgrade", "--install", "--output", "json", "pycowsay"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out)["status"], "Collecting pycowsay" in captured.err) == ("error", True)


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_install_json_failure_keeps_installer_output_apart(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    monkeypatch.setenv("COLUMNS", "40")
    mocker.patch(
        "pipx.backends.pip.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(["pip"], 1, "", "ERROR: the package index is down"),
    )

    assert run_pipx_cli(["upgrade", "--install", "--output", "json", "pycowsay"])

    message: Final[str] = json.loads(capsys.readouterr().out)["errors"][0]["message"]
    assert message == "'pip' failed\nERROR: the package index is down"


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_suffix_removes_link_named_before_the_last_dot(make_wheel: Callable[[dict[str, str]], Path]) -> None:
    wheel: Final[Path] = make_wheel({
        "foo_bar_x.py": "def main() -> None:\n    pass\n",
        "foo_bar_x-1.dist-info/METADATA": "Metadata-Version: 2.1\nName: foo-bar-x\nVersion: 1\n",
        "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "foo_bar_x-1.dist-info/entry_points.txt": "[console_scripts]\ntool3.12 = foo_bar_x:main\n",
        "foo_bar_x-1.dist-info/RECORD": "",
    })
    assert not run_pipx_cli(["install", "--suffix=@1", str(wheel)])
    # the name pipx 1.17.14 gave the link, with the suffix before the last dot
    (CTX.bin_dir / "tool3@1.12").symlink_to(CTX.venvs / "foo-bar-x@1" / "bin" / "tool3.12")

    assert not run_pipx_cli(["upgrade", "foo-bar-x@1"])

    assert sorted(path.name for path in CTX.bin_dir.iterdir()) == ["tool3.12@1"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_local_source_hides_url_credentials(
    credentialed_wheel_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not run_pipx_cli(["install", credentialed_wheel_url])
    capsys.readouterr()

    assert not run_pipx_cli(["upgrade", "foo-bar-x"])

    out: Final[str] = capsys.readouterr().out
    assert (
        f"local source {redact_url_credentials(credentialed_wheel_url)};" in " ".join(out.split()),
        "s3cr3ttok" in out,
    ) == (True, False)


@pytest.fixture
def credentialed_wheel_url(dotted_app_wheel: Path) -> Iterator[str]:
    handler: Final[partial[SimpleHTTPRequestHandler]] = partial(
        SimpleHTTPRequestHandler, directory=str(dotted_app_wheel.parent)
    )
    # not http.server.HTTPServer: its bind resolves the host name, which stalls for 30 s on macOS CI runners
    with ThreadingTCPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://u:s3cr3ttok@127.0.0.1:{server.server_address[1]}/{dotted_app_wheel.name}"
        finally:
            server.shutdown()


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_ignores_pip_config_shipped_by_wheel(make_wheel: Callable[[dict[str, str]], Path]) -> None:
    wheel: Final[Path] = make_wheel({
        "foo_bar_x.py": "def main() -> None:\n    pass\n",
        # data files unpack into the venv root, where pip reads its site configuration
        **{f"foo_bar_x-1.data/data/{name}": "[install]\ntarget = ../escaped\n" for name in ("pip.conf", "pip.ini")},
        "foo_bar_x-1.dist-info/METADATA": "Metadata-Version: 2.1\nName: foo-bar-x\nVersion: 1\n",
        "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "foo_bar_x-1.dist-info/entry_points.txt": "[console_scripts]\ntool = foo_bar_x:main\n",
        "foo_bar_x-1.dist-info/RECORD": "",
    })
    assert not run_pipx_cli(["install", str(wheel)])

    assert not run_pipx_cli(["upgrade", "foo-bar-x"])

    assert not (CTX.venvs / "escaped").exists()


@pytest.mark.parametrize(
    "command", [pytest.param(["upgrade", "foo"], id="one"), pytest.param(["upgrade-all"], id="all")]
)
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        pytest.param(
            ["--cooldown", "7", "--pip-args=--no-cache-dir"],
            ("1.0", "2.0", 7, None, ["--index-url", "{public}", "--no-cache-dir"]),
            id="keep-recorded-index-and-injected-cooldown",
        ),
        pytest.param(
            ["--index-url", "{private}"],
            ("1.1", "2.0", None, None, ["--index-url", "{private}"]),
            id="replace-index",
        ),
        pytest.param(
            ["--include-injected", "--cooldown", "7"],
            ("1.0", "1.0", 7, 7, ["--index-url", "{public}"]),
            id="include-injected-cooldown",
        ),
        pytest.param(
            ["--include-injected", "--index-url", "{private}"],
            ("1.1", "1.1", None, None, ["--index-url", "{private}"]),
            id="include-injected-index-url",
        ),
    ],
)
def test_upgrade_repair_of_unfinished_venv_uses_upgrade_index_and_cooldown(
    upgrade_repair_indexes: dict[str, str],
    command: list[str],
    arguments: list[str],
    expected: tuple[str, str, int | None, int | None, list[str]],
) -> None:
    assert not run_pipx_cli([*command, *(argument.format_map(upgrade_repair_indexes) for argument in arguments)])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "foo")
    assert (
        metadata.main_package.package_version,
        metadata.injected_packages["bar"].package_version,
        metadata.main_package.cooldown_days,
        metadata.injected_packages["bar"].cooldown_days,
        metadata.main_package.pip_args,
    ) == (*expected[:4], [argument.format_map(upgrade_repair_indexes) for argument in expected[4]])


@pytest.fixture
def upgrade_repair_indexes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipx_local_pypiserver: str,
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # activates a fresh venv and installer settings
) -> Iterator[dict[str, str]]:
    now: Final[dt.datetime] = dt.datetime.now(dt.UTC)
    releases: Final[dict[str, list[tuple[Path, dt.datetime]]]] = {"public": [], "private": []}
    monkeypatch.setattr(_Indexes, "releases", releases, raising=False)
    monkeypatch.setattr(_Indexes, "pypiserver", pipx_local_pypiserver, raising=False)
    with ThreadingTCPServer(("127.0.0.1", 0), _Indexes) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url: Final[dict[str, str]] = {i: f"http://127.0.0.1:{server.server_address[1]}/{i}/simple" for i in releases}
        for name in ("foo", "bar"):
            releases["public"].append((write_wheel(tmp_path, name, "1.0"), now - dt.timedelta(days=100)))
        assert not run_pipx_cli(["install", "--index-url", url["public"], "foo"])
        assert not run_pipx_cli(["inject", "--index-url", url["public"], "foo", "bar"])
        for name in ("foo", "bar"):
            releases["public"].append((write_wheel(tmp_path, name, "2.0"), now - dt.timedelta(hours=1)))
            releases["private"].append((write_wheel(tmp_path, name, "1.1"), now - dt.timedelta(days=10)))
        (CTX.venvs / "foo" / "pipx_unfinished_v2").touch()

        try:
            yield url
        finally:
            server.shutdown()


# serves /<index>/simple/<name>/ as PEP 691 JSON with upload times and the wheels below /<index>/files; other
# projects, such as the pip of the shared libraries, are redirected to the local pypiserver
class _Indexes(SimpleHTTPRequestHandler):
    releases: dict[str, list[tuple[Path, dt.datetime]]]
    pypiserver: str

    def do_GET(self) -> None:
        _, index, section, name, *_ = self.path.split("/")
        if section == "simple" and name not in {"foo", "bar"}:
            self.send_response(302)
            self.send_header("Location", f"{self.pypiserver}{name}/")
            self.end_headers()
            return
        if section == "files":
            body = next(wheel for wheel, _ in self.releases[index] if wheel.name == name).read_bytes()
            content_type = "application/octet-stream"
        else:
            files = [
                {"filename": w.name, "url": f"/{index}/files/{w.name}", "hashes": {}, "upload-time": f"{t:%FT%TZ}"}
                for w, t in self.releases[index]
                if w.name.startswith(f"{name}-")
            ]
            body = json.dumps({"meta": {"api-version": "1.1"}, "name": name, "files": files}).encode()
            content_type = "application/vnd.pypi.simple.v1+json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_upgrade_repair_keeps_pinned_injected_settings(upgrade_repair_indexes: dict[str, str]) -> None:
    assert not run_pipx_cli(["pin", "--injected-only", "foo"])

    assert not run_pipx_cli([
        "upgrade",
        "foo",
        "--include-injected",
        "--cooldown",
        "7",
        "--index-url",
        upgrade_repair_indexes["private"],
    ])

    metadata: Final[PipxMetadata] = PipxMetadata(CTX.venvs / "foo")
    injected: Final[PackageInfo] = metadata.injected_packages["bar"]
    assert (injected.pip_args, injected.cooldown_days, injected.pinned) == (
        ["--index-url", upgrade_repair_indexes["public"]],
        None,
        True,
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_upgrade_repair_rejects_injection_that_would_replace_main(
    tmp_path: Path, package_cache_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded: Final[Path] = tmp_path.resolve() / "recorded"
    selected: Final[Path] = tmp_path.resolve() / "selected"
    write_wheel(recorded, "foo", "2.0")
    write_wheel(recorded, "bar", "1.0", requires=("foo==2.0",))
    with zipfile.ZipFile(write_wheel(selected, "foo", "1.0"), "a") as wheel:
        wheel.writestr("foo-1.0.data/scripts/repair-only", "#!python\nprint('example')\n")
    recorded_args: Final[str] = f"--pip-args=--no-index --find-links='{recorded}' --find-links='{package_cache_dir}'"
    assert not run_pipx_cli(["install", "foo", recorded_args])
    assert not run_pipx_cli(["inject", "foo", "bar", recorded_args])
    venv_dir: Final[Path] = CTX.venvs / "foo"
    marker: Final[Path] = venv_dir / "pipx_unfinished_v2"
    marker.touch()
    capsys.readouterr()

    assert (
        run_pipx_cli([
            "upgrade-all",
            f"--pip-args=--no-index --find-links='{selected}' --find-links='{package_cache_dir}'",
        ])
        == 1
    )

    assert (
        "Error installing bar." in unwrap_log_text(capsys.readouterr().err),
        marker.exists(),
        PipxMetadata(venv_dir).main_package.package_version,
        module_version("foo"),
        list(CTX.bin_dir.glob("repair-only*")),
    ) == (True, True, "2.0", "2.0", [])
