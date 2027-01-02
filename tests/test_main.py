from __future__ import annotations

import argparse
import contextlib
import errno
import importlib
import json
import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple, Protocol, TypedDict

import pytest
from docutils.core import publish_string
from docutils.writers.manpage import Writer

from harness import SKIP_IF_WINDOWS, current_log_file, run_pipx_cli
from package_info import PKG
from pipx import main, paths
from pipx.backends import registry
from pipx.main import (
    build_parser,
    get_command_parser,
    get_pip_args,
    package_is_path,
    parse_pipx_args,
    prog_name,
)
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.util import PipxError
from pipx.version import version

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_mock import MockerFixture, MockType

_ROOT: Final[Path] = Path(__file__).parents[1]
_MANPAGE_RST: Final[Path] = _ROOT / "docs" / "man" / "pipx.1.rst"
_SKIP_WITHOUT_PERMISSIONS: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind the current user"
)
_ENVIRONMENT_VALUE: Final[list[str]] = ["environment", "--value", "PIPX_HOME"]


@pytest.fixture
def exit_early(mocker: MockerFixture) -> MockType:
    # the real sys.exit would end the test run, so raise instead and let each test catch it
    return mocker.patch.object(sys, "exit", side_effect=ValueError("raised in test to exit early"), autospec=True)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        pytest.param(["--help"], "usage: pipx", id="help-flag"),
        pytest.param(["help"], "usage: pipx", id="help-command"),
        pytest.param(["help", "install"], "usage: pipx install", id="help-for-subcommand"),
    ],
)
def test_help_text(exit_early: MockType, capsys: pytest.CaptureFixture[str], argv: list[str], expected: str) -> None:
    with pytest.raises(ValueError, match="raised in test to exit early"):
        run_pipx_cli(argv)

    exit_early.assert_called_with(0)
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize(
    ("folder", "encoding"),
    [
        pytest.param("Jos\N{LATIN SMALL LETTER E WITH ACUTE}", "cp1252", id="fits-code-page"),
        pytest.param("\N{LATIN CAPITAL LETTER L WITH STROKE}ukasz", "utf-8", id="outside-code-page"),
    ],
)
@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["environment", "--value", "PIPX_HOME"], id="environment-value"),
        pytest.param(["cache", "dir"], id="cache-dir"),
        pytest.param(["interpreter", "list"], id="interpreter-list"),
        pytest.param(["--help"], id="help"),
    ],
)
def test_redirected_output_keeps_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], folder: str, encoding: str
) -> None:
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_HOME", tmp_path / folder)
    CTX.make_local()
    monkeypatch.setattr(sys, "stdout", TextIOWrapper(output := BytesIO(), encoding="cp1252"))

    with contextlib.suppress(SystemExit):  # argparse exits after printing the help
        run_pipx_cli(argv)
    sys.stdout.flush()

    assert str(tmp_path / folder) in output.getvalue().decode(encoding)


@pytest.mark.parametrize("name", ["UV_CACHE_DIR", "PIPX_GLOBAL_HOME", "PIPX_GLOBAL_BIN_DIR"])
def test_redirected_environment_path(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    folder = "/\N{LATIN CAPITAL LETTER L WITH STROKE}ukasz/cache"
    monkeypatch.setenv(name, folder)
    monkeypatch.setattr(sys, "stdout", TextIOWrapper(output := BytesIO(), encoding="cp1252"))

    assert run_pipx_cli(["environment", "--value", name]) == 0
    sys.stdout.flush()
    assert output.getvalue().decode().splitlines() == [folder]


def test_redirected_uv_binary_from_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> None:
    uv_dir = tmp_path / "\N{LATIN CAPITAL LETTER L WITH STROKE}ukasz"
    monkeypatch.setenv("PATH", f"{uv_dir}{os.pathsep}{os.environ['PATH']}")
    mocker.patch.object(
        importlib.import_module("pipx.commands.environment"),
        "find_uv_binary",
        autospec=True,
        return_value=(uv_dir / "uv", "path"),
    )
    monkeypatch.setattr(sys, "stdout", TextIOWrapper(output := BytesIO(), encoding="cp1252"))

    assert run_pipx_cli(["environment", "--value", "PIPX_UV_BINARY"]) == 0
    sys.stdout.flush()
    assert output.getvalue().decode().splitlines() == [str(uv_dir / "uv")]


@SKIP_IF_WINDOWS
def test_version_with_cyclic_completion_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (loop := tmp_path / "loop").symlink_to("loop")
    monkeypatch.setenv("PIPX_COMPLETION_DIR", str(loop))
    CTX.make_local()

    with pytest.raises(SystemExit) as exc:
        run_pipx_cli(["--version"])
    assert exc.value.code == 0


def test_version(exit_early: MockType, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ValueError, match="raised in test to exit early"):
        run_pipx_cli(["--version"])

    exit_early.assert_called_with(0)
    assert version in capsys.readouterr().out.strip()


@pytest.mark.parametrize(
    ("argv", "executable", "expected"),
    [
        pytest.param("/usr/bin/pipx", "", "pipx", id="installed-script"),
        pytest.param("__main__.py", "/usr/bin/python", "/usr/bin/python -m pipx", id="module-invocation"),
    ],
)
def test_prog_name(mocker: MockerFixture, argv: str, executable: str, expected: str) -> None:
    mocker.patch.object(sys, "argv", [argv])
    mocker.patch.object(sys, "executable", executable)
    assert prog_name() == expected


@pytest.mark.parametrize(
    ("start", "pipx_copies", "expected"),
    [
        pytest.param(["launcher"], [], (0, ""), id="console-script"),
        pytest.param(["-m", "pipx"], [], (0, ""), id="module"),
        pytest.param(["-m", "pipx"], ["pipx"], (1, "shadowed"), id="module-found-in-working-directory"),
    ],
)
def test_startup_drops_search_path_entry_python_adds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: list[str], pipx_copies: list[str], expected: tuple[int, str]
) -> None:
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    (tmp_path / "launcher").write_text("import sys\nfrom pipx.__main__ import cli\nsys.exit(cli())\n")
    (tmp_path / "platformdirs.py").write_text("raise SystemExit('shadowed')\n")
    for copy in pipx_copies:
        shutil.copytree(Path(main.__file__).parent, tmp_path / copy)

    result = subprocess.run(
        [sys.executable, *start, "environment", "--value", "PIPX_BIN_DIR"],
        check=False,
        capture_output=True,
        cwd=tmp_path,
        text=True,
    )

    assert (result.returncode, result.stderr.strip()) == expected


