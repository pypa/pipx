from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
import userpath

from harness import run_pipx_cli
from pipx.commands import ensure_path as ensure_path_module
from pipx.constants import EXIT_CODE_OK, WINDOWS
from pipx.paths import CTX
from pipx.util import PipxError

if TYPE_CHECKING:
    from pytest_mock import MockerFixture, MockType

    from pipx.constants import ExitCode

_SKIP_GLOBAL_ON_WINDOWS: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    WINDOWS, reason="System-wide ensurepath is unavailable on Windows"
)


@pytest.fixture
def mock_userpath(mocker: MockerFixture) -> MockType:
    # Python 3.11 ignores dotted-key return values passed to create_autospec for module children.
    mocked: Final[MockType] = mocker.create_autospec(userpath)
    mocked.need_shell_restart.return_value = False
    mocked.in_current_path.return_value = False
    mocked.append.return_value = True
    mocked.prepend.return_value = True
    mocker.patch.object(ensure_path_module, "userpath", mocked)
    return mocked


def test_ensure_path_dry_run_does_not_append(mock_userpath: MockType, capsys: pytest.CaptureFixture[str]) -> None:
    location: Final[Path] = Path("/some/bin")
    path_added, _ = ensure_path_module.ensure_path(location, force=True, prepend=False, all_shells=False, dry_run=True)

    assert (path_added, mock_userpath.append.called, mock_userpath.prepend.called, capsys.readouterr().out) == (
        False,
        False,
        False,
        f"Would append {location} to the PATH environment variable.\n",
    )


def test_ensure_path_dry_run_reports_prepend(mock_userpath: MockType, capsys: pytest.CaptureFixture[str]) -> None:
    ensure_path_module.ensure_path(Path("/some/bin"), force=True, prepend=True, all_shells=False, dry_run=True)

    assert (mock_userpath.prepend.called, "Would prepend" in capsys.readouterr().out) == (False, True)


