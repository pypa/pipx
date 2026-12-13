from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from platformdirs import user_cache_path, user_log_path

from harness import ONLY_LINUX, SKIP_IF_WINDOWS, run_pipx_cli
from pipx import package_specifier, paths
from pipx.paths import CTX
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_mock import MockerFixture, MockType


@pytest.mark.parametrize(
    ("attribute", "override_name"),
    [
        pytest.param("bin_dir", "OVERRIDE_PIPX_BIN_DIR", id="bin"),
        pytest.param("man_dir", "OVERRIDE_PIPX_MAN_DIR", id="man"),
        pytest.param("shared_libs", "OVERRIDE_PIPX_SHARED_LIBS", id="shared"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_context_resolves_base_path_once(
    mocker: MockerFixture,
    attribute: str,
    override_name: str,
) -> None:
    resolve: Final[MockType] = mocker.spy(Path, "resolve")
    CTX.make_local()
    expected: Final[Path | None] = getattr(paths, override_name)
    assert expected is not None

    assert (
        getattr(CTX, attribute),
        getattr(CTX, attribute),
        sum(call.args[0] == expected for call in resolve.call_args_list),
    ) == (expected, expected, 1)


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_context_preserves_home_symlink(without_pipx_home: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target: Final[Path] = tmp_path / "target"
    target.mkdir()
    home: Final[Path] = tmp_path / "home"
    home.symlink_to(target, target_is_directory=True)
    without_pipx_home.setenv("PIPX_HOME", str(home))
    CTX.make_local()

    assert (CTX.home, CTX.venvs) == (home, home / "venvs")


@pytest.fixture
def without_pipx_home(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    with monkeypatch.context() as scoped:
        scoped.setattr(paths, "OVERRIDE_PIPX_HOME", None)
        scoped.delenv("PIPX_HOME", raising=False)
        yield scoped
    CTX.make_local()


@pytest.mark.usefixtures("pipx_temp_env")
def test_context_keeps_cache_and_logs_out_of_fallback_home(
    without_pipx_home: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fallback: Final[Path] = tmp_path / "legacy"
    fallback.mkdir()
    without_pipx_home.setattr(paths, "FALLBACK_PIPX_HOMES", [fallback])
    CTX.make_local()

    assert (CTX.home, CTX.venv_cache, CTX.logs, CTX.trash) == (
        fallback,
        user_cache_path("pipx"),
        user_log_path("pipx"),
        fallback / ".trash",
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_context_keeps_cache_and_logs_inside_explicit_home(
    without_pipx_home: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home: Final[Path] = tmp_path / "home"
    without_pipx_home.setenv("PIPX_HOME", str(home))
    CTX.make_local()

    assert (CTX.venv_cache, CTX.logs) == (home / ".cache", home / "logs")


@pytest.mark.usefixtures("pipx_temp_env")
def test_context_uses_platform_dirs_without_any_home(without_pipx_home: pytest.MonkeyPatch, tmp_path: Path) -> None:
    default: Final[Path] = tmp_path / "default"
    without_pipx_home.setattr(paths, "FALLBACK_PIPX_HOMES", [tmp_path / "absent"])
    without_pipx_home.setattr(paths, "DEFAULT_PIPX_HOME", default)
    CTX.make_local()

    assert (CTX.home, CTX.venv_cache, CTX.logs) == (
        default,
        user_cache_path("pipx"),
        user_log_path("pipx"),
    )


@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    "value",
    [pytest.param("", id="empty"), pytest.param("   ", id="blank"), pytest.param("\t", id="tab")],
)
def test_context_treats_blank_home_as_unset(without_pipx_home: pytest.MonkeyPatch, tmp_path: Path, value: str) -> None:
    default: Final[Path] = tmp_path / "default"
    without_pipx_home.setattr(paths, "FALLBACK_PIPX_HOMES", [tmp_path / "absent"])
    without_pipx_home.setattr(paths, "DEFAULT_PIPX_HOME", default)
    without_pipx_home.setenv("PIPX_HOME", value)
    without_pipx_home.setenv("PIPX_BIN_DIR", value)
    without_pipx_home.setattr(paths, "OVERRIDE_PIPX_BIN_DIR", None)
    CTX.make_local()

    assert CTX.home == default
    assert CTX.bin_dir == paths.DEFAULT_PIPX_BIN_DIR.resolve()
    assert paths.get_expanded_environ("PIPX_HOME") is None


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_context_honors_xdg_cache_home(without_pipx_home: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache: Final[Path] = tmp_path / "xdg-cache"
    without_pipx_home.setattr(paths, "FALLBACK_PIPX_HOMES", [tmp_path / "absent"])
    without_pipx_home.setenv("XDG_CACHE_HOME", str(cache))
    CTX.make_local()

    assert CTX.venv_cache == cache / "pipx"


@pytest.fixture
def actions_passwd_home(without_pipx_home: pytest.MonkeyPatch, tmp_path: Path, mocker: MockerFixture) -> Path:
    import pwd  # ruff:ignore[import-outside-top-level]  # Linux-only fixture

    without_pipx_home.setenv("HOME", "/github/home")
    without_pipx_home.setenv("GITHUB_ACTIONS", "true")
    for name in ("PIPX_BIN_DIR", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        without_pipx_home.delenv(name, raising=False)
    for name in ("OVERRIDE_PIPX_BIN_DIR", "OVERRIDE_PIPX_MAN_DIR", "OVERRIDE_PIPX_COMPLETION_DIR"):
        without_pipx_home.setattr(paths, name, None)
    default_home = tmp_path / "default"
    without_pipx_home.setattr(paths, "DEFAULT_PIPX_HOME", default_home)
    without_pipx_home.setattr(paths, "FALLBACK_PIPX_HOMES", [tmp_path / "legacy"])
    without_pipx_home.setattr(os, "geteuid", mocker.create_autospec(os.geteuid, return_value=0))
    (passwd_home := tmp_path / "root").mkdir()
    without_pipx_home.setattr(
        pwd,
        "getpwuid",
        mocker.create_autospec(
            pwd.getpwuid, return_value=pwd.struct_passwd(("root", "x", 0, 0, "", str(passwd_home), "/bin/sh"))
        ),
    )
    without_pipx_home.setattr(
        package_specifier,
        "changeable_by_others",
        mocker.create_autospec(package_specifier.changeable_by_others, side_effect={default_home: default_home}.get),
    )
    return passwd_home


@ONLY_LINUX
def test_actions_uses_account_home_before_logging(
    actions_passwd_home: Path, without_pipx_home: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    without_pipx_home.setenv("PIPX_BIN_DIR", str(tmp_path / "usr-bin"))
    CTX.make_local()

    assert not run_pipx_cli(["environment", "--value", "PIPX_HOME"])

    home = actions_passwd_home / ".pipx-github-actions"
    assert (
        capsys.readouterr().out.strip(),
        CTX.bin_dir,
        CTX.man_dir,
        CTX.completion_dir,
        CTX.logs,
        CTX.venv_cache,
        CTX.trash,
        CTX.logs.is_dir(),
    ) == (
        str(home),
        tmp_path / "usr-bin",
        home / "man",
        home / "share",
        home / "logs",
        home / ".cache",
        home / ".trash",
        True,
    )


@ONLY_LINUX
def test_actions_reports_selected_home_in_help(actions_passwd_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    CTX.make_local()
    with pytest.raises(SystemExit) as exit_info:
        run_pipx_cli(["--help"])

    assert exit_info.value.code == 0
    assert str(actions_passwd_home / ".pipx-github-actions" / "venvs") in capsys.readouterr().out


@ONLY_LINUX
@pytest.mark.usefixtures("actions_passwd_home")
@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("GITHUB_ACTIONS", "false", id="outside-actions"),
        pytest.param("HOME", "/home/root", id="ordinary-home"),
        pytest.param("XDG_CACHE_HOME", "custom-cache", id="xdg"),
        pytest.param("PIPX_HOME", "custom-pipx", id="explicit-pipx-home"),
    ],
)
def test_actions_respects_nonalternate_paths(without_pipx_home: pytest.MonkeyPatch, name: str, value: str) -> None:
    without_pipx_home.setenv(name, value)
    CTX.make_local()

    home = CTX.home
    CTX.select_actions_home()

    assert CTX.home == home


@ONLY_LINUX
@pytest.mark.usefixtures("actions_passwd_home")
@pytest.mark.parametrize("dirname", [pytest.param("default", id="default"), pytest.param("legacy", id="legacy")])
def test_actions_keeps_existing_stores(tmp_path: Path, dirname: str) -> None:
    (existing := tmp_path / dirname).mkdir()
    CTX.make_local()

    CTX.select_actions_home()

    assert CTX.home == existing


@ONLY_LINUX
@pytest.mark.usefixtures("actions_passwd_home")
def test_actions_keeps_trusted_home(without_pipx_home: pytest.MonkeyPatch) -> None:
    without_pipx_home.setattr(package_specifier, "changeable_by_others", lambda _path: None)
    CTX.make_local()

    home = CTX.home
    CTX.select_actions_home()

    assert CTX.home == home


@ONLY_LINUX
@pytest.mark.usefixtures("actions_passwd_home")
def test_actions_keeps_non_root_home(without_pipx_home: pytest.MonkeyPatch) -> None:
    without_pipx_home.setattr(os, "geteuid", lambda: 1001)
    CTX.make_local()

    home = CTX.home
    CTX.select_actions_home()

    assert CTX.home == home


@ONLY_LINUX
def test_actions_rejects_symlink_log_directory(actions_passwd_home: Path) -> None:
    (home := actions_passwd_home / ".pipx-github-actions").mkdir()
    (home / "logs").symlink_to(actions_passwd_home, target_is_directory=True)
    CTX.make_local()

    with pytest.raises(PipxError) as error:
        CTX.select_actions_home()

    assert error.value.raw_message == (
        f"Cannot use {home} for GitHub Actions because its home or log directory is a symlink."
    )


@ONLY_LINUX
def test_actions_global_ignores_local_fallback_error(
    actions_passwd_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home := actions_passwd_home / ".pipx-github-actions").mkdir()
    (home / "logs").symlink_to(actions_passwd_home, target_is_directory=True)
    CTX.make_local()

    assert not run_pipx_cli(["environment", "--global", "--value", "PIPX_HOME"])

    assert capsys.readouterr().out.strip() == str(tmp_path / "global" / "pipxhome")