@SKIP_IF_WINDOWS
def test_module_starts_in_removed_working_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    start: Final[str] = "os.execv(sys.executable, [sys.executable, '-m', 'pipx', '--version'])"

    result = subprocess.run(
        [sys.executable, "-c", f"import os, sys; os.rmdir(os.getcwd()); {start}"],
        check=False,
        capture_output=True,
        cwd=tmp_path,
        text=True,
    )

    assert (result.returncode, result.stdout.strip()) == (0, version)


@pytest.mark.parametrize(
    "target",
    [
        pytest.param(["-m", "pipx.main"], id="module"),
        pytest.param([str(main.__file__)], id="file"),
    ],
)
def test_main_entrypoints_show_help(target: list[str]) -> None:
    result = subprocess.run([sys.executable, *target, "--help"], check=False, capture_output=True, text=True)

    assert (result.returncode, result.stdout.startswith("usage: main.py "), result.stderr) == (0, True, "")


@pytest.mark.usefixtures("pipx_temp_env")
def test_main_file_dispatches_with_package_context(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", [str(main.__file__), "environment", "--value", "PIPX_HOME"])
    monkeypatch.setattr(sys, "path", list(sys.path))

    with pytest.raises(SystemExit) as exit_code:
        runpy.run_path(str(main.__file__), run_name="__main__")

    assert (exit_code.value.code, capsys.readouterr().out.strip()) == (0, str(CTX.home))


def test_build_parser_uses_pipx_in_subcommand_help(mocker: MockerFixture, capsys: pytest.CaptureFixture[str]) -> None:
    mocker.patch.object(sys, "argv", ["sphinx-build"])
    parser: Final[argparse.ArgumentParser] = build_parser()

    with pytest.raises(SystemExit) as sys_exit:
        parser.parse_args(["run", "--help"])

    assert sys_exit.value.code == 0
    assert capsys.readouterr().out.startswith("usage: pipx run ")


_TEST_RUN_HELP_PRINTS_USAGE_PREFIX_ONCE_IN_COLOR_PATTERN: Final[re.Pattern[str]] = re.compile(r"\x1b\[[0-9;]*m")


@pytest.mark.usefixtures("exit_early")
def test_run_help_prints_usage_prefix_once_in_color(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("PYTHON_COLORS", raising=False)

    with pytest.raises(ValueError, match="raised in test to exit early"):
        run_pipx_cli(["run", "--help"])

    assert (
        _TEST_RUN_HELP_PRINTS_USAGE_PREFIX_ONCE_IN_COLOR_PATTERN.sub("", capsys.readouterr().out).count("usage:") == 1
    )


@pytest.mark.parametrize("flag", [pytest.param("-qqq", id="quiet"), pytest.param("-vvvv", id="verbose")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_limit_verbosity(flag: str) -> None:
    assert not run_pipx_cli(["list", flag])


def test_all_subcommands_have_func_registered() -> None:
    assert [
        name for name, subparser in _subparsers(get_command_parser()) if not callable(subparser.get_default("func"))
    ] == []


def _subparsers(parser: argparse.ArgumentParser) -> Iterator[tuple[str, argparse.ArgumentParser]]:
    for action in parser._actions:  # ruff:ignore[private-member-access]  # argparse has no public subparser API
        if isinstance(action, argparse._SubParsersAction):  # ruff:ignore[private-member-access]  # argparse has no public subparser API
            for name, subparser in action.choices.items():
                yield name, subparser
                yield from _subparsers(subparser)


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["install", "pycowsay"], id="install"),
        pytest.param(["inject", "pycowsay", "black"], id="inject"),
        pytest.param(["uninject", "pycowsay", "black"], id="uninject"),
        pytest.param(["expose", "pycowsay"], id="expose"),
        pytest.param(["unexpose", "pycowsay"], id="unexpose"),
        pytest.param(["pin", "pycowsay"], id="pin"),
        pytest.param(["unpin", "pycowsay"], id="unpin"),
        pytest.param(["upgrade", "pycowsay"], id="upgrade"),
        pytest.param(["upgrade-all"], id="upgrade-all"),
        pytest.param(["uninstall", "pycowsay"], id="uninstall"),
        pytest.param(["uninstall-all"], id="uninstall-all"),
        pytest.param(["health"], id="health"),
        pytest.param(["repair"], id="repair"),
        pytest.param(["list"], id="list"),
    ],
)
def test_operation_commands_accept_output_format(argv: list[str]) -> None:
    parser: Final[argparse.ArgumentParser] = get_command_parser()

    args: Final[argparse.Namespace] = parse_pipx_args(parser, [*argv, "--output", "json"])

    assert args.output == "json"


def test_manpage_matches_parser(tmp_path: Path) -> None:
    generated: Final[Path] = tmp_path / "pipx.1.rst"
    subprocess.run([sys.executable, str(_ROOT / "scripts" / "generate_man.py"), str(generated)], check=True)
    assert _MANPAGE_RST.read_bytes() == generated.read_bytes()


_TEST_MANPAGE_SECTIONS_PATTERN: Final[re.Pattern[str]] = re.compile(r"^\.SH (.+)$", re.MULTILINE)


def test_manpage_sections(manpage_troff: bytes) -> None:
    assert _TEST_MANPAGE_SECTIONS_PATTERN.findall(manpage_troff.decode()) == [
        "Name",
        "SYNOPSIS",
        "DESCRIPTION",
        "COMMANDS",
        "GLOBAL OPTIONS",
        "ENVIRONMENT VARIABLES",
        "SEE ALSO",
        "AUTHORS",
    ]


_TEST_MANPAGE_HEADER_PATTERN: Final[re.Pattern[str]] = re.compile(r'^\.TH "pipx" "1" .* "User Commands"$', re.MULTILINE)


def test_manpage_header(manpage_troff: bytes) -> None:
    assert _TEST_MANPAGE_HEADER_PATTERN.search(manpage_troff.decode())


_RENDERED_PATTERN: Final[re.Pattern[str]] = re.compile(r".\x08")


@pytest.mark.timeout(60)  # man printed nothing for 5 s on a busy Linux CI runner
def test_manpage_renders(man: str, manpage_troff: bytes, tmp_path: Path) -> None:
    (manpage := tmp_path / "pipx.1").write_bytes(manpage_troff)
    result = subprocess.run(
        [man, str(manpage)],
        capture_output=True,
        text=True,
        env=os.environ | {"COLUMNS": "200", "MANPAGER": "cat", "PAGER": "cat"},
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=30,
    )
    rendered: Final[str] = _RENDERED_PATTERN.sub("", result.stdout)
    assert (result.returncode, "pipx" in rendered.lower(), "SYNOPSIS" in rendered) == (0, True, True)


@pytest.fixture
def man() -> str:
    if (executable := shutil.which("man")) is None:
        pytest.skip("man is not installed")
    return executable


@pytest.fixture
def manpage_troff() -> bytes:
    source: Final[str] = "\n".join(
        line for line in _MANPAGE_RST.read_text(encoding="utf-8").splitlines() if line.strip() != ":orphan:"
    )
    return publish_string(source, writer=Writer(), settings_overrides={"report_level": 5})


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["inject", "ansible-core", "--force", "ansible"], id="flag-before-dependency"),
        pytest.param(["inject", "ansible-core", "ansible", "--force"], id="flag-after-dependency"),
    ],
)
def test_inject_accepts_force_before_or_after_dependency(argv: list[str]) -> None:
    args: Final[argparse.Namespace] = parse_pipx_args(get_command_parser(), argv)

    assert (args.package, args.dependencies, args.force) == ("ansible-core", ["ansible"], True)