def test_ensure_path_non_dry_run_still_appends(
    mock_userpath: MockType, mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    location: Final[Path] = Path("/some/bin")

    ensure_path_module.ensure_path(location, force=True, prepend=False, all_shells=False, dry_run=False)

    assert (mock_userpath.append.call_args_list, "Success!" in capsys.readouterr().out) == (
        [mocker.call(str(location), "pipx", all_shells=False)],
        True,
    )


def test_ensure_pipx_paths_dry_run_footer(mock_userpath: MockType, capsys: pytest.CaptureFixture[str]) -> None:
    exit_code: Final[ExitCode] = ensure_path_module.ensure_pipx_paths(
        force=True, prepend=False, all_shells=False, dry_run=True, is_global=False
    )

    out: Final[str] = capsys.readouterr().out.lower()
    assert (exit_code, mock_userpath.append.called, "dry run" in out, "no changes were made" in out) == (
        EXIT_CODE_OK,
        False,
        True,
        True,
    )


@pytest.mark.parametrize("prepend", [pytest.param(False, id="append"), pytest.param(True, id="prepend")])
@pytest.mark.parametrize("in_path", [pytest.param(True, id="already-present"), pytest.param(False, id="failed-add")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_ensure_pipx_paths_reports_existing_paths(
    mock_userpath: MockType, capsys: pytest.CaptureFixture[str], *, prepend: bool, in_path: bool
) -> None:
    mock_userpath.in_current_path.return_value = in_path
    mock_userpath.append.return_value = False
    mock_userpath.prepend.return_value = False
    assert run_pipx_cli(["ensurepath", *["--prepend"] * prepend]) == EXIT_CODE_OK
    captured = capsys.readouterr()
    assert (
        "is already in PATH" in " ".join(captured.out.split()),
        "are already in PATH" in " ".join(captured.err.split()),
        mock_userpath.append.called,
        mock_userpath.prepend.called,
    ) == (in_path, in_path, not in_path and not prepend, not in_path and prepend)


@pytest.mark.parametrize(
    ("macos", "prepend", "expected"),
    [
        pytest.param(
            False,
            False,
            'case ":$PATH:" in *:/opt/pipx/bin:*) ;; *) export PATH="$PATH":/opt/pipx/bin ;; esac\n',
            id="linux-append",
        ),
        pytest.param(
            False,
            True,
            'case ":$PATH:" in *:/opt/pipx/bin:*) ;; *) export PATH=/opt/pipx/bin:"$PATH" ;; esac\n',
            id="linux-prepend",
        ),
        pytest.param(True, False, "/opt/pipx/bin\n", id="macos"),
    ],
)
@_SKIP_GLOBAL_ON_WINDOWS
def test_ensure_pipx_paths_global_updates_system_profile(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    tmp_path: Path,
    *,
    macos: bool,
    prepend: bool,
    expected: str,
) -> None:
    (config_file := tmp_path / "etc/profile.d/pipx.sh").parent.mkdir(parents=True)
    monkeypatch.setattr(type(CTX), "bin_dir", property(lambda _self: Path("/opt/pipx/bin")))
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    mocker.patch.object(ensure_path_module, "MACOS", macos)

    ensure_path_module.ensure_pipx_paths(force=False, prepend=prepend, all_shells=False, dry_run=False, is_global=True)

    assert config_file.read_text() == expected


@pytest.mark.parametrize(
    ("macos", "existing"),
    [
        pytest.param(False, "# site settings\nexport PIPX_GLOBAL_HOME=/srv/pipx\n", id="linux-foreign"),
        pytest.param(
            False,
            'case ":$PATH:" in *:/site/bin:*) ;; *) export PATH="$PATH":/site/bin:/site/sbin ;; esac\n',
            id="linux-similar-foreign-line",
        ),
        pytest.param(True, "/site/bin\n/other/bin\n", id="macos-foreign"),
    ],
)
@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_ensurepath_cli_global_keeps_foreign_file(
    mocker: MockerFixture, tmp_path: Path, capsys: pytest.CaptureFixture[str], macos: bool, existing: str
) -> None:
    (config_file := tmp_path / "pipx.sh").write_text(existing, encoding="utf-8")
    config_file.chmod(0o640)
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    mocker.patch.object(ensure_path_module, "MACOS", macos)

    assert (
        run_pipx_cli(["ensurepath", "--global"]),
        config_file.read_text(encoding="utf-8"),
        stat.S_IMODE(config_file.stat().st_mode),
        "pass --force to replace the file" in " ".join(capsys.readouterr().err.split()),
    ) == (1, existing, 0o640, True)


@pytest.fixture(params=[pytest.param(False, id="linux"), pytest.param(True, id="macos")])
def undecodable_config_file(request: pytest.FixtureRequest, mocker: MockerFixture, tmp_path: Path) -> Path:
    (config_file := tmp_path / "pipx.sh").write_bytes(b"/site/\xff\n")
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    mocker.patch.object(ensure_path_module, "MACOS", request.param)
    return config_file


@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_ensurepath_cli_global_keeps_undecodable_file(
    undecodable_config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        run_pipx_cli(["ensurepath", "--global"]),
        undecodable_config_file.read_bytes(),
        "pass --force to replace the file" in " ".join(capsys.readouterr().err.split()),
    ) == (1, b"/site/\xff\n", True)


@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_ensurepath_cli_global_force_replaces_undecodable_file(undecodable_config_file: Path) -> None:
    assert (
        run_pipx_cli(["ensurepath", "--global", "--force"]),
        str(CTX.bin_dir) in undecodable_config_file.read_text(encoding="utf-8"),
    ) == (EXIT_CODE_OK, True)


@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_ensurepath_cli_global_force_replaces_foreign_file(mocker: MockerFixture, tmp_path: Path) -> None:
    (config_file := tmp_path / "pipx.sh").write_text("/site/bin\n/other/bin\n", encoding="utf-8")
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    mocker.patch.object(ensure_path_module, "MACOS", True)

    assert (run_pipx_cli(["ensurepath", "--global", "--force"]), config_file.read_text(encoding="utf-8")) == (
        EXIT_CODE_OK,
        f"{CTX.bin_dir}\n",
    )


@pytest.mark.parametrize(
    ("macos", "prepend", "existing", "expected"),
    [
        pytest.param(
            False,
            True,
            """case ":$PATH:" in *:'/old dir/bin':*) ;; *) export PATH="$PATH":'/old dir/bin' ;; esac\n""",
            'case ":$PATH:" in *:/srv/pipx/bin:*) ;; *) export PATH=/srv/pipx/bin:"$PATH" ;; esac\n',
            id="linux",
        ),
        pytest.param(True, False, "/old/bin\n", "/srv/pipx/bin\n", id="macos"),
    ],
)
@_SKIP_GLOBAL_ON_WINDOWS
def test_ensure_pipx_paths_global_replaces_own_entry(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    tmp_path: Path,
    *,
    macos: bool,
    prepend: bool,
    existing: str,
    expected: str,
) -> None:
    (config_file := tmp_path / "pipx.sh").write_text(existing, encoding="utf-8")
    monkeypatch.setattr(type(CTX), "bin_dir", property(lambda _self: Path("/srv/pipx/bin")))
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    mocker.patch.object(ensure_path_module, "MACOS", macos)

    ensure_path_module.ensure_pipx_paths(force=False, prepend=prepend, all_shells=False, dry_run=False, is_global=True)

    assert config_file.read_text(encoding="utf-8") == expected


@_SKIP_GLOBAL_ON_WINDOWS
def test_ensure_pipx_paths_global_skips_userpath(
    mock_userpath: MockType, mocker: MockerFixture, tmp_path: Path
) -> None:
    config_file: Final[Path] = tmp_path / "pipx.sh"
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)

    ensure_path_module.ensure_pipx_paths(force=False, prepend=False, all_shells=False, dry_run=False, is_global=True)

    assert (mock_userpath.append.called, config_file.is_file()) == (False, True)


@_SKIP_GLOBAL_ON_WINDOWS
def test_ensure_pipx_paths_global_dry_run_does_not_write(
    mocker: MockerFixture, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_file: Final[Path] = tmp_path / "pipx.sh"
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)

    ensure_path_module.ensure_pipx_paths(force=False, prepend=False, all_shells=False, dry_run=True, is_global=True)

    # pipx wraps the message, so a long temp path moves the line break into the phrase
    assert (
        config_file.exists(),
        "no changes were made to the system PATH" in " ".join(capsys.readouterr().out.split()),
    ) == (False, True)


@_SKIP_GLOBAL_ON_WINDOWS
def test_ensure_pipx_paths_global_configuration_is_world_readable(mocker: MockerFixture, tmp_path: Path) -> None:
    config_file: Final[Path] = tmp_path / "pipx"
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    previous_umask: Final[int] = os.umask(0o077)
    try:
        ensure_path_module.ensure_pipx_paths(
            force=False, prepend=False, all_shells=False, dry_run=False, is_global=True
        )
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(config_file.stat().st_mode) == 0o644


@_SKIP_GLOBAL_ON_WINDOWS
def test_ensure_pipx_paths_global_reports_existing_configuration(
    mocker: MockerFixture, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (config_file := tmp_path / "pipx.sh").write_text(f"{CTX.bin_dir}\n")
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    mocker.patch.object(ensure_path_module, "MACOS", True)

    ensure_path_module.ensure_pipx_paths(force=False, prepend=False, all_shells=False, dry_run=False, is_global=True)

    # pipx wraps the message, so a long temp path moves the line break into the phrase
    assert "already in the system PATH" in " ".join(capsys.readouterr().out.split())


@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_ensurepath_cli_global_writes_system_configuration(mocker: MockerFixture, tmp_path: Path) -> None:
    config_file: Final[Path] = tmp_path / "pipx"
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)

    assert (run_pipx_cli(["ensurepath", "--global"]), config_file.exists()) == (EXIT_CODE_OK, True)


@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
@pytest.mark.parametrize(
    ("config_name", "action", "reason"),
    [
        pytest.param("profile.d/pipx.sh", "write", "No such file or directory", id="missing-parent"),
        pytest.param("", "read", "Is a directory", id="directory"),
    ],
)
def test_ensurepath_cli_global_reports_unusable_configuration(
    mocker: MockerFixture,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    config_name: str,
    action: str,
    reason: str,
) -> None:
    config_file: Final[Path] = tmp_path / config_name
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)

    assert (run_pipx_cli(["ensurepath", "--global"]), capsys.readouterr().err) == (
        1,
        (
            f"Cannot {action} the system PATH configuration at {config_file}: {reason}. Add {CTX.bin_dir} to PATH "
            "yourself.\n"
        ),
    )


@pytest.mark.parametrize(
    ("file_mode", "force", "action"),
    [pytest.param(0, False, "read", id="unreadable"), pytest.param(0o444, True, "write", id="read-only")],
)
@pytest.mark.parametrize(
    ("environment", "sudo"),
    [
        pytest.param({}, "sudo", id="default-folders"),
        pytest.param(
            {"PIPX_GLOBAL_HOME": "/opt/pipx", "PIPX_GLOBAL_BIN_DIR": "/opt/pipx/bin", "PIPX_GLOBAL_MAN_DIR": ""},
            "sudo --preserve-env=PIPX_GLOBAL_HOME,PIPX_GLOBAL_BIN_DIR",
            id="custom-folders",
        ),
    ],
)
@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.skipif(not WINDOWS and os.geteuid() == 0, reason="root ignores file permissions")
def test_ensure_pipx_paths_global_suggests_sudo_when_refused(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    tmp_path: Path,
    *,
    file_mode: int,
    force: bool,
    action: str,
    environment: dict[str, str],
    sudo: str,
) -> None:
    (config_file := tmp_path / "pipx.sh").write_text("", encoding="utf-8")
    config_file.chmod(file_mode)
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    monkeypatch.setattr(type(CTX), "bin_dir", property(lambda _self: Path("/opt/pipx/bin")))
    # an empty value counts as unset, which also hides whatever the shell running the tests exports
    names = ("PIPX_GLOBAL_HOME", "PIPX_GLOBAL_BIN_DIR", "PIPX_GLOBAL_MAN_DIR", "PIPX_GLOBAL_COMPLETION_DIR")
    mocker.patch.dict(os.environ, dict.fromkeys(names, "") | environment)

    with pytest.raises(PipxError) as error:
        ensure_path_module.ensure_pipx_paths(
            force=force, prepend=False, all_shells=False, dry_run=False, is_global=True
        )

    assert str(error.value) == (
        f"Cannot {action} the system PATH configuration at {config_file}: Permission denied. Run pipx with {sudo}, or "
        "add /opt/pipx/bin to PATH yourself."
    )


@_SKIP_GLOBAL_ON_WINDOWS
def test_ensure_pipx_paths_global_skips_sudo_for_an_immutable_file(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> None:
    config_file: Final[Path] = tmp_path / "pipx.sh"
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    monkeypatch.setattr(type(CTX), "bin_dir", property(lambda _self: Path("/opt/pipx/bin")))
    # chattr +i refuses the write with EPERM even for root
    mocker.patch.object(
        Path, "write_text", autospec=True, side_effect=PermissionError(errno.EPERM, "Operation not permitted")
    )

    with pytest.raises(PipxError) as error:
        ensure_path_module.ensure_pipx_paths(
            force=False, prepend=False, all_shells=False, dry_run=False, is_global=True
        )

    assert str(error.value) == (
        f"Cannot write the system PATH configuration at {config_file}: Operation not permitted. Add /opt/pipx/bin to "
        "PATH yourself."
    )


@pytest.fixture
def refused_mode_change(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, tmp_path: Path
) -> Path:
    (config_file := tmp_path / "pipx.sh").write_text("", encoding="utf-8")
    config_file.chmod(request.param)
    mocker.patch.object(ensure_path_module, "_GLOBAL_PATH_FILE", config_file)
    monkeypatch.setattr(type(CTX), "bin_dir", property(lambda _self: Path("/opt/pipx/bin")))
    # a file another account owns takes the write but not the mode change
    mocker.patch.object(
        Path, "chmod", autospec=True, side_effect=PermissionError(errno.EPERM, "Operation not permitted")
    )
    return config_file


@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.parametrize("refused_mode_change", [pytest.param(0o600, id="owner-only")], indirect=True)
def test_ensure_pipx_paths_global_reports_file_others_cannot_read(refused_mode_change: Path) -> None:
    with pytest.raises(PipxError) as error:
        ensure_path_module.ensure_pipx_paths(force=True, prepend=False, all_shells=False, dry_run=False, is_global=True)

    assert (str(error.value), "/opt/pipx/bin" in refused_mode_change.read_text(encoding="utf-8")) == (
        (
            f"Wrote /opt/pipx/bin to the system PATH configuration at {refused_mode_change}, but cannot let other "
            f"users read it: Operation not permitted. Run chmod 644 {refused_mode_change} as its owner."
        ),
        True,
    )


@_SKIP_GLOBAL_ON_WINDOWS
@pytest.mark.parametrize("refused_mode_change", [pytest.param(0o666, id="world-writable")], indirect=True)
def test_ensure_pipx_paths_global_accepts_file_everyone_can_read(refused_mode_change: Path) -> None:
    assert (
        ensure_path_module.ensure_pipx_paths(
            force=True, prepend=False, all_shells=False, dry_run=False, is_global=True
        ),
        "/opt/pipx/bin" in refused_mode_change.read_text(encoding="utf-8"),
    ) == (EXIT_CODE_OK, True)
