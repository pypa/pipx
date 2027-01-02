from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from harness import (
    PIPX_METADATA_LEGACY_VERSIONS,
    SKIP_IF_WINDOWS,
    WIN,
    app_name,
    file_or_symlink,
    mock_legacy_venv,
    remove_venv_interpreter,
    run_pipx_cli,
    write_wheel,
)
from package_info import PKG
from pipx import paths, venv_inspect
from pipx.interpreter import get_default_python
from pipx.paths import CTX
from pipx.util import get_venv_paths
from pipx.venv import VenvContainer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pytest_mock import MockerFixture, MockType, SpyType

_METADATA_VERSIONS: Final[list[pytest.ParameterSet]] = [
    pytest.param(None, id="no-metadata"),
    *(pytest.param(version) for version in PIPX_METADATA_LEGACY_VERSIONS if version is not None),
]
_POSIX_METADATA_VERSIONS: Final[list[pytest.ParameterSet]] = [
    pytest.param(
        None,
        marks=pytest.mark.skipif(WIN, reason="without metadata and python, Windows cannot tell the app binaries apart"),
        id="no-metadata",
    ),
    *(pytest.param(version) for version in PIPX_METADATA_LEGACY_VERSIONS if version is not None),
]


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["uninstall", "pycowsay"])