def test_package_is_path_ignores_existing_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "commit-check").mkdir()

    # regression for #1778: a directory sharing the package name is not a path spec, so this must not raise
    package_is_path("commit-check")


@pytest.mark.usefixtures("pipx_temp_env")
def test_package_is_path_rejects_forward_slash(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["uninstall", "namespace/package"])
    assert "'namespace/package' looks like a path" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("env", "exit_code", "expected"),
    [
        pytest.param((True, "garbage", None), 1, "PIPX_FETCH_PYTHON must be unset", id="invalid-value"),
        pytest.param((False, "missing", "1"), 1, "Setting both", id="both-env-vars"),
        pytest.param((False, None, "1"), 0, "PIPX_FETCH_MISSING_PYTHON is deprecated", id="deprecated-env-warning"),
    ],
)
def test_cli_reports_fetch_python_env(
    fetch_python_env: _FetchPythonEnv,
    capsys: pytest.CaptureFixture[str],
    env: tuple[bool, str | None, str | None],
    exit_code: int,
    expected: str,
) -> None:
    fetch_python_env(*env)

    assert (run_pipx_cli(_ENVIRONMENT_VALUE), expected in capsys.readouterr().err) == (exit_code, True)


def test_cli_accepts_unset_fetch_python_env(fetch_python_env: _FetchPythonEnv) -> None:
    fetch_python_env(False, None, None)

    assert run_pipx_cli(_ENVIRONMENT_VALUE) == 0