@pytest.mark.parametrize(
    "scope", [pytest.param([], id="user"), pytest.param(["--global"], id="global", marks=SKIP_IF_WINDOWS)]
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_warns_about_shared_page(
    local_manpage_wheel: Path, capsys: pytest.CaptureFixture[str], scope: list[str]
) -> None:
    assert not run_pipx_cli(["install", *scope, str(local_manpage_wheel)])
    assert not run_pipx_cli(["install", *scope, str(local_manpage_wheel), "--suffix=2"])
    capsys.readouterr()

    assert not run_pipx_cli(["uninstall", *scope, "local-manpage"])

    command = " ".join(["pipx", "repair", *scope, "local-manpage2"])
    assert capsys.readouterr().err == (
        f"local-manpage2 also provides local-manpage.1. To restore access, run `{command}`.\n"
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_skips_unexposed_files(local_completion_wheel: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert not run_pipx_cli(["install", str(local_completion_wheel)])
    assert not run_pipx_cli(["install", str(local_completion_wheel), "--suffix=2"])
    assert not run_pipx_cli(["unexpose", "local-completion2"])
    capsys.readouterr()

    assert not run_pipx_cli(["uninstall", "local-completion"])

    assert (capsys.readouterr().err, list(CTX.completion_dir.rglob("*local-completion*"))) == ("", [])


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_empty_name_keeps_every_environment() -> None:
    assert not run_pipx_cli(["install", "pycowsay"])

    assert (run_pipx_cli(["uninstall", ""]), (CTX.venvs / "pycowsay").is_dir()) == (1, True)


def test_uninstall_json(
    uninstall_command: tuple[str, list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    command, arguments = uninstall_command

    assert not run_pipx_cli([command, *arguments, "--output", "json"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": [command],
            "data": {
                "packages": [
                    {
                        "environment": "pycowsay",
                        "location": str(CTX.venvs / "pycowsay"),
                        "package": "pycowsay",
                        "version": "0.0.0.2",
                    }
                ],
            },
            "pipx_result_version": "1",
            "errors": [],
            "exit_code": 0,
            "status": "success",
        },
        "",
    )


def test_uninstall_quiet(
    uninstall_command: tuple[str, list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    command, arguments = uninstall_command

    assert not run_pipx_cli([command, *arguments, "--quiet"])

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


@pytest.fixture(
    params=[
        pytest.param(("uninstall", ["pycowsay"]), id="one"),
        pytest.param(("uninstall-all", []), id="all"),
    ]
)
def uninstall_command(
    request: pytest.FixtureRequest,
    pipx_temp_env: None,  # ruff:ignore[unused-function-parameter]  # usefixtures marks do not apply to fixtures
    capsys: pytest.CaptureFixture[str],
) -> tuple[str, list[str]]:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()
    return request.param


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_json_reports_missing(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(
        importlib.import_module("pipx.commands.uninstall"),
        "which",
        autospec=True,
        return_value="/usr/bin/missing",
    )
    assert run_pipx_cli(["uninstall", "missing", "--output", "json"])

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["uninstall"],
            "data": {"packages": []},
            "errors": [
                {
                    "code": "environment_uninstall_failed",
                    "environment": "missing",
                    "message": "Nothing to uninstall for missing.",
                    "package": None,
                }
            ],
            "exit_code": 1,
            "pipx_result_version": "1",
            "status": "error",
        },
        "",
    )


def test_uninstall_json_reports_failed_removal(
    capsys: pytest.CaptureFixture[str],
    installed_pycowsay: Path,
    block_directory: Callable[[Path], Path],
) -> None:
    blocked: Final[Path] = block_directory(installed_pycowsay)

    assert run_pipx_cli(["uninstall", "pycowsay", "--output", "json"]) == 1

    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err) == (
        {
            "command": ["uninstall"],
            "data": {"packages": []},
            "errors": [
                {
                    "code": "environment_uninstall_failed",
                    "environment": "pycowsay",
                    "message": f"Failed to remove environment {blocked}.",
                    "package": None,
                }
            ],
            "exit_code": 1,
            "pipx_result_version": "1",
            "status": "error",
        },
        "",
    )
    assert blocked.is_dir()


def test_uninstall_reports_failed_removal_in_text(
    capsys: pytest.CaptureFixture[str],
    installed_pycowsay: Path,
    block_directory: Callable[[Path], Path],
) -> None:
    blocked: Final[Path] = block_directory(installed_pycowsay)

    assert run_pipx_cli(["uninstall", "pycowsay"]) == 1

    captured = capsys.readouterr()
    assert (captured.out, captured.err.splitlines()[-1:]) == ("", [f"Failed to remove environment {blocked}."])
    assert blocked.is_dir()


def test_uninstall_all_reports_failed_removal_and_continues(
    capsys: pytest.CaptureFixture[str],
    installed_pycowsay: Path,
    block_directory: Callable[[Path], Path],
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    assert not run_pipx_cli(["install", str(write_wheel(tmp_path / "wheels", "other", "1"))])
    blocked: Final[Path] = block_directory(installed_pycowsay)
    other: Final[Path] = CTX.venvs / "other"
    mocker.patch.object(VenvContainer, "iter_venv_dirs", autospec=True, return_value=iter((blocked, other)))
    capsys.readouterr()

    assert run_pipx_cli(["uninstall-all", "--output", "json"]) == 1

    assert json.loads(capsys.readouterr().out) == {
        "command": ["uninstall-all"],
        "data": {
            "packages": [
                {
                    "environment": "other",
                    "location": str(other),
                    "package": "other",
                    "version": "1",
                }
            ]
        },
        "errors": [
            {
                "code": "environment_uninstall_failed",
                "environment": "pycowsay",
                "message": f"Failed to remove environment {blocked}.",
                "package": None,
            }
        ],
        "exit_code": 1,
        "pipx_result_version": "1",
        "status": "partial",
    }
    assert (blocked.is_dir(), other.exists()) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_ignores_disappearing_resources(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    capsys.readouterr()
    safe_unlink: Final[MockType] = mocker.patch.object(
        importlib.import_module("pipx.commands.uninstall"),
        "safe_unlink",
        autospec=True,
        side_effect=FileNotFoundError,
    )

    assert (
        run_pipx_cli(["uninstall", "pycowsay"]),
        (CTX.venvs / "pycowsay").exists(),
        safe_unlink.call_count > 0,
    ) == (0, False, True)


@pytest.fixture(
    params=[
        pytest.param(False, id="target-below-a-file"),
        pytest.param(True, id="target-below-unsearchable-dir"),
    ]
)
def unreachable_parent(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Path]:
    parent: Final[Path] = tmp_path / "parent"
    if request.param:
        parent.mkdir(mode=0o000)
    else:
        parent.touch()
    try:
        if request.param and os.access(parent, os.X_OK):
            pytest.skip("the test user can search the directory despite its mode")
        yield parent
    finally:
        if request.param:
            parent.chmod(0o700)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_skips_a_link_it_cannot_resolve(unreachable_parent: Path) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    app: Final[Path] = CTX.bin_dir / app_name("pycowsay")
    assert app.is_symlink()
    foreign_link: Final[Path] = CTX.bin_dir / "foreign-helper"
    foreign_link.symlink_to(unreachable_parent / "sub" / "helper")

    assert (
        run_pipx_cli(["uninstall", "pycowsay"]),
        (CTX.venvs / "pycowsay").exists(),
        file_or_symlink(app),
        foreign_link.is_symlink(),
    ) == (0, False, False, True)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_global() -> None:
    assert not run_pipx_cli(["install", "--global", "pycowsay"])
    assert not run_pipx_cli(["uninstall", "--global", "pycowsay"])


@pytest.mark.parametrize("metadata_version", PIPX_METADATA_LEGACY_VERSIONS)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_legacy_venv(metadata_version: str | None) -> None:
    executable_path: Final[Path] = CTX.bin_dir / app_name("pycowsay")

    assert not run_pipx_cli(["install", "pycowsay"])
    assert executable_path.exists()

    mock_legacy_venv("pycowsay", metadata_version=metadata_version)
    assert not run_pipx_cli(["uninstall", "pycowsay"])
    assert not file_or_symlink(executable_path)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_legacy_venv_inspects_once(mocker: MockerFixture) -> None:
    assert run_pipx_cli(["install", "pycowsay"]) == 0
    executable_path: Final[Path] = CTX.bin_dir / app_name("pycowsay")
    assert executable_path.exists()
    mock_legacy_venv("pycowsay")
    run_subprocess: Final[SpyType] = mocker.spy(venv_inspect, "run_subprocess")

    assert run_pipx_cli(["uninstall", "pycowsay"]) == 0

    assert (file_or_symlink(executable_path), run_subprocess.call_count) == (False, 1)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_suffix() -> None:
    name: Final[str] = "pbr"
    suffix: Final[str] = "_a"
    executable_path: Final[Path] = CTX.bin_dir / app_name(f"{name}{suffix}")

    assert not run_pipx_cli(["install", PKG[name]["spec"], f"--suffix={suffix}"])
    assert executable_path.exists()

    assert not run_pipx_cli(["uninstall", f"{name}{suffix}"])
    assert not file_or_symlink(executable_path)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_man_page() -> None:
    man_page_path: Final[Path] = CTX.man_dir / "man6" / "pycowsay.6"
    assert not run_pipx_cli(["install", "pycowsay"])
    assert man_page_path.exists()
    assert not run_pipx_cli(["uninstall", "pycowsay"])
    assert not file_or_symlink(man_page_path)


@pytest.mark.parametrize(
    ("exposure_dir", "relative"),
    [
        pytest.param("man_dir", "man1/tool.1", id="man-page"),
        pytest.param("completion_dir", "bash-completion/completions/tool", id="completion"),
    ],
)
@pytest.mark.usefixtures("uv_symlinked_install")
def test_uninstall_removes_link_to_uv_symlinked_resource(exposure_dir: str, relative: str) -> None:
    path: Final[Path] = getattr(CTX, exposure_dir) / relative
    assert path.is_symlink()

    assert not run_pipx_cli(["uninstall", "foo-bar-x"])

    assert not file_or_symlink(path)


@pytest.mark.parametrize(
    ("exposure_dir", "relative"),
    [
        pytest.param("man_dir", "man1/tool.1", id="man-page"),
        pytest.param("completion_dir", "bash-completion/completions/tool", id="completion"),
    ],
)
@pytest.mark.usefixtures("uv_symlinked_install")
def test_uninstall_keeps_personal_resource_alias(exposure_dir: str, relative: str) -> None:
    exposed: Final[Path] = getattr(CTX, exposure_dir) / relative
    alias: Final[Path] = exposed.with_name("personal-alias")
    alias.symlink_to(exposed.readlink())

    assert not run_pipx_cli(["uninstall", "foo-bar-x"])

    assert (alias.is_symlink(), exposed.is_symlink()) == (True, False)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    ("mode", "kept"),
    [pytest.param(0o777, True, id="shared"), pytest.param(0o1777, False, id="sticky")],
)
@pytest.mark.usefixtures("uv_symlinked_install")
def test_uninstall_checks_shared_resource_directory(mode: int, *, kept: bool) -> None:
    manual: Final[Path] = CTX.man_dir / "man1" / "tool.1"
    manual.parent.chmod(mode)

    assert not run_pipx_cli(["uninstall", "foo-bar-x"])

    assert (manual.is_symlink(), (CTX.venvs / "foo-bar-x").exists()) == (kept, False)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("uv_symlinked_install")
def test_uninstall_preserves_another_users_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    manual: Final[Path] = CTX.man_dir / "man1" / "tool.1"
    owner: Final[int] = manual.lstat().st_uid
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)

    assert not run_pipx_cli(["uninstall", "foo-bar-x"])

    assert (manual.is_symlink(), (CTX.venvs / "foo-bar-x").exists()) == (True, False)


@pytest.fixture
def unc_tmp_path(tmp_path: Path) -> Path:
    # the administrative share reaches the local disk through a UNC path
    if not (share := Path(f"\\\\localhost\\{tmp_path.drive.removesuffix(':')}$\\")).is_dir():
        pytest.skip("needs the Windows administrative share")
    return share / tmp_path.relative_to(tmp_path.anchor)


@pytest.mark.skipif(not WIN, reason="UNC paths are a Windows spelling")
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_man_page_under_unc_path(unc_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Windows reads back a link written under a UNC path as \\?\UNC\..., which must still name the venv
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_HOME", unc_tmp_path / "subdir" / "pipxhome")
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_MAN_DIR", unc_tmp_path / "otherdir" / "pipxmandir")
    CTX.make_local()
    man_page_path: Final[Path] = CTX.man_dir / "man6" / "pycowsay.6"
    assert not run_pipx_cli(["install", "pycowsay"])
    assert man_page_path.is_symlink()

    assert not run_pipx_cli(["uninstall", "pycowsay"])

    assert not file_or_symlink(man_page_path)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_removes_selected_dependency_resources(local_extras_wheel: Path) -> None:
    package: Final[str] = f"{local_extras_wheel}[tools]"
    assert not run_pipx_cli(["install", package, "--include-resources-from", "pycowsay"])
    exposed_paths: Final[tuple[Path, ...]] = (
        CTX.bin_dir / app_name("repeatme"),
        CTX.bin_dir / app_name("pycowsay"),
        CTX.man_dir / "man6" / "pycowsay.6",
    )
    assert all(file_or_symlink(path) for path in exposed_paths)

    assert not run_pipx_cli(["uninstall", "repeatme"])

    assert not any(file_or_symlink(path) for path in exposed_paths)


def test_uninstall_preserves_colliding_dependency_resource(
    copied_dependency_resource: tuple[Path, bytes],
    local_extras_wheel: Path,
) -> None:
    exposed_app, first_contents = copied_dependency_resource
    assert not run_pipx_cli(["install", f"{local_extras_wheel}[cow]", "--include-deps"])

    assert not run_pipx_cli(["uninstall", "repeatme"])

    assert exposed_app.read_bytes() == first_contents


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_injected() -> None:
    exposed_paths: Final[list[Path]] = [
        *(CTX.bin_dir / app for app in [*PKG["pycowsay"]["apps"], *PKG["isort"]["apps"]]),
        *(CTX.man_dir / man_page for man_page in PKG["pycowsay"]["man_pages"]),
    ]

    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    assert not run_pipx_cli(["inject", "--include-apps", "pycowsay", PKG["isort"]["spec"]])
    assert all(path.exists() for path in exposed_paths)

    assert not run_pipx_cli(["uninstall", "pycowsay"])

    assert not any(file_or_symlink(path) for path in exposed_paths)


@pytest.mark.parametrize("metadata_version", ["0.1"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_suffix_legacy_venv(metadata_version: str) -> None:
    name: Final[str] = "pbr"
    # on Windows a legacy uninstall works only with canonical name characters in the suffix
    suffix: Final[str] = "-a"
    executable_path: Final[Path] = CTX.bin_dir / app_name(f"{name}{suffix}")

    assert not run_pipx_cli(["install", PKG[name]["spec"], f"--suffix={suffix}"])
    mock_legacy_venv(f"{name}{suffix}", metadata_version=metadata_version)
    assert executable_path.exists()

    assert not run_pipx_cli(["uninstall", f"{name}{suffix}"])
    assert not file_or_symlink(executable_path)


@SKIP_IF_WINDOWS
@pytest.mark.parametrize(
    "command",
    [pytest.param(["uninstall", "pycowsay"], id="uninstall"), pytest.param(["uninstall-all"], id="uninstall-all")],
)
@pytest.mark.parametrize(
    ("interpreter", "reason"),
    [
        pytest.param(b"#!/bin/sh\necho not json\n", "cannot parse", id="unparsable-output"),
        pytest.param(b"#!/bin/sh\nexit 1\n", "exited with code 1", id="failing"),
        pytest.param(b"", "Unable to run", id="not-executable"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_removes_venv_it_cannot_inspect(
    capsys: pytest.CaptureFixture[str], command: list[str], interpreter: bytes, reason: str
) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    mock_legacy_venv("pycowsay")
    remove_venv_interpreter("pycowsay")
    (python := get_venv_paths(CTX.venvs / "pycowsay")[1]).write_bytes(interpreter)
    python.chmod(0o755)
    capsys.readouterr()

    assert (
        run_pipx_cli(command),
        reason in capsys.readouterr().err,
        (CTX.venvs / "pycowsay").exists(),
        file_or_symlink(CTX.bin_dir / app_name("pycowsay")),
    ) == (0, True, False, False)


@pytest.mark.parametrize("metadata_version", _METADATA_VERSIONS)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_with_missing_interpreter_does_not_crash(metadata_version: str | None) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])

    mock_legacy_venv("pycowsay", metadata_version=metadata_version)
    remove_venv_interpreter("pycowsay")

    assert not run_pipx_cli(["uninstall", "pycowsay"])


@pytest.mark.parametrize("metadata_version", _POSIX_METADATA_VERSIONS)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_with_missing_interpreter_removes_executable(metadata_version: str | None) -> None:
    executable_path: Final[Path] = CTX.bin_dir / app_name("pycowsay")

    assert not run_pipx_cli(["install", "pycowsay"])
    assert executable_path.exists()

    mock_legacy_venv("pycowsay", metadata_version=metadata_version)
    remove_venv_interpreter("pycowsay")

    assert not run_pipx_cli(["uninstall", "pycowsay"])
    assert not file_or_symlink(executable_path)


@pytest.mark.parametrize("metadata_version", PIPX_METADATA_LEGACY_VERSIONS)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_proper_dep_behavior(metadata_version: str | None) -> None:
    # isort is a dependency of pylint, so its apps are in both environments
    isort_app_paths: Final[list[Path]] = [CTX.bin_dir / app for app in PKG["isort"]["apps"]]
    pylint_app_paths: Final[list[Path]] = [CTX.bin_dir / app for app in PKG["pylint"]["apps"]]

    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["install", PKG["isort"]["spec"]])
    mock_legacy_venv("pylint", metadata_version=metadata_version)
    mock_legacy_venv("isort", metadata_version=metadata_version)
    assert all(path.exists() for path in [*pylint_app_paths, *isort_app_paths])

    assert not run_pipx_cli(["uninstall", "pylint"])

    assert (
        any(file_or_symlink(path) for path in pylint_app_paths),
        all(path.exists() for path in isort_app_paths),
    ) == (False, True)


@pytest.mark.parametrize("metadata_version", _METADATA_VERSIONS)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_proper_dep_behavior_missing_interpreter_does_not_crash(metadata_version: str | None) -> None:
    # isort is a dependency of pylint, so its apps are in both environments
    isort_app_paths: Final[list[Path]] = [CTX.bin_dir / app for app in PKG["isort"]["apps"]]

    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["install", PKG["isort"]["spec"]])
    mock_legacy_venv("pylint", metadata_version=metadata_version)
    mock_legacy_venv("isort", metadata_version=metadata_version)
    remove_venv_interpreter("pylint")
    remove_venv_interpreter("isort")

    assert not run_pipx_cli(["uninstall", "pylint"])
    assert all(path.exists() for path in isort_app_paths)


@pytest.mark.parametrize("metadata_version", _POSIX_METADATA_VERSIONS)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_proper_dep_behavior_missing_interpreter_removes_executables(metadata_version: str | None) -> None:
    # isort is a dependency of pylint, so its apps are in both environments
    isort_app_paths: Final[list[Path]] = [CTX.bin_dir / app for app in PKG["isort"]["apps"]]
    pylint_app_paths: Final[list[Path]] = [CTX.bin_dir / app for app in PKG["pylint"]["apps"]]

    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["install", PKG["isort"]["spec"]])
    mock_legacy_venv("pylint", metadata_version=metadata_version)
    mock_legacy_venv("isort", metadata_version=metadata_version)
    remove_venv_interpreter("pylint")
    remove_venv_interpreter("isort")
    assert all(path.exists() for path in [*pylint_app_paths, *isort_app_paths])

    assert not run_pipx_cli(["uninstall", "pylint"])

    assert not any(file_or_symlink(path) for path in pylint_app_paths)
    assert all(path.exists() for path in isort_app_paths)


@pytest.mark.usefixtures("pipx_temp_env")
def test_uninstall_killed_midway_leaves_nothing_for_reinstall_to_guess(mocker: MockerFixture) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])

    def lose_the_record_then_die(path: Path, **_kwargs: bool) -> None:
        (path / "pipx_metadata.json").unlink()
        raise KeyboardInterrupt

    mocker.patch("pipx.trash.shutil.rmtree", autospec=True, side_effect=lose_the_record_then_die)
    assert run_pipx_cli(["uninstall", "pycowsay"])
    mocker.stopall()

    assert run_pipx_cli(["reinstall", "pycowsay"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_commands_work_with_unavailable_default_python(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not run_pipx_cli(["install", "pycowsay"])
    get_default_python.cache_clear()
    monkeypatch.setenv("PIPX_DEFAULT_PYTHON", "missing-pipx-python")

    assert not run_pipx_cli(["list"])
    assert not run_pipx_cli(["upgrade", "pycowsay"])
    assert not run_pipx_cli(["uninstall", "pycowsay"])
    assert run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["install", "--python", sys.executable, "pycowsay"])