@pytest.mark.usefixtures("pipx_temp_env")
def test_cli_wraps_missing_interpreter_for_stdout(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    monkeypatch.setenv("COLUMNS", "invalid")
    mocker.patch.object(
        os,
        "get_terminal_size",
        autospec=True,
        side_effect=lambda fd: os.terminal_size((240 if fd == sys.stdout.fileno() else 40, 24)),
    )
    interpreter = "./missing/interpreters/this-python-executable-does-not-exist"

    assert run_pipx_cli(["install", "--fetch-python=never", "--python", interpreter, "pycowsay"]) == 1

    assert f"'{interpreter}'" in capfd.readouterr().out


class _FetchPythonEnv(Protocol):
    def __call__(self, invalid: bool, fetch_python_raw: str | None, missing_raw: str | None) -> None: ...


@pytest.fixture
def fetch_python_env(monkeypatch: pytest.MonkeyPatch) -> _FetchPythonEnv:
    # pipx reads these variables at import, so patch the values main parsed from them
    def apply(invalid: bool, fetch_python_raw: str | None, missing_raw: str | None) -> None:
        monkeypatch.setattr(main, "_FETCH_PYTHON_INVALID", invalid)
        monkeypatch.setattr(main, "_FETCH_PYTHON_RAW", fetch_python_raw)
        monkeypatch.setattr(main, "_FETCH_MISSING_PYTHON_RAW", missing_raw)

    return apply


def test_cli_rejects_invalid_env_cooldown(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(main, "_COOLDOWN_INVALID", True)
    monkeypatch.setattr(main, "_COOLDOWN_RAW", "garbage")

    assert run_pipx_cli(["list"])

    assert "PIPX_COOLDOWN must be unset or a non-negative integer, got 'garbage'." in capsys.readouterr().err


@pytest.mark.usefixtures("exit_early")
def test_deprecated_fetch_missing_python_silent_under_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ValueError, match="raised in test to exit early"):
        run_pipx_cli(["install", "--fetch-missing-python", "--help"])

    assert "--fetch-missing-python is deprecated" not in capsys.readouterr().err


@pytest.mark.parametrize("windows", [pytest.param(True, id="windows"), pytest.param(False, id="posix")])
@pytest.mark.parametrize(
    ("pip_args", "expected"),
    [
        pytest.param("--no-deps", ["--no-deps"], id="bare"),
        pytest.param("'--no-deps --pre'", ["--no-deps", "--pre"], id="wrapped-value"),
        pytest.param("--find-links '/opt/foo bar'", ["--find-links", "/opt/foo bar"], id="quoted-path"),
        pytest.param('--find-links "/opt/foo bar"', ["--find-links", "/opt/foo bar"], id="double-quoted-path"),
        pytest.param(
            "'--find-links=/opt/foo bar' '--constraint=/opt/c d.txt'",
            ["--find-links=/opt/foo bar", "--constraint=/opt/c d.txt"],
            id="two-quoted-arguments",
        ),
    ],
)
def test_get_pip_args_quoting(mocker: MockerFixture, windows: bool, pip_args: str, expected: list[str]) -> None:
    mocker.patch.object(main, "WINDOWS", windows)

    assert get_pip_args(argparse.Namespace(pip_args=pip_args)) == expected


def test_get_pip_args_keeps_windows_path_separator(mocker: MockerFixture) -> None:
    mocker.patch.object(main, "WINDOWS", True)

    assert get_pip_args(argparse.Namespace(pip_args=r"'--no-index --find-links=D:\TEST\DIR'")) == [
        "--no-index",
        r"--find-links=D:\TEST\DIR",
    ]


def test_get_pip_args_honours_posix_escape(mocker: MockerFixture) -> None:
    mocker.patch.object(main, "WINDOWS", False)

    assert get_pip_args(argparse.Namespace(pip_args="--find-links /opt/foo\\ bar")) == ["--find-links", "/opt/foo bar"]


def test_get_pip_args_rejects_unclosed_quote() -> None:
    with pytest.raises(PipxError, match="invalid pip arguments: No closing quotation"):
        get_pip_args(argparse.Namespace(pip_args="--find-links '/opt/foo bar"))


def test_get_pip_args_forwards_index_url() -> None:
    assert get_pip_args(argparse.Namespace(index_url="https://example.com/simple")) == [
        "--index-url",
        "https://example.com/simple",
    ]


@pytest.mark.parametrize("index_url", [pytest.param("", id="empty"), pytest.param("  ", id="whitespace")])
def test_get_pip_args_rejects_empty_index_url(index_url: str) -> None:
    with pytest.raises(PipxError, match="--index-url is empty"):
        get_pip_args(argparse.Namespace(index_url=index_url))


@pytest.mark.parametrize(
    ("pip_args", "option"),
    [
        pytest.param("--index-url=", "--index-url", id="index-url-attached"),
        pytest.param("--index-url ''", "--index-url", id="index-url-separate"),
        pytest.param("-i=", "-i", id="short-attached"),
        pytest.param("-i '  '", "-i", id="short-whitespace"),
        pytest.param("--default-index=", "--default-index", id="default-index"),
        pytest.param("--index=", "--index", id="index"),
        pytest.param("--pre --extra-index-url=", "--extra-index-url", id="extra-index-url"),
    ],
)
def test_get_pip_args_rejects_empty_index_in_pip_args(pip_args: str, option: str) -> None:
    with pytest.raises(PipxError, match=f"^{option} is empty"):
        get_pip_args(argparse.Namespace(pip_args=pip_args))


@pytest.mark.parametrize(
    ("pip_args", "option"),
    [
        pytest.param("--find-links=", "--find-links", id="find-links"),
        pytest.param("-qf=", "-f", id="short-attached"),
        pytest.param("--project ' '", "--project", id="uv-project"),
    ],
)
def test_get_pip_args_rejects_empty_path(pip_args: str, option: str) -> None:
    with pytest.raises(PipxError, match=f"^{option} is empty"):
        get_pip_args(argparse.Namespace(pip_args=pip_args))


@pytest.mark.parametrize(
    "pip_args",
    [
        pytest.param("--index-url", id="missing-value"),
        pytest.param("-ihttps://example.com/simple", id="short-joined"),
        pytest.param("--index-url https://example.com/simple", id="separate"),
    ],
)
def test_get_pip_args_keeps_non_empty_index_in_pip_args(pip_args: str) -> None:
    assert get_pip_args(argparse.Namespace(pip_args=pip_args)) == pip_args.split()


_LOCAL: Final[pytest.ParameterSet] = pytest.param("OVERRIDE_PIPX_HOME", [], id="local")
_GLOBAL: Final[pytest.ParameterSet] = pytest.param("OVERRIDE_PIPX_GLOBAL_HOME", ["--global"], id="global")
_LOCKED_USER_LOG_DIR: Final[pytest.ParameterSet] = pytest.param("locked/logs", id="locked-logs")
# an empty value counts as unset, which also hides whatever the shell running the tests exports
_GLOBAL_FOLDER_VARIABLES: Final[tuple[str, ...]] = (
    "PIPX_GLOBAL_HOME",
    "PIPX_GLOBAL_BIN_DIR",
    "PIPX_GLOBAL_MAN_DIR",
    "PIPX_GLOBAL_COMPLETION_DIR",
)


@_SKIP_WITHOUT_PERMISSIONS
@pytest.mark.parametrize("command", [pytest.param("environment", id="environment"), pytest.param("list", id="list")])
@pytest.mark.parametrize(("locked_home", "flags"), [_LOCAL, _GLOBAL], indirect=["locked_home"])
def test_read_only_command_runs_without_writable_home(locked_home: Path, flags: list[str], command: str) -> None:
    del locked_home
    assert run_pipx_cli([command, *flags]) == 0


@_SKIP_WITHOUT_PERMISSIONS
@pytest.mark.parametrize("user_log_dir", [_LOCKED_USER_LOG_DIR], indirect=True)
@pytest.mark.parametrize(("locked_home", "flags"), [_LOCAL, _GLOBAL], indirect=["locked_home"])
def test_environment_without_log(locked_home: Path, flags: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli([*_ENVIRONMENT_VALUE, *flags]) == 0
    assert (capsys.readouterr().out, CTX.log_file) == (f"{locked_home}\n", None)


@_SKIP_WITHOUT_PERMISSIONS
@pytest.mark.parametrize("user_log_dir", [_LOCKED_USER_LOG_DIR], indirect=True)
@pytest.mark.parametrize(("locked_home", "flags"), [_LOCAL, _GLOBAL], indirect=["locked_home"])
def test_list_without_log(locked_home: Path, flags: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    del locked_home
    assert run_pipx_cli(["list", *flags]) == 0
    assert "nothing has been installed with pipx" in capsys.readouterr().err
    assert CTX.log_file is None


@_SKIP_WITHOUT_PERMISSIONS
@pytest.mark.parametrize("user_log_dir", [_LOCKED_USER_LOG_DIR], indirect=True)
@pytest.mark.parametrize(
    ("locked_home", "flags", "fix"),
    [
        pytest.param(
            *_LOCAL.values, "point PIPX_HOME, PIPX_BIN_DIR and PIPX_MAN_DIR at writable directories", id="local"
        ),
        pytest.param(
            *_GLOBAL.values,
            "run pipx with sudo, or point PIPX_GLOBAL_HOME, PIPX_GLOBAL_BIN_DIR and PIPX_GLOBAL_MAN_DIR at writable"
            " directories",
            id="global",
        ),
    ],
    indirect=["locked_home"],
)
def test_unwritable_log_directory_reports_error(
    locked_home: Path,
    user_log_dir: Path,
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
    *,
    flags: list[str],
    fix: str,
) -> None:
    del locked_home
    mocker.patch.dict(os.environ, dict.fromkeys(_GLOBAL_FOLDER_VARIABLES, ""))

    assert (run_pipx_cli(["install", *flags, "pycowsay"]), capsys.readouterr().err) == (
        1,
        f"Cannot open the pipx log at {user_log_dir}: Permission denied; {fix}.\n",
    )


@_SKIP_WITHOUT_PERMISSIONS
@pytest.mark.parametrize(
    ("locked_home", "flags", "environment", "fix"),
    [
        pytest.param(
            *_LOCAL.values, {}, "point PIPX_HOME, PIPX_BIN_DIR and PIPX_MAN_DIR at writable directories", id="local"
        ),
        pytest.param(
            *_GLOBAL.values,
            {},
            "run pipx with sudo, or point PIPX_GLOBAL_HOME, PIPX_GLOBAL_BIN_DIR and PIPX_GLOBAL_MAN_DIR at writable"
            " directories",
            id="global",
        ),
        pytest.param(
            *_GLOBAL.values,
            {"PIPX_GLOBAL_HOME": "/srv/pipx", "PIPX_GLOBAL_BIN_DIR": " ", "PIPX_GLOBAL_MAN_DIR": "/srv/man"},
            "run pipx with sudo --preserve-env=PIPX_GLOBAL_HOME,PIPX_GLOBAL_MAN_DIR, or point PIPX_GLOBAL_HOME,"
            " PIPX_GLOBAL_BIN_DIR and PIPX_GLOBAL_MAN_DIR at writable directories",
            id="global-custom-folders",
        ),
    ],
    indirect=["locked_home"],
)
def test_unwritable_home_reports_error(
    locked_home: Path,
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
    *,
    flags: list[str],
    environment: dict[str, str],
    fix: str,
) -> None:
    mocker.patch.dict(os.environ, dict.fromkeys(_GLOBAL_FOLDER_VARIABLES, "") | environment)

    assert (run_pipx_cli(["install", *flags, "pycowsay"]), capsys.readouterr().err) == (
        1,
        f"Cannot create {locked_home}: Permission denied; {fix}.\n",
    )


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env")
def test_global_home_forbidden_even_for_root_skips_sudo(
    capsys: pytest.CaptureFixture[str], mocker: MockerFixture
) -> None:
    mocker.patch.dict(os.environ, dict.fromkeys(_GLOBAL_FOLDER_VARIABLES, "") | {"PIPX_GLOBAL_HOME": "/srv/pipx"})
    mocker.patch.object(
        main,
        "mkdir",
        autospec=True,
        side_effect=PermissionError(errno.EPERM, "Operation not permitted", "/srv/pipx/venvs"),
    )

    assert (run_pipx_cli(["install", "--global", "pycowsay"]), capsys.readouterr().err) == (
        1,
        (
            "Cannot create /srv/pipx/venvs: Operation not permitted; point PIPX_GLOBAL_HOME, PIPX_GLOBAL_BIN_DIR and"
            " PIPX_GLOBAL_MAN_DIR at writable directories.\n"
        ),
    )


@pytest.mark.parametrize("relative_path", [pytest.param(".", id="home"), pytest.param("venvs", id="venvs")])
def test_file_blocks_install(relative_path: str, capsys: pytest.CaptureFixture[str]) -> None:
    file = CTX.venvs.parent / relative_path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("keep me", encoding="utf-8")

    assert run_pipx_cli(["install", "pycowsay"]) == 1

    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert stderr.startswith((f"Cannot create {file}:", f"Cannot create {CTX.venvs}:"))
    assert "move the file blocking the directory" in stderr
    assert file.read_text(encoding="utf-8") == "keep me"


def test_list_with_file_blocking_home(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    home = CTX.venvs.parent
    home.parent.mkdir(parents=True, exist_ok=True)
    home.touch()

    assert run_pipx_cli(["list", "--json"]) == 0

    assert json.loads(capsys.readouterr().out)["venvs"] == {}
    assert CTX.log_file in (tmp_path / "fallback_logs").glob("cmd_*.log")


def test_prune_without_writable_cache_tags(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    mocker.patch.object(Path, "write_text", autospec=True, side_effect=PermissionError)

    assert run_pipx_cli(["interpreter", "prune", "--output", "json"]) == 0

    stdout, stderr = capsys.readouterr()
    assert not stderr
    assert json.loads(stdout)["data"] == {"interpreters": [], "removed": [], "upgraded": []}


def test_file_blocks_fallback_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    CTX.logs.parent.mkdir(parents=True)
    CTX.logs.touch()
    fallback = tmp_path / "fallback_logs"
    fallback.touch()

    assert run_pipx_cli(["install", "--output", "json", "pycowsay"]) == 1

    stdout, stderr = capsys.readouterr()
    assert not stderr
    (error,) = json.loads(stdout)["errors"]
    assert error["code"] == "pipx_error"
    assert error["message"].startswith(f"Cannot open the pipx log at {fallback}:")
    assert "move the file blocking the directory" in error["message"]


@pytest.fixture
def user_log_dir(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return tmp_path / getattr(request, "param", "logs")


@pytest.fixture
def locked_home(
    request: pytest.FixtureRequest,
    pipx_temp_env: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    *,
    user_log_dir: Path,
) -> Iterator[Path]:
    del pipx_temp_env
    # the log file falls back to the user log directory, keep it inside the test
    mocker.patch("platformdirs.user_log_path", autospec=True, return_value=user_log_dir)
    (locked := tmp_path / "locked").mkdir(mode=0o500)
    monkeypatch.setattr(paths, request.param, home := locked / "pipx")
    CTX.make_local()
    yield home
    locked.chmod(0o700)


@pytest.fixture
def json_install_verbose(pipx_temp_env: None, capsys: pytest.CaptureFixture[str]) -> pytest.CaptureFixture[str]:
    del pipx_temp_env
    assert not run_pipx_cli(["install", "--output", "json", "--verbose", PKG["pycowsay"]["spec"]])
    return capsys


def test_json_output_keeps_streamed_progress_off_stdout(
    json_install_verbose: pytest.CaptureFixture[str],
) -> None:
    assert json.loads(json_install_verbose.readouterr().out)["status"] == "success"


def test_json_output_streams_progress_to_stderr(json_install_verbose: pytest.CaptureFixture[str]) -> None:
    assert "Collecting pycowsay" in json_install_verbose.readouterr().err


class _Envelope(TypedDict):
    command: list[str]
    status: str
    exit_code: int
    errors: list[dict[str, str | None]]


@pytest.mark.parametrize(
    "patches",
    [
        pytest.param({"_COOLDOWN_INVALID": True, "_COOLDOWN_RAW": "abc"}, id="cooldown"),
        pytest.param({"_MAX_LOGS_INVALID": True, "_MAX_LOGS_RAW": "x"}, id="max-logs"),
        pytest.param({"_FETCH_PYTHON_INVALID": True}, id="fetch-python"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_json_output_reports_invalid_environment_variable_in_envelope(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    patches: dict[str, bool | str],
) -> None:
    for name, value in patches.items():
        monkeypatch.setattr(main, name, value)

    assert run_pipx_cli(["cache", "dir", "--output", "json"]) == 1

    assert _envelope_failure(capsys.readouterr().out) == (["cache", "dir"], "error", 1, ["pipx_error"])


def _envelope_failure(stdout: str) -> _EnvelopeFailure:
    document: Final[_Envelope] = json.loads(stdout)
    return _EnvelopeFailure(
        document["command"],
        document["status"],
        document["exit_code"],
        [error["code"] for error in document["errors"]],
    )


class _EnvelopeFailure(NamedTuple):
    command: list[str]
    status: str
    exit_code: int
    error_codes: list[str | None]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["install", "--python", "/nonexistent/python3", "pycowsay"], id="unresolvable-python"),
        pytest.param(["uninstall", "some/path"], id="package-path"),
        pytest.param(["uninstall", "https://example.com/pycowsay"], id="package-url"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_json_output_reports_rejected_arguments_in_envelope(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    assert run_pipx_cli([*argv, "--output", "json"]) == 1

    assert _envelope_failure(capsys.readouterr().out) == ([argv[0]], "error", 1, ["pipx_error"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_json_output_reports_missing_uv_in_envelope(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    mocker.patch("pipx.backends.registry.find_uv_binary", return_value=(None, "missing"), autospec=True)
    mocker.patch("pipx.backends.uv.find_uv_binary", return_value=(None, "missing"), autospec=True)

    assert run_pipx_cli(["install", "--backend", "uv", "--output", "json", "pycowsay"]) == 1

    assert _envelope_failure(capsys.readouterr().out) == (["install"], "error", 1, ["pipx_error"])


@pytest.mark.usefixtures("pipx_temp_env")
def test_cli_skips_uv_detection_without_backend_choice(monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> None:
    monkeypatch.delenv("PIPX_DEFAULT_BACKEND")
    find_uv_binary: Final[MockType] = mocker.patch(
        "pipx.backends.registry.find_uv_binary", autospec=True, return_value=(Path("/usr/local/bin/uv"), "path")
    )

    assert not run_pipx_cli(["list"])

    find_uv_binary.assert_not_called()


@pytest.mark.usefixtures("pipx_temp_env")
def test_env_uv_missing_stays_silent(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # diagnostic commands (`pipx environment`, `pipx list`) must keep working without a startup warning that the later
    # UvBackend.__init__ error would contradict; patch both the source and the registry lookup, as either one left
    # unpatched would find uv
    mocker.patch.object(registry, "find_uv_binary", return_value=(None, "missing"), autospec=True)
    mocker.patch("pipx.backends.uv.find_uv_binary", return_value=(None, "missing"), autospec=True)
    monkeypatch.setenv("PIPX_DEFAULT_BACKEND", "uv")
    caplog.set_level("WARNING", logger="pipx.main")

    assert run_pipx_cli(["environment"]) == 0

    assert not any("uv" in rec.message.lower() for rec in caplog.records)


@pytest.mark.usefixtures("pipx_temp_env")
def test_cli_uv_missing_fails(mocker: MockerFixture, capsys: pytest.CaptureFixture[str]) -> None:
    mocker.patch.object(registry, "find_uv_binary", return_value=(None, "missing"), autospec=True)
    mocker.patch("pipx.backends.uv.find_uv_binary", return_value=(None, "missing"), autospec=True)
    assert run_pipx_cli(["install", "--backend", "uv", "pycowsay"]) == 1

    err = capsys.readouterr().err
    assert "uv' executable could not be found" in err
    assert '`pipx install "pipx[uv]"`' in err


@pytest.mark.usefixtures("pipx_temp_env")
def test_cli_without_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli([]) == 1

    assert capsys.readouterr().out.startswith("usage: pipx")


@pytest.mark.usefixtures("pipx_temp_env")
def test_package_is_path_hides_url_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    spec: Final[str] = "tool @ https://u:s3cr3ttok@host/tool.whl"

    assert run_pipx_cli(["upgrade", spec])

    assert f"'{redact_url_credentials(spec)}' looks like a path" in " ".join(capsys.readouterr().err.split())


@pytest.mark.usefixtures("pipx_temp_env")
def test_package_is_path_json_message_is_not_wrapped(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "40")

    assert run_pipx_cli(["upgrade", "--output", "json", "a-long-namespace/with-a-long-package-name"])

    assert json.loads(capsys.readouterr().out)["errors"][0]["message"] == (
        "Error: 'a-long-namespace/with-a-long-package-name' looks like a path. "
        "Expected the name of an installed package."
    )


@pytest.mark.usefixtures("pipx_temp_env")
def test_log_masks_command_line_password_with_space() -> None:
    run_pipx_cli(["upgrade", "--index-url", "https://alice:correct horse@host/simple", "nosuchpackage"])

    log: Final[str] = current_log_file().read_text(encoding="utf-8")
    assert "upgrade --index-url https://****:****@host/simple nosuchpackage" in log


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env", "permissive_umask")
def test_log_dir_is_created_owner_only() -> None:
    assert not run_pipx_cli(["list"])

    assert stat.S_IMODE(CTX.logs.stat().st_mode) == 0o700


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env", "permissive_umask")
def test_log_dir_left_world_readable_is_tightened() -> None:
    CTX.logs.mkdir(mode=0o755, parents=True)

    assert not run_pipx_cli(["list"])

    assert stat.S_IMODE(CTX.logs.stat().st_mode) == 0o700


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("pipx_temp_env", "permissive_umask")
def test_log_file_is_owner_only() -> None:
    assert not run_pipx_cli(["list"])

    assert stat.S_IMODE(current_log_file().stat().st_mode) == 0o600


@pytest.mark.usefixtures("pipx_temp_env")
def test_log_dir_that_cannot_change_mode_still_logs(mocker: MockerFixture) -> None:
    mocker.patch.object(Path, "chmod", autospec=True, side_effect=PermissionError)

    assert not run_pipx_cli(["list"])

    assert current_log_file().parent == CTX.logs


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["install", "--preinstall=-rrequirements.txt", "pycowsay"], id="install-preinstall"),
        pytest.param(["run", "--with=--find-links=elsewhere", "script.py"], id="run-with"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_option_shaped_package_is_refused(capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        run_pipx_cli(argv)

    assert "is an installer option; pass it with --pip-args" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["uninstall", "upgrade"])
@pytest.mark.usefixtures("pipx_temp_env")
def test_package_command_rejects_malformed_url(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli([command, "https://alice:secret@[::1/package.whl"]) == 1

    assert capsys.readouterr().err == "Unable to parse package spec: https://****:****@[::1/package.whl\n"
