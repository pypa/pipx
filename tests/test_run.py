from __future__ import annotations

import datetime as dt
import logging
import os
import shutil
import subprocess
import sys
import textwrap
import zipfile
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from threading import Thread
from typing import TYPE_CHECKING, Final, NoReturn

import pytest
from filelock import AcquireReturnProxy, FileLock, Timeout
from flit_core.wheel import make_wheel_in

if TYPE_CHECKING:
    from argparse import Namespace
    from collections.abc import Callable, Generator, Iterator, Mapping, Sequence

    from pytest_mock import MockerFixture, MockType

import pipx.main
from harness import PACKAGE_CACHE_DIR_NAME, WIN, pipx_subprocess_env, run_pipx_cli, unwrap_log_text, write_wheel
from package_info import PKG
from pipx import shared_libs
from pipx.backends.uv import resolve_uv_binary
from pipx.commands.run import maybe_script_content, run_package
from pipx.constants import FetchPythonOptions
from pipx.options import (
    DEFAULT_BACKEND_OPTIONS,
    AppLookupOptions,
    CooldownOptions,
    RunInterpreterOptions,
    RunOptions,
)
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.subprocess_runner import exec_app
from pipx.util import PipxError
from pipx.venv import VenvContainer


@pytest.mark.usefixtures("pipx_temp_env")
def test_help_text(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    mocker.patch.object(sys, "exit", autospec=True, side_effect=ValueError("raised in test to exit early"))

    with pytest.raises(ValueError, match="raised in test to exit early"):
        run_pipx_cli(["run", "--help"])

    assert "Download the latest version of a package" in capsys.readouterr().out


@pytest.fixture
def exec_via_subprocess(mocker: MockerFixture) -> None:
    mocker.patch("os.execvpe", autospec=True, side_effect=execvpe_via_subprocess)


def execvpe_via_subprocess(_cmd_path: str, cmd_args: Sequence[str], env: Mapping[str, str]) -> None:
    sys.exit(
        subprocess.run(
            [str(arg) for arg in cmd_args],
            env=env,
            capture_output=False,
            close_fds=False,
            encoding="utf-8",
            text=True,
            check=False,
        ).returncode
    )


@pytest.mark.parametrize(
    "package_name",
    [
        pytest.param("pycowsay", id="name"),
        pytest.param("pycowsay==0.0.0.2", id="pinned"),
        pytest.param("pycowsay>=0.0.0.2", id="lower-bound"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_simple_run(capsys: pytest.CaptureFixture[str], package_name: str) -> None:
    run_pipx_cli_exit(["run", package_name, "--help"])

    assert "Download the latest version of a package" not in capsys.readouterr().out


def run_pipx_cli_exit(pipx_cmd_list: list[str], assert_exit: int | None = None) -> None:
    with pytest.raises(SystemExit) as sys_exit:
        run_pipx_cli(pipx_cmd_list)
    if assert_exit is not None:
        assert sys_exit.value.code == assert_exit


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_normalizes_inferred_package_name(monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}{os.pathsep}{os.defpath}")

    run_pipx_cli_exit(["run", "--backend", backend, "bLaCk", "--version"], assert_exit=0)


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_normalized_name_skips_uv_tool_run(caplog: pytest.LogCaptureFixture) -> None:
    # `uv tool run PyCowSay` would look for a `PyCowSay` script; only the venv path knows what the package installed
    run_pipx_cli_exit(["run", "--backend", "uv", "PyCowSay", "cowsay", "hi"], assert_exit=0)

    assert f"exec_app: {CTX.venv_cache}" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_uv_index_url_beats_uv_default_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pipx_local_pypiserver: str
) -> None:
    monkeypatch.setenv("UV_DEFAULT_INDEX", tmp_path.as_uri())
    # uv's app launcher calls realpath and dirname, which the sandboxed PATH drops
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}{os.pathsep}{os.defpath}")

    run_pipx_cli_exit(["run", "--backend", "uv", "--index-url", pipx_local_pypiserver, "pycowsay", "hi"], assert_exit=0)


@pytest.mark.parametrize(
    "spec_args",
    [
        pytest.param([], id="package-name"),
        pytest.param(["--spec", "pycowsay"], id="explicit-spec"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_matching_name_uses_uv_tool_run(mocker: MockerFixture, spec_args: list[str]) -> None:
    # patch the handover rather than os.execvpe, which exec_app calls on POSIX only
    exec_app: Final[MockType] = mocker.patch("pipx.commands.run_uv.exec_app", autospec=True, side_effect=SystemExit(0))

    run_pipx_cli_exit(["run", "--backend", "uv", *spec_args, "pycowsay", "cowsay", "hi"], assert_exit=0)

    exec_app.assert_called_once()
    assert exec_app.call_args.args[0][1:3] == ["tool", "run"]


@pytest.mark.parametrize(
    "spec_template",
    [
        pytest.param("{path}", id="local-path"),
        pytest.param("empty-project @ {uri}", id="direct-reference"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_spec_honors_dotted_pipx_run_entry_point(
    empty_project: Path,
    caplog: pytest.LogCaptureFixture,
    spec_template: str,
) -> None:
    pyproject: Final[Path] = empty_project / "pyproject.toml"
    pyproject.write_text(
        pyproject
        .read_text(encoding="utf-8")
        .replace('scripts.empty-project = "empty_project.main:cli"', "")
        .replace(
            'entry-points."pipx.run".empty-project = "empty_project.main:cli"',
            'entry-points."pipx.run"."empty.project" = "empty_project.main:main"',
        ),
        encoding="utf-8",
    )
    caplog.set_level(logging.INFO)

    run_pipx_cli_exit(
        [
            "run",
            "--backend",
            "uv",
            "--spec",
            spec_template.format(path=empty_project, uri=empty_project.as_uri()),
            "empty.project",
        ],
        assert_exit=0,
    )

    assert "Using discovered entry point for 'pipx run'" in caplog.text
    assert f"exec_app: {CTX.venv_cache}" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_preserves_explicit_app_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_pipx_cli(["run", "--spec", "black", "bLaCk.app"]) == 1
    assert "'bLaCk.app' executable script not found in package 'black'." in capsys.readouterr().err


@pytest.mark.parametrize(
    ("windows", "quoted_spec"),
    [
        pytest.param(False, "'pycowsay>=0.0.0.1'", id="posix"),
        pytest.param(True, '"pycowsay>=0.0.0.1"', id="windows"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_missing_app_hint_quotes_the_spec(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str], windows: bool, quoted_spec: str
) -> None:
    mocker.patch("pipx.commands.run.WINDOWS", windows)

    assert run_pipx_cli(["run", "--spec", "pycowsay>=0.0.0.1", "cowsayy"]) == 1

    assert f" - usage: pipx run --spec {quoted_spec} pycowsay" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_cache_reuses_venv(caplog: pytest.LogCaptureFixture) -> None:
    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])
    caplog.set_level(logging.DEBUG)

    run_pipx_cli_exit(["run", "--verbose", "pycowsay", "cowsay", "args"], assert_exit=0)

    assert "Reusing cached venv" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_no_cache_removes_cached_venv(caplog: pytest.LogCaptureFixture) -> None:
    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])
    caplog.set_level(logging.DEBUG)

    run_pipx_cli_exit(["run", "--no-cache", "pycowsay", "cowsay", "args"])

    assert "Removing cached venv" in caplog.text


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_no_cache_rebuilds_entry_point_venv(empty_project: Path, backend: str) -> None:
    pyproject: Final[Path] = empty_project / "pyproject.toml"
    pyproject.write_text(
        pyproject
        .read_text(encoding="utf-8")
        .replace('scripts.empty-project = "empty_project.main:cli"\n', "")
        .replace("empty_project.main:cli", "empty_project.main:main"),
        encoding="utf-8",
    )
    command: Final[list[str]] = ["run", "--backend", backend, "--spec", str(empty_project)]
    run_pipx_cli_exit([*command, "empty-project"], assert_exit=0)
    venv_dir: Final[Path] = next(path for path in CTX.venv_cache.iterdir() if path.is_dir())
    marker: Final[Path] = venv_dir / "marker"
    marker.touch()

    run_pipx_cli_exit([*command, "empty-project"], assert_exit=0)
    assert marker.exists()

    run_pipx_cli_exit([*command, "--no-cache", "empty-project"], assert_exit=0)
    assert not marker.exists()


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_refresh_rebuilds_cached_environment() -> None:
    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])
    venv_dir: Final[Path] = next(path for path in CTX.venv_cache.iterdir() if path.is_dir())
    marker: Final[Path] = venv_dir / "marker"
    marker.touch()

    run_pipx_cli_exit(["run", "--refresh", "pycowsay", "cowsay", "args"])

    assert not marker.exists()


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_refresh_retains_replacement() -> None:
    run_pipx_cli_exit(["run", "--refresh", "pycowsay", "cowsay", "args"])
    venv_dir: Final[Path] = next(path for path in CTX.venv_cache.iterdir() if path.is_dir())
    marker: Final[Path] = venv_dir / "marker"
    marker.touch()

    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])

    assert marker.exists()


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_skips_a_cache_entry_held_by_another_run(mocker: MockerFixture) -> None:
    CTX.venv_cache.mkdir(parents=True, exist_ok=True)
    held: Final[Path] = CTX.venv_cache / "held-by-another-run"
    held.mkdir()
    (held / "pipx_expired_venv").touch()

    real_acquire = FileLock.acquire

    def acquire(
        self: FileLock,
        timeout: float | None = None,
        poll_interval: float | None = None,
        *,
        poll_intervall: float | None = None,
        blocking: bool | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> AcquireReturnProxy:
        if timeout == 0:
            raise Timeout(str(self.lock_file))
        return real_acquire(
            self,
            timeout,
            poll_interval,
            poll_intervall=poll_intervall,
            blocking=blocking,
            cancel_check=cancel_check,
        )

    mocker.patch.object(FileLock, "acquire", acquire)

    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "hi"])

    assert held.is_dir()


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_isolates_cache_by_dependency() -> None:
    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "hi"])
    plain_dirs: Final[set[Path]] = {path for path in CTX.venv_cache.iterdir() if path.is_dir()}

    run_pipx_cli_exit(["run", "--with", "six", "pycowsay", "cowsay", "hi"])
    with_dirs: Final[set[Path]] = {path for path in CTX.venv_cache.iterdir() if path.is_dir()} - plain_dirs

    assert [bool(list(path.rglob("six-*.dist-info"))) for path in (*plain_dirs, *with_dirs)] == [False, True]


@pytest.fixture
def script_interpreters(mocker: MockerFixture, tmp_path: Path) -> None:
    # The default Python reports 3.14.0 and searched interpreters are under the test directory.
    root: Final[Path] = tmp_path / "py"
    mocker.patch(
        "pipx.requires_python.find_python_interpreter", autospec=True, side_effect=lambda minor, _: str(root / minor)
    )
    mocker.patch(
        "pipx.requires_python.run_subprocess",
        autospec=True,
        side_effect=lambda cmd, **_: subprocess.CompletedProcess(
            cmd, 0, stdout=f"{Path(cmd[0]).name}.0" if Path(cmd[0]).parent == root else "3.14.0"
        ),
    )


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.parametrize(
    ("requires_python", "searched"),
    [
        pytest.param(">=3.10", set(), id="default-satisfies"),
        pytest.param("<3.13", {"3.12"}, id="default-fails"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "script_interpreters")
def test_run_script_searches_python_only_when_default_fails_requires_python(
    tmp_path: Path, mocker: MockerFixture, backend: str, requires_python: str, searched: set[str]
) -> None:
    exec_mock: Final[MockType] = mocker.create_autospec(exec_app, side_effect=SystemExit(0))
    mocker.patch("pipx.commands.run.exec_app", new=exec_mock)
    mocker.patch("pipx.commands.run_uv.exec_app", new=exec_mock)
    script: Final[Path] = tmp_path / "script.py"
    script.write_text(
        f'# /// script\n# requires-python = "{requires_python}"\n# dependencies = []\n# ///\n', encoding="utf-8"
    )

    run_pipx_cli_exit(["run", "--backend", backend, str(script)], assert_exit=0)

    assert {
        path.name for arg in exec_mock.call_args.args[0] if (path := Path(arg)).parent == tmp_path / "py"
    } == searched


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_rejects_python_failing_requires_python(
    tmp_path: Path, mocker: MockerFixture, capsys: pytest.CaptureFixture[str], backend: str
) -> None:
    mocker.patch("pipx.commands.run_uv.exec_app", autospec=True, side_effect=SystemExit(0))
    script: Final[Path] = tmp_path / "script.py"
    script.write_text('# /// script\n# requires-python = ">=3.99"\n# ///\nprint("hi")\n', encoding="utf-8")

    assert run_pipx_cli(["run", "--backend", backend, "--python", sys.executable, str(script)]) == 1
    assert ">=3.99" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_reports_invalid_inline_metadata(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script: Final[Path] = tmp_path / "script.py"
    script.write_text("# /// script\n# dependencies = [\n# ///\nprint('hi')\n", encoding="utf-8")

    assert run_pipx_cli(["run", "--backend", "pip", str(script)]) == 1
    assert "Invalid inline script metadata" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_options_are_mutually_exclusive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit, match="2"):
        run_pipx_cli(["run", "--no-cache", "--refresh", "pycowsay"])
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_does_not_mark_cache_as_installation() -> None:
    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])

    assert PipxMetadata(next(path for path in CTX.venv_cache.iterdir() if path.is_dir())).environment is None


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_cooldown_separates_cache(package_cache_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={package_cache_dir}"

    run_pipx_cli_exit(
        ["run", "--backend", "pip", "--cooldown", "7", pip_args, PKG["pycowsay"]["spec"], "hello"],
        assert_exit=0,
    )
    cached_venvs: Final[set[Path]] = {path for path in CTX.venv_cache.iterdir() if path.is_dir()}
    caplog.clear()

    run_pipx_cli_exit(
        ["run", "--backend", "pip", "--cooldown", "0", pip_args, PKG["pycowsay"]["spec"], "hello"],
        assert_exit=0,
    )

    assert (
        len({path for path in CTX.venv_cache.iterdir() if path.is_dir()}),
        "--uploaded-prior-to" in caplog.text,
    ) == (len(cached_venvs) + 1, False)


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_no_path_check(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    which: Final[MockType] = mocker.create_autospec(shutil.which, return_value="/fake/bin/pycowsay")
    mocker.patch("pipx.commands.run.which", new=which)
    mocker.patch("pipx.commands.run_uv.which", new=which)

    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])
    which.assert_called_once_with("pycowsay")
    assert "is already on your PATH" in caplog.text

    caplog.clear()
    run_pipx_cli_exit(["run", "--no-path-check", "pycowsay", "cowsay", "args"])
    which.assert_called_once_with("pycowsay")
    assert "is already on your PATH" not in caplog.text


@pytest.mark.usefixtures("pipx_ultra_temp_env", "exec_via_subprocess")
def test_cachedir_tag_created_with_signature(caplog: pytest.LogCaptureFixture) -> None:
    tag_path: Final[Path] = CTX.venv_cache / "CACHEDIR.TAG"
    assert not tag_path.exists()
    caplog.set_level(logging.DEBUG)

    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])

    assert (
        "Adding CACHEDIR.TAG to cache directory" in caplog.text,
        tag_path.read_text().startswith("Signature: 8a477f597d28d172789f06886806bc55"),
    ) == (True, True)


@pytest.mark.usefixtures("pipx_ultra_temp_env", "exec_via_subprocess")
def test_cachedir_tag_not_recreated(caplog: pytest.LogCaptureFixture) -> None:
    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])

    assert (
        "Adding CACHEDIR.TAG to cache directory" in caplog.text,
        (CTX.venv_cache / "CACHEDIR.TAG").exists(),
    ) == (False, True)


@pytest.mark.usefixtures("pipx_ultra_temp_env", "exec_via_subprocess")
def test_cache_sweep_ignores_tag(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])
    tag_path: Final[Path] = CTX.venv_cache / "CACHEDIR.TAG"
    expired_venv: Final[Path] = CTX.venv_cache / "expired"
    expired_venv.mkdir()
    mocker.patch(
        "pipx.commands.run.dt",
        UTC=dt.UTC,
        **{"datetime.now.return_value": dt.datetime.now(dt.UTC) + dt.timedelta(days=15)},
    )
    caplog.set_level(logging.INFO)
    caplog.clear()

    run_pipx_cli_exit(["run", "pycowsay", "cowsay", "args"])

    assert not expired_venv.exists()
    assert tag_path.exists()
    assert f"Removing expired venv {tag_path}" not in caplog.text


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_from_url(served_script: str) -> None:
    run_pipx_cli_exit(["run", served_script], assert_exit=0)


@pytest.mark.parametrize("dependencies", [pytest.param([], id="plain"), pytest.param(["pycowsay"], id="managed")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_downloaded_script_keeps_its_input_and_arguments(
    served_script: str, tmp_path: Path, dependencies: list[str]
) -> None:
    (tmp_path / "pipx-demo.py").write_text(
        f"# /// script\n# dependencies = {dependencies!r}\n# ///\n"
        "import sys\n"
        "print('source marker' in repr(sys.orig_argv), sys.argv, sys.flags.optimize, input())\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pipx",
            "run",
            "--verbose",
            "--backend",
            "pip",
            "--python-args=-O",
            served_script,
            "--example",
        ],
        input="hello\n",
        capture_output=True,
        text=True,
        check=True,
        env=pipx_subprocess_env(),
    )
    assert completed.stdout.splitlines()[-1] == "False ['-c', '--example'] 1 hello"
    (log_file,) = CTX.logs.glob("cmd_*.log")
    log = log_file.read_text(encoding="utf-8")
    assert "exec_app:" in log
    assert "source marker" not in log
    assert "source marker" not in completed.stderr


@pytest.mark.parametrize(
    ("command", "expected_exit", "expected_output"),
    [
        pytest.param("python3.12", 1, "", id="keep-indent"),
        pytest.param("python3.14", 0, "'one\\n  two\\n\\nthree'\n", id="dedent"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_downloaded_script_uses_its_interpreters_command_indentation(
    served_script: str,
    tmp_path: Path,
    command_python: str,
    expected_exit: int,
    expected_output: str,
    *,
    capfd: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "pipx-demo.py").write_bytes(b"    print(repr('''one\n      two\n     \n    three'''))\n")

    run_pipx_cli_exit(["run", "--python", command_python, served_script], assert_exit=expected_exit)

    captured = capfd.readouterr()
    assert (captured.out, "IndentationError" in captured.err) == (expected_output, bool(expected_exit))


@pytest.fixture
def command_python(command: str) -> str:
    if command == f"python{sys.version_info.major}.{sys.version_info.minor}":
        return sys.executable
    if (python := shutil.which(command, path=os.environ["PATH_ORIG"])) is not None:
        return python
    pytest.skip(f"{command} unavailable")


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b" \t\n\t  \n", id="whitespace"),
        pytest.param(b"  # first comment\n\t# second comment\n", id="mixed-indent-comments"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_downloaded_script_accepts_empty_programs(served_script: str, tmp_path: Path, content: bytes) -> None:
    (tmp_path / "pipx-demo.py").write_bytes(content)

    run_pipx_cli_exit(["run", served_script], assert_exit=0)


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_downloaded_script_preserves_crlf_and_blank_literal_lines(
    served_script: str, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "pipx-demo.py").write_bytes(
        b"value = 'one' \\\r\n    'two'\r\nprint(value, repr('''a\r\n  \t\r\nb'''))\r\n"
    )

    run_pipx_cli_exit(["run", served_script], assert_exit=0)

    assert capfd.readouterr().out.splitlines() == ["onetwo 'a\\n  \\t\\nb'"]


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_from_url_with_metadata_under_uv(
    served_script: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "inline.py").write_text("# /// script\n# dependencies = []\n# ///\n")

    run_pipx_cli_exit(["run", "--backend", "uv", served_script.replace("pipx-demo.py", "inline.py")], assert_exit=0)

    assert "Script content is not a local file" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_url_with_inline_uv_settings_needs_a_file(
    served_script: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "inline.py").write_text("# /// script\n# dependencies = []\n# [tool.uv]\n# no-index = true\n# ///\n")

    assert run_pipx_cli(["run", "--backend", "uv", served_script.replace("pipx-demo.py", "inline.py")]) == 1

    assert "Save the script to a file so uv can apply its inline settings." in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "planted_json_cwd", "exec_via_subprocess")
def test_run_script_from_url_ignores_working_directory_modules(
    served_script: str, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "imports-json.py").write_text("import json\n\nprint(json.dumps('ok'))\n", encoding="utf-8")

    run_pipx_cli_exit(["run", served_script.replace("pipx-demo.py", "imports-json.py")], assert_exit=0)

    assert capfd.readouterr().out.splitlines() == ['"ok"']


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_from_url_with_byte_order_mark(
    served_script: str, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "bom.py").write_text("print('ok')\n", encoding="utf-8-sig")

    run_pipx_cli_exit(["run", served_script.replace("pipx-demo.py", "bom.py")], assert_exit=0)

    assert capfd.readouterr().out.splitlines() == ["ok"]


@pytest.mark.skipif(WIN, reason="Windows has no named pipes in the file system")
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_from_named_pipe_with_byte_order_mark(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    os.mkfifo(pipe := tmp_path / "bom.py")
    writer: Final[Thread] = Thread(
        target=pipe.write_text, args=("print('ok')\n",), kwargs={"encoding": "utf-8-sig"}, daemon=True
    )
    writer.start()

    run_pipx_cli_exit(["run", str(pipe)], assert_exit=0)

    writer.join()
    assert capfd.readouterr().out.splitlines() == ["ok"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_script_reports_not_utf8(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (script := tmp_path / "latin1.py").write_bytes(b"print('caf\xe9')\n")

    assert run_pipx_cli(["run", str(script)]) == 1
    assert f"Unable to read script {script}:" in capsys.readouterr().err


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions that bind the current user"
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_script_reports_unreadable_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (script := tmp_path / "unreadable.py").write_text("print('ok')\n", encoding="utf-8")
    script.chmod(0o000)
    try:
        assert run_pipx_cli(["run", str(script)]) == 1
    finally:
        script.chmod(0o600)
    assert f"Unable to read script {script}:" in capsys.readouterr().err


def test_run_script_reports_an_unreadable_named_pipe(tmp_path: Path, mocker: MockerFixture) -> None:
    pipe: Final[Path] = tmp_path / "script"
    mocker.patch.object(Path, "is_fifo", autospec=True, return_value=True)
    read_error: Final[PermissionError] = PermissionError("permission denied")
    reader = mocker.patch.object(Path, "read_text", autospec=True, side_effect=read_error)

    with pytest.raises(PipxError, match=r"^Unable to read script ") as raised:
        maybe_script_content(str(pipe), is_path=True)

    assert raised.value.__cause__ is read_error
    reader.assert_called_once_with(pipe, encoding="utf-8")


@pytest.mark.usefixtures("pipx_temp_env", "planted_json_cwd", "exec_via_subprocess")
def test_run_entry_point_ignores_working_directory_modules(
    empty_project: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    (empty_project / "empty_project" / "main.py").write_text(
        "import json\n\n\ndef cli() -> None:\n    print(json.dumps('ok'))\n", encoding="utf-8"
    )

    run_pipx_cli_exit(["run", "--spec", str(empty_project), "empty-project"], assert_exit=0)

    assert capfd.readouterr().out.splitlines() == ['"ok"']


@pytest.fixture
def planted_json_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (cwd := tmp_path / "cwd").mkdir()
    (cwd / "json.py").write_text("raise SystemExit('imported json.py from the working directory')\n", encoding="utf-8")
    monkeypatch.chdir(cwd)


@pytest.fixture
def served_script(tmp_path: Path) -> Iterator[str]:
    # loopback rather than a third-party gist: that host rate-limited the CI runners, and its leaked socket surfaced as
    # an unraisable ResourceWarning in whichever test the GC interrupted
    (tmp_path / "pipx-demo.py").write_text("print('pipx works!')\n", encoding="utf-8")
    with _serving(partial(SimpleHTTPRequestHandler, directory=str(tmp_path))) as port:
        yield f"http://127.0.0.1:{port}/pipx-demo.py"


@contextmanager
def _serving(handler: type[BaseHTTPRequestHandler] | partial[SimpleHTTPRequestHandler]) -> Generator[int, None, None]:
    # not http.server.HTTPServer: its bind resolves the host name, which stalls for 30 s on macOS CI runners
    server: Final[ThreadingTCPServer] = ThreadingTCPServer(("127.0.0.1", 0), handler)
    thread: Final[Thread] = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    ("input_run_args", "expected_app_with_args"),
    [
        pytest.param(["--", "pycowsay", "--", "hello"], ["pycowsay", "--", "hello"], id="sep-app-sep-arg"),
        pytest.param(
            ["--", "pycowsay", "--", "--", "hello"], ["pycowsay", "--", "--", "hello"], id="sep-app-sep-sep-arg"
        ),
        pytest.param(["--", "pycowsay", "hello", "--"], ["pycowsay", "hello", "--"], id="sep-app-arg-sep"),
        pytest.param(
            ["--", "pycowsay", "hello", "--", "--"], ["pycowsay", "hello", "--", "--"], id="sep-app-arg-sep-sep"
        ),
        pytest.param(["--", "pycowsay", "--"], ["pycowsay", "--"], id="sep-app-sep"),
        pytest.param(["--", "pycowsay", "--", "--"], ["pycowsay", "--", "--"], id="sep-app-sep-sep"),
        pytest.param(["pycowsay", "--", "hello"], ["pycowsay", "--", "hello"], id="app-sep-arg"),
        pytest.param(["pycowsay", "--", "--", "hello"], ["pycowsay", "--", "--", "hello"], id="app-sep-sep-arg"),
        pytest.param(["pycowsay", "hello", "--"], ["pycowsay", "hello", "--"], id="app-arg-sep"),
        pytest.param(["pycowsay", "hello", "--", "--"], ["pycowsay", "hello", "--", "--"], id="app-arg-sep-sep"),
        pytest.param(["pycowsay", "--"], ["pycowsay", "--"], id="app-sep"),
        pytest.param(["pycowsay", "--", "--"], ["pycowsay", "--", "--"], id="app-sep-sep"),
        pytest.param(["--", "--", "pycowsay", "--"], ["--", "pycowsay", "--"], id="sep-sep-app-sep"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_appargs_doubledash(
    monkeypatch: pytest.MonkeyPatch, input_run_args: list[str], expected_app_with_args: list[str]
) -> None:
    parser = pipx.main.get_command_parser()
    monkeypatch.setattr(sys, "argv", ["pipx", "run", *input_run_args])
    parsed_pipx_args: Final[Namespace] = parser.parse_args()
    pipx.main.check_args(parsed_pipx_args)
    assert parsed_pipx_args.app_with_args == expected_app_with_args


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_ensure_null_pythonpath(make_wheel: Callable[[dict[str, str]], Path]) -> None:
    wheel: Final[Path] = make_wheel({
        "foo_bar_x.py": "import os\ndef main() -> None:\n    print(os.environ.get('PYTHONPATH'))\n",
        "foo_bar_x-1.dist-info/METADATA": "Metadata-Version: 2.1\nName: foo-bar-x\nVersion: 1\n",
        "foo_bar_x-1.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "foo_bar_x-1.dist-info/entry_points.txt": "[console_scripts]\nfoo-bar-x = foo_bar_x:main\n",
        "foo_bar_x-1.dist-info/RECORD": "",
    })
    assert (
        subprocess.run(
            [sys.executable, "-m", "pipx", "run", "--spec", str(wheel), "foo-bar-x"],
            env=pipx_subprocess_env() | {"PYTHONPATH": "test"},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        == "None\n"
    )


# packages listed roughly in order of increasing test duration
@pytest.mark.parametrize(
    ("package", "package_or_url", "app_appargs"),
    [
        pytest.param("pycowsay", "pycowsay", ["pycowsay", "hello"], id="pycowsay"),
        pytest.param(
            "shell-functools",
            PKG["shell-functools"]["spec"],
            ["filter", "--help"],
            id="shell-functools",
            marks=pytest.mark.skipif(sys.platform.startswith("win"), reason="setup.py scripts do not run on Windows"),
        ),
        pytest.param("black", PKG["black"]["spec"], ["black", "--help"], id="black"),
        pytest.param("kaggle", PKG["kaggle"]["spec"], ["kaggle", "--help"], id="kaggle"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_package_determination(
    caplog: pytest.LogCaptureFixture, package: str, package_or_url: str, app_appargs: list[str]
) -> None:
    caplog.set_level(logging.INFO)

    run_pipx_cli_exit(["run", "--verbose", "--spec", package_or_url, "--", *app_appargs])

    assert "Cannot determine package name" not in caplog.text
    assert f"Determined package name: {package}" in caplog.text


@pytest.mark.parametrize(
    "run_args",
    [
        pytest.param(["{uri}"], id="file-uri"),
        pytest.param(["--path", "{path}"], id="absolute-name"),
        pytest.param(["test.py"], id="relative-name"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_without_requirements(
    hello_script: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, run_args: list[str]
) -> None:
    script, out = hello_script
    monkeypatch.chdir(script.parent)

    run_pipx_cli_exit(["run", *(arg.format(uri=script.as_uri(), path=script) for arg in run_args)])

    assert out.read_text() == "Hello, world!"


@pytest.fixture
def hello_script(tmp_path: Path) -> tuple[Path, Path]:
    out: Final[Path] = tmp_path / "output.txt"
    (script := tmp_path / "test.py").write_text(
        f"from pathlib import Path\nPath({str(out)!r}).write_text('Hello, world!')"
    )
    return script, out


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_passes_python_args_to_script(tmp_path: Path) -> None:
    output: Final[Path] = tmp_path / "flags.txt"
    script: Final[Path] = tmp_path / "flags.py"
    script.write_text(
        f"import sys\nfrom pathlib import Path\nPath({str(output)!r}).write_text(str(sys.flags.bytes_warning))",
        encoding="utf-8",
    )

    run_pipx_cli_exit(["run", "--python-args=-bb", str(script)], assert_exit=0)

    assert output.read_text(encoding="utf-8") == "2"


@pytest.mark.parametrize(
    ("windows", "python_args"),
    [
        pytest.param(True, '"', id="windows-double"),
        pytest.param(False, '"', id="posix-double"),
        pytest.param(True, "-X 'dev", id="windows-single"),
        pytest.param(False, "-X 'dev", id="posix-single"),
        pytest.param(True, r'-c "print(\" \")"', id="windows-escaped-quote-before-space"),
    ],
)
def test_run_rejects_invalid_python_args(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str], windows: bool, python_args: str
) -> None:
    mocker.patch.object(pipx.main, "WINDOWS", windows)

    with pytest.raises(SystemExit, match="2"):
        run_pipx_cli(["run", f"--python-args={python_args}", "demo"])

    assert "invalid Python arguments: No closing quotation" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("windows", "python_args", "expected"),
    [
        pytest.param(True, '-W "ignore:a b:UserWarning"', ["-W", "ignore:a b:UserWarning"], id="windows-double"),
        pytest.param(True, "-c 'a b'", ["-c", "a b"], id="windows-single"),
        pytest.param(True, '-c ""', ["-c", ""], id="windows-empty-double"),
        pytest.param(True, "-c ''", ["-c", ""], id="windows-empty-single"),
        pytest.param(
            True, r"-X 'pycache_prefix=C:\My Cache'", ["-X", r"pycache_prefix=C:\My Cache"], id="windows-single-path"
        ),
        pytest.param(
            True,
            r"-X pycache_prefix=C:\Users\O'Brien\cache",
            ["-X", r"pycache_prefix=C:\Users\O'Brien\cache"],
            id="windows-apostrophe-in-path",
        ),
        pytest.param(
            True,
            r"-X pycache_prefix='C:\My Cache'",
            ["-X", r"pycache_prefix=C:\My Cache"],
            id="windows-single-quoted-option-value",
        ),
        pytest.param(True, r'-c "print(\"x\")"', ["-c", 'print("x")'], id="windows-escaped-double-quote"),
        pytest.param(
            True,
            r'-X "pycache_prefix=C:\My Cache\"',
            ["-X", "pycache_prefix=C:\\My Cache\\"],
            id="windows-trailing-backslash",
        ),
        pytest.param(
            True,
            r'-X "pycache_prefix=C:\a\" -X "foo=C:\b\"',
            ["-X", "pycache_prefix=C:\\a\\", "-X", "foo=C:\\b\\"],
            id="windows-trailing-backslash-twice",
        ),
        pytest.param(True, r'"a\" b" "c\"', ["a\\", 'b c"'], id="windows-escaped-quote-before-space-closes"),
        pytest.param(
            True,
            r"-X 'pycache_prefix=C:\a b'\sub",
            ["-X", r"pycache_prefix=C:\a b\sub"],
            id="windows-single-quote-then-path",
        ),
        pytest.param(
            True,
            r'-X pycache_prefix=\\"my server"\share',
            ["-X", r"pycache_prefix=\my server\share"],
            id="windows-backslash-pairs",
        ),
        pytest.param(
            True,
            "-X pycache_prefix=C:\\my\u3000dir\t-X\u00a0utf8",
            ["-X", "pycache_prefix=C:\\my\u3000dir", "-X\u00a0utf8"],
            id="windows-unicode-space-joins",
        ),
        pytest.param(True, "-X dev\r\n", ["-X", "dev"], id="windows-trailing-line-break"),
        pytest.param(True, "-X dev\n-W error", ["-X", "dev", "-W", "error"], id="windows-newline-separates"),
        pytest.param(True, "-c print(1=='1')", ["-c", "print(1=='1')"], id="windows-quote-after-equality"),
        pytest.param(True, "-c print(1!='1')", ["-c", "print(1!='1')"], id="windows-quote-after-inequality"),
        pytest.param(True, "-c print('b'>='a')", ["-c", "print('b'>='a')"], id="windows-quote-after-comparison"),
        pytest.param(True, """-c 'print("hi")'""", ["-c", 'print("hi")'], id="windows-double-quotes-in-code"),
        pytest.param(
            True,
            "-W 'ignore:a b':DeprecationWarning -X 'utf8'",
            ["-W", "ignore:a b:DeprecationWarning", "-X", "utf8"],
            id="windows-single-quote-continues-word",
        ),
        pytest.param(True, "'a'b 'c'", ["ab", "c"], id="windows-single-quote-then-text"),
        pytest.param(True, "'a'b", ["ab"], id="windows-single-quote-then-text-at-end"),
        pytest.param(True, 'a="b c"', ["a=b c"], id="windows-double-quoted-value"),
        pytest.param(True, '"a"b', ["ab"], id="windows-double-quote-then-text"),
        pytest.param(True, """-c 'print(" ")'""", ["-c", 'print(" ")'], id="windows-double-quote-in-single-quotes"),
        pytest.param(False, '-W "ignore:a b:UserWarning"', ["-W", "ignore:a b:UserWarning"], id="posix-double"),
        pytest.param(False, r"-c print\(1\)", ["-c", "print(1)"], id="posix-backslash-escape"),
        pytest.param(False, r'-c "print(\"x\")"', ["-c", 'print("x")'], id="posix-escaped-double-quote"),
        pytest.param(
            False, r"-X pycache_prefix='/my cache'", ["-X", "pycache_prefix=/my cache"], id="posix-option-value"
        ),
    ],
)
def test_run_python_args_drop_quotes(
    mocker: MockerFixture, windows: bool, python_args: str, expected: list[str]
) -> None:
    mocker.patch.object(pipx.main, "WINDOWS", windows)

    args: Final[Namespace] = pipx.main.parse_pipx_args(
        pipx.main.get_command_parser(), ["run", "--python-args", python_args, "demo"]
    )

    assert args.python_args == expected


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_passes_python_args_to_app(tmp_path: Path, backend: str) -> None:
    project: Final[Path] = tmp_path / "flags-app"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        """\
[build-system]
requires = ["flit-core"]
build-backend = "flit_core.buildapi"

[project]
name = "flags-app"
version = "1"
description = "Record the interpreter flags."

[project.scripts]
flags-app = "flags_app:main"
""",
        encoding="utf-8",
    )
    output: Final[Path] = tmp_path / "flags.txt"
    (project / "flags_app.py").write_text(
        (
            "import sys\nfrom pathlib import Path\n\n"
            "def main() -> None:\n    Path(sys.argv[1]).write_text(str(sys.flags.bytes_warning))"
        ),
        encoding="utf-8",
    )

    run_pipx_cli_exit(
        [
            "run",
            "--backend",
            backend,
            "--python-args=-X dev -bb",
            "--spec",
            str(project),
            "flags-app",
            str(output),
        ],
        assert_exit=0,
    )

    assert output.read_text(encoding="utf-8") == "2"


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_rejects_python_args_for_pypackages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app: Final[Path] = (
        tmp_path / "__pypackages__" / f"{sys.version_info.major}.{sys.version_info.minor}" / "lib" / "bin" / "demo"
    )
    app.parent.mkdir(parents=True)
    app.touch()
    monkeypatch.chdir(tmp_path)

    assert run_pipx_cli(["run", "--python-args=-b", "demo"]) == 1

    assert capsys.readouterr().err == "--python-args cannot run applications from __pypackages__.\n"


@pytest.mark.parametrize(
    ("encoding", "script_text"),
    [
        pytest.param("cp850", 'print("äöü")', id="cp850-text"),
        pytest.param(
            "cp437",
            'import sys; print("┏━┓" if sys.stdout.encoding == "utf-8" else "+-+")',
            id="cp437-terminal-fallback",
        ),
    ],
)
def test_run_preserves_console_encoding(tmp_path: Path, encoding: str, script_text: str) -> None:
    script: Final[Path] = tmp_path / "console_output.py"
    script.write_text(script_text, encoding="utf-8")
    env: Final[dict[str, str]] = pipx_subprocess_env() | {"PIPX_DEFAULT_BACKEND": "pip", "PYTHONIOENCODING": encoding}

    direct_output: Final[bytes] = subprocess.run(
        [sys.executable, script],
        env=env,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout

    assert (
        subprocess.run(
            [sys.executable, "-m", "pipx", "run", script],
            env=env,
            stdout=subprocess.PIPE,
            check=True,
        ).stdout
        == direct_output
    )


@pytest.mark.parametrize(
    ("script_text", "expected_output"),
    [
        pytest.param(
            """
            # /// script
            # dependencies = []
            # ///
            from pathlib import Path
            Path({out!r}).write_text("explicit-empty")
            """,
            "explicit-empty",
            id="explicit-empty-dependencies",
        ),
        pytest.param(
            """
            # /// script
            # ///
            from pathlib import Path
            Path({out!r}).write_text("implicit-empty")
            """,
            "implicit-empty",
            id="implicit-empty-dependencies",
        ),
        pytest.param(
            """
            # /// script
            # dependencies = ["requests==2.31.0"]
            # ///

            # Check requests can be imported
            import requests
            # Check dependencies of requests can be imported
            import certifi
            # Check the installed version
            from pathlib import Path
            Path({out!r}).write_text(requests.__version__)
            """,
            "2.31.0",
            id="non-empty-dependencies",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_requirements(script_text: str, expected_output: str, tmp_path: Path) -> None:
    script: Final[Path] = tmp_path / "test.py"
    out: Final[Path] = tmp_path / "output.txt"
    script.write_text(
        textwrap.dedent(script_text.format(out=str(out))).strip(),
        encoding="utf-8",
    )
    run_pipx_cli_exit(["run", script.as_uri()])
    assert out.read_text() == expected_output


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_uv_script_rejects_an_inline_local_hash_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    wheel: Final[Path] = write_wheel(tmp_path / "release #1", "tool", "1.0")
    script: Final[Path] = tmp_path / "script.py"
    script.write_text(f'# /// script\n# dependencies = ["tool @ {wheel.as_uri()}"]\n# ///\n', encoding="utf-8")

    assert run_pipx_cli(["run", "--backend", "uv", str(script)]) == 1
    assert "Use --backend pip." in " ".join(capsys.readouterr().err.split())


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_with_uv_ignores_uv_toml_beside_script(tmp_path: Path) -> None:
    # uv fails on a malformed config file it discovers, so success proves it never read the one beside the script; a
    # sibling of PIPX_HOME, since a uv.toml above PIPX_HOME would still apply
    (script_dir := tmp_path / "scripts").mkdir()
    (script_dir / "uv.toml").write_text("index-url = [\n")
    out: Final[Path] = tmp_path / "output.txt"
    (script := script_dir / "test.py").write_text(
        f"# /// script\n# dependencies = []\n# ///\nfrom pathlib import Path\nPath({str(out)!r}).write_text('ran')\n"
    )

    run_pipx_cli_exit(["run", "--backend", "uv", str(script)], assert_exit=0)

    assert out.read_text() == "ran"


@pytest.mark.parametrize(
    ("requirement", "exit_code", "installed"),
    [
        pytest.param("helper", 0, ["helper-1.0.dist-info"], id="compatible"),
        pytest.param("helper==2.0", 1, [], id="conflict"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_with_constrains_script_dependencies_under_uv(
    tmp_path: Path, requirement: str, exit_code: int, installed: list[str]
) -> None:
    (script := tmp_path / "demo.py").write_text(f'# /// script\n# dependencies = ["{requirement}"]\n# ///\n')
    write_wheel(tmp_path, "helper", "1.0")
    write_wheel(tmp_path, "helper", "2.0")

    result: Final[subprocess.CompletedProcess[str]] = subprocess.run(
        [
            sys.executable,
            "-m",
            "pipx",
            "run",
            "--backend",
            "uv",
            "--with",
            "helper==1.0",
            f"--pip-args=--no-index --find-links={tmp_path.as_uri()}",
            str(script),
        ],
        capture_output=True,
        check=False,
        env=pipx_subprocess_env(),
        text=True,
    )

    assert (
        result.returncode,
        sorted(path.name for path in CTX.venv_cache.rglob("helper-*.dist-info")),
    ) == (exit_code, installed), result.stderr


@pytest.mark.parametrize(
    ("settings", "lock_name"),
    [
        pytest.param('# [tool.uv]\n# exclude-newer = "2025-01-01"\n', "other.py.lock", id="inline"),
        pytest.param("", "demo.py.lock", id="locked"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_with_refuses_to_discard_script_uv_settings(
    tmp_path: Path, settings: str, lock_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (script := tmp_path / "demo.py").write_text(f"# /// script\n# dependencies = []\n{settings}# ///\n")
    (tmp_path / lock_name).touch()

    assert run_pipx_cli(["run", "--backend", "uv", "--with", "helper==1.0", str(script)]) == 1

    assert "--with cannot preserve inline uv settings or a uv script lockfile." in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_preserves_uv_source_and_python_flags(tmp_path: Path) -> None:
    wheel: Final[Path] = write_wheel(tmp_path, "inline_helper", "2.0")
    (script := tmp_path / "demo.py").write_text(
        f'# /// script\n# dependencies = ["inline-helper"]\n# [tool.uv.sources]\n'
        f'# inline-helper = {{ path = "{wheel.name}" }}\n# ///\n'
        "import sys\nfrom importlib.metadata import version\nfrom pathlib import Path\n"
        'Path(sys.argv[1]).write_text(str(sys.flags.bytes_warning) + " " + version("inline-helper"))\n',
        encoding="utf-8",
    )
    result: Final[Path] = tmp_path / "result"
    run_pipx_cli_exit(["run", "--backend", "uv", "--python-args=-bb", str(script), str(result)], assert_exit=0)

    assert (result.read_text(), script.with_suffix(".py.lock").exists()) == ("2 2.0", False)


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_uses_its_lock_with_python_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wheels: Final[Path] = tmp_path / "wheels"
    write_wheel(wheels, "locked_helper", "3.0")
    (script := tmp_path / "demo.py").write_text(
        '# /// script\n# dependencies = ["locked-helper"]\n# ///\n'
        "from importlib.metadata import version\nfrom pathlib import Path\nimport sys\n"
        'Path(sys.argv[1]).write_text(version("locked-helper"))\n',
        encoding="utf-8",
    )
    subprocess.run([resolve_uv_binary(), "lock", "--script", script, "--no-index", "--find-links", wheels], check=True)
    monkeypatch.setenv("UV_FROZEN", "1")

    result: Final[Path] = tmp_path / "result"
    run_pipx_cli_exit(["run", "--backend", "uv", "--python-args=-bb", str(script), str(result)], assert_exit=0)
    assert result.read_text() == "3.0"


@pytest.mark.parametrize(
    "newline", [pytest.param("\n", id="lf"), pytest.param("\r\n", id="crlf"), pytest.param("\r", id="cr")]
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_installs_dependencies_after_byte_order_mark(tmp_path: Path, newline: str) -> None:
    write_wheel(tmp_path, "inline_helper", "1.3")
    (script := tmp_path / "demo.py").write_text(
        '# /// script\n# dependencies = ["inline-helper"]\n# ///\n'
        "from importlib.metadata import version\nfrom pathlib import Path\nimport sys\n"
        'Path(sys.argv[1]).write_text(version("inline-helper"))\n',
        encoding="utf-8-sig",
        newline=newline,
    )
    result: Final[Path] = tmp_path / "result"

    run_pipx_cli_exit(
        [
            "run",
            "--backend",
            "uv",
            f"--pip-args=--no-index --find-links={tmp_path.as_uri()}",
            str(script),
            str(result),
        ],
        assert_exit=0,
    )

    assert result.read_text() == "1.3"


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_upgrades_dependencies_after_byte_order_mark(tmp_path: Path) -> None:
    write_wheel(tmp_path, "inline_helper", "1.3")
    (script := tmp_path / "demo.py").write_text(
        '# /// script\n# dependencies = ["inline-helper"]\n# ///\n'
        "from importlib.metadata import version\nfrom pathlib import Path\nimport sys\n"
        'Path(sys.argv[1]).write_text(version("inline-helper"))\n',
        encoding="utf-8-sig",
    )
    result: Final[Path] = tmp_path / "result"
    args: Final[list[str]] = [
        "run",
        "--backend",
        "uv",
        f"--pip-args=--upgrade --no-index --find-links={tmp_path.as_uri()}",
        str(script),
        str(result),
    ]
    run_pipx_cli_exit(args, assert_exit=0)
    write_wheel(tmp_path, "inline_helper", "1.4")

    run_pipx_cli_exit(args, assert_exit=0)

    assert result.read_text() == "1.4"


@pytest.mark.parametrize(
    "dependencies", [pytest.param("[]", id="no-dependencies"), pytest.param('["inline-helper"]', id="dependencies")]
)
@pytest.mark.parametrize(
    ("option", "message"),
    [
        pytest.param("--system-site-packages", "is not supported by `pipx run` under the uv backend", id="venv"),
        pytest.param("--pip-args=--user", "has no `uv tool run` equivalent", id="pip"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_with_byte_order_mark_rejects_options_uv_lacks(
    tmp_path: Path, option: str, message: str, dependencies: str, capsys: pytest.CaptureFixture[str]
) -> None:
    write_wheel(tmp_path, "inline_helper", "1.3")
    (script := tmp_path / "demo.py").write_text(
        f"# /// script\n# dependencies = {dependencies}\n# ///\n", encoding="utf-8-sig"
    )

    assert run_pipx_cli(["run", "--backend", "uv", option, str(script)]) == 1

    assert message in " ".join(capsys.readouterr().err.split())


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_keeps_uv_settings_when_a_shebang_follows_the_byte_order_mark(tmp_path: Path) -> None:
    wheel: Final[Path] = write_wheel(tmp_path, "inline_helper", "1.3")
    (script := tmp_path / "demo.py").write_text(
        f'#!/usr/bin/env python\n# /// script\n# dependencies = ["inline-helper"]\n# [tool.uv.sources]\n'
        f'# inline-helper = {{ path = "{wheel.name}" }}\n# ///\n'
        "from importlib.metadata import version\nfrom pathlib import Path\nimport sys\n"
        'Path(sys.argv[1]).write_text(version("inline-helper"))\n',
        encoding="utf-8-sig",
    )
    result: Final[Path] = tmp_path / "result"

    run_pipx_cli_exit(["run", "--backend", "uv", str(script), str(result)], assert_exit=0)

    assert result.read_text() == "1.3"


@pytest.mark.parametrize("python_args", [pytest.param([], id="run"), pytest.param(["--python-args=-bb"], id="sync")])
@pytest.mark.parametrize(
    ("settings", "lock_name"),
    [
        pytest.param('# [tool.uv]\n# exclude-newer = "2025-01-01"\n', "other.py.lock", id="inline"),
        pytest.param("", "demo.py.lock", id="locked"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_with_settings_rejects_a_byte_order_mark(
    tmp_path: Path, settings: str, lock_name: str, python_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    (script := tmp_path / "demo.py").write_text(
        f"# /// script\n# dependencies = []\n{settings}# ///\n", encoding="utf-8-sig"
    )
    (tmp_path / lock_name).touch()

    assert run_pipx_cli(["run", "--backend", "uv", *python_args, str(script)]) == 1

    assert "uv ignores script metadata after a byte order mark." in capsys.readouterr().err


@pytest.mark.skipif(WIN, reason="Creating symlinks may require privileges on Windows")
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_resolves_sources_beside_its_real_path(tmp_path: Path) -> None:
    (scripts := tmp_path / "scripts").mkdir()
    wheel: Final[Path] = write_wheel(scripts, "inline_helper", "1.3")
    (script := scripts / "demo.py").write_text(
        f'# /// script\n# dependencies = ["inline-helper"]\n# [tool.uv.sources]\n'
        f'# inline-helper = {{ path = "{wheel.name}" }}\n# ///\n'
        "from importlib.metadata import version\nfrom pathlib import Path\nimport sys\n"
        'Path(sys.argv[1]).write_text(version("inline-helper"))\n',
        encoding="utf-8",
    )
    (alias := tmp_path / "shortcut.py").symlink_to(script)
    result: Final[Path] = tmp_path / "result"

    run_pipx_cli_exit(["run", "--backend", "uv", str(alias), str(result)], assert_exit=0)

    assert result.read_text() == "1.3"


@pytest.mark.skipif(WIN, reason="POSIX directory permissions")
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_script_needs_a_private_lock_location(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (shared := tmp_path / "shared").mkdir()
    shared.chmod(0o1777)
    (script := shared / "demo.py").write_text("# /// script\n# dependencies = []\n# ///\n")

    assert run_pipx_cli(["run", "--backend", "uv", str(script)]) == 1

    assert "uv needs a script lock location only you can change" in capsys.readouterr().err


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param('# [tool.uv.exclude-newer-package]\n# example = "2025-01-01"\n', id="package"),
        pytest.param(
            '# [[tool.uv.index]]\n# url = "https://example.invalid/simple"\n# exclude-newer = false\n', id="index"
        ),
        pytest.param(
            '# [[tool.uv.index]]\n# url = "https://example.invalid/simple"\n'
            '# exclude-newer-package = { example = "2025-01-01" }\n',
            id="index-package",
        ),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_script_refuses_scoped_cutoffs_with_cooldown(
    settings: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (script := tmp_path / "demo.py").write_text(
        f'# /// script\n# dependencies = []\n{settings}# ///\nprint("ran")\n',
        encoding="utf-8",
    )

    assert run_pipx_cli(["run", "--backend", "uv", "--cooldown", "7", str(script)]) == 1

    output = capsys.readouterr()
    assert ("upload cutoffs conflict with a pipx cooldown" in output.err, output.out) == (True, "")


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param("./{wheel}", id="wheel-path"),
        pytest.param("helper @ ./{wheel}", id="named-reference"),
        pytest.param("helper @ file:./{wheel}", id="relative-file-url"),
        pytest.param("helper @ {uri}", id="file-url"),
        pytest.param("helper @ ${{PIPX_TEST_WHEEL_URI}}", id="url-from-environment"),
        pytest.param("helper @ ${{PROJECT_ROOT}}/{wheel}", id="project-root"),
        pytest.param("helper @ file://${{PROJECT_ROOT}}/{wheel}", id="file-url-project-root"),
        pytest.param("helper @ file:///${{PROJECT_ROOT}}/{wheel}", id="absolute-file-url-project-root"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_with_relative_wheel_releases_script_cache_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, extra: str
) -> None:
    monkeypatch.chdir(tmp_path)
    wheel_dir: Final[Path] = tmp_path / "${PIPX_TEST_UNSET}"
    wheel_dir.mkdir()
    wheel: Final[Path] = write_wheel(wheel_dir, "helper", "1.0")
    monkeypatch.setenv("PIPX_TEST_WHEEL_URI", wheel.as_uri())
    monkeypatch.delenv("PIPX_TEST_UNSET", raising=False)
    monkeypatch.delenv("PROJECT_ROOT", raising=False)
    (script := tmp_path / "demo.py").write_text("# /// script\n# dependencies = []\n# ///\n")

    def handover(cmd: Sequence[str | Path], *, env: dict[str, str]) -> NoReturn:
        bin_path: Final[Path] = Path(cmd[0]).parent
        venv_dir: Final[Path] = bin_path.parent
        assert (env["VIRTUAL_ENV"], env["PATH"].split(os.pathsep)[0]) == (str(venv_dir), str(bin_path))
        with VenvContainer(CTX.venv_cache).venv_lock(venv_dir.parent).acquire(timeout=0):
            raise SystemExit(0)

    mocker.patch("pipx.commands.run.exec_app", autospec=True, side_effect=handover)
    run_pipx_cli_exit(
        [
            "run",
            "--backend",
            "uv",
            "--with",
            extra.format(wheel=wheel.relative_to(tmp_path).as_posix(), uri=wheel.as_uri()),
            str(script),
        ],
        assert_exit=0,
    )

    assert len(list(CTX.venv_cache.rglob("helper-1.0.dist-info"))) == 1


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_rechecks_variable_references(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (script := tmp_path / "demo.py").write_text("# /// script\n# dependencies = []\n# ///\n")
    args: Final[list[str]] = ["run", "--backend", "uv", "--with", "helper @ ${PIPX_TEST_WHEEL_URI}", str(script)]
    monkeypatch.setenv("PIPX_TEST_WHEEL_URI", write_wheel(tmp_path, "helper", "1.0").as_uri())
    run_pipx_cli_exit(args, assert_exit=0)
    monkeypatch.setenv("PIPX_TEST_WHEEL_URI", write_wheel(tmp_path, "helper", "2.0").as_uri())

    run_pipx_cli_exit(args, assert_exit=0)

    assert sorted(path.name for path in CTX.venv_cache.rglob("helper-*.dist-info")) == [
        "helper-1.0.dist-info",
        "helper-2.0.dist-info",
    ]


@pytest.mark.parametrize("flag", [pytest.param("--refresh", id="refresh"), pytest.param("--no-cache", id="no-cache")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_passes_cache_option_to_uv(tmp_path: Path, flag: str, caplog: pytest.LogCaptureFixture) -> None:
    (script := tmp_path / "demo.py").write_text("# /// script\n# dependencies = []\n# ///\n")
    wheel: Final[Path] = write_wheel(tmp_path, "helper", "1.0")

    run_pipx_cli_exit(["run", "--backend", "uv", flag, "--with", str(wheel), str(script)], assert_exit=0)

    assert [
        flag in record.getMessage().split()
        for record in caplog.records
        if " pip install --python " in record.getMessage()
    ] == [True]


@pytest.mark.parametrize("extra", [pytest.param([], id="uv-run"), pytest.param(["--with", "{wheel}"], id="managed")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_run_accepts_no_cache_and_its_pip_alias(tmp_path: Path, extra: list[str]) -> None:
    wheel: Final[Path] = write_wheel(tmp_path, "helper", "1.0")
    output: Final[Path] = tmp_path / "output.txt"
    (script := tmp_path / "demo.py").write_text(
        f"# /// script\n# dependencies = []\n# ///\nfrom pathlib import Path\nPath({str(output)!r}).write_text('ran')\n"
    )
    flags: Final[list[str]] = [*(arg.format(wheel=wheel) for arg in extra), "--no-cache", "--pip-args=--no-cache-dir"]

    run_pipx_cli_exit(["run", "--backend", "uv", *flags, str(script)], assert_exit=0)

    assert output.read_text() == "ran"


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_with_refresh_keeps_the_environment_a_script_is_using(tmp_path: Path, mocker: MockerFixture) -> None:
    wheel: Final[Path] = write_wheel(tmp_path, "helper", "1.0")
    (script := tmp_path / "demo.py").write_text("# /// script\n# dependencies = []\n# ///\n")
    args: Final[list[str]] = ["run", "--backend", "uv", "--with", str(wheel)]
    environments: Final[list[Path]] = []

    def handover(_cmd: Sequence[str | Path], *, env: dict[str, str]) -> NoReturn:
        environments.append(Path(env["VIRTUAL_ENV"]))
        raise SystemExit(0)

    mocker.patch("pipx.commands.run.exec_app", autospec=True, side_effect=handover)
    run_pipx_cli_exit([*args, str(script)], assert_exit=0)
    used: Final[Path] = environments[0]
    cache_dir: Final[Path] = used.parent
    with FileLock(cache_dir.with_name(f".{cache_dir.name}.run-test.lock")):
        run_pipx_cli_exit([*args, "--refresh", str(script)], assert_exit=0)

    assert (
        environments[1] != used,
        (cache_dir / "pipx_expired_venv").is_file(),
        environments[1].exists(),
    ) == (True, True, False)


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_script_uv_releases_cache_lock_before_handover(tmp_path: Path, mocker: MockerFixture) -> None:
    def handover(_cmd: Sequence[str | Path], env: dict[str, str]) -> NoReturn:
        # raises Timeout while held; exec_app waits for the script on Windows, so the lock would outlive the handover
        with VenvContainer(CTX.venv_cache).venv_lock(Path(env["VIRTUAL_ENV"])).acquire(timeout=0):
            raise SystemExit(0)

    mocker.patch("pipx.commands.run_uv.exec_app", autospec=True, side_effect=handover)
    (script := tmp_path / "test.py").write_text("# /// script\n# dependencies = []\n# ///\n")

    run_pipx_cli_exit(["run", "--backend", "uv", str(script)], assert_exit=0)


@pytest.fixture
def uv_script(
    pipx_temp_env: None,  # ruff:ignore[unused-function-argument]  # the temp env must be active while running
    tmp_path: Path,
) -> Path:
    if shutil.which("uv") is None:
        pytest.skip("needs the uv binary")
    (script := tmp_path / "test.py").write_text("# /// script\n# dependencies = []\n# ///\n")
    return script


@pytest.fixture
def run_beside_running_uv_script(uv_script: Path, mocker: MockerFixture) -> Callable[[list[str], str], Path]:
    # exec_app waits for the script on Windows, so the handover runs it and then stands in for it still running there
    # while another pipx process runs the same script
    def run(flags: list[str], planted: str) -> Path:
        venv_dirs: Final[list[Path]] = []

        def handover(cmd: Sequence[str | Path], env: dict[str, str]) -> NoReturn:
            subprocess.run([str(arg) for arg in cmd], env=env, check=True)
            venv_dirs.append(venv_dir := Path(env["VIRTUAL_ENV"]))
            (venv_dir / planted).touch()
            subprocess.run(
                [sys.executable, "-m", "pipx", "run", "--backend", "uv", *flags, str(uv_script)],
                env=pipx_subprocess_env(),
                check=True,
            )
            raise SystemExit(0)

        mocker.patch("pipx.commands.run_uv.exec_app", autospec=True, side_effect=handover)
        run_pipx_cli_exit(["run", "--backend", "uv", str(uv_script)], assert_exit=0)
        # autospec refuses to wrap a mock, so a test patching exec_app again needs the original back
        mocker.stopall()
        return venv_dirs[0]

    return run


@pytest.mark.parametrize(
    ("flags", "planted"),
    [
        pytest.param(["--no-cache"], "running", id="no-cache"),
        pytest.param(["--refresh"], "running", id="refresh"),
        pytest.param([], "pipx_expired_venv", id="expired"),
    ],
)
def test_run_script_uv_keeps_environment_a_running_script_uses(
    run_beside_running_uv_script: Callable[[list[str], str], Path], flags: list[str], planted: str
) -> None:
    assert (run_beside_running_uv_script(flags, planted) / planted).is_file()


def test_run_script_uv_rebuilds_environment_refreshed_while_running(
    run_beside_running_uv_script: Callable[[list[str], str], Path], uv_script: Path, mocker: MockerFixture
) -> None:
    venv_dir: Final[Path] = run_beside_running_uv_script(["--refresh"], "running")

    def handover(_cmd: Sequence[str | Path], env: dict[str, str]) -> NoReturn:
        raise SystemExit((Path(env["VIRTUAL_ENV"]), (venv_dir / "running").exists()))

    mocker.patch("pipx.commands.run_uv.exec_app", autospec=True, side_effect=handover)

    with pytest.raises(SystemExit) as sys_exit:
        run_pipx_cli(["run", "--backend", "uv", str(uv_script)])

    assert sys_exit.value.code == (venv_dir, False)


def test_run_script_uv_leaves_no_run_lock_files(uv_script: Path, mocker: MockerFixture) -> None:
    venv_dirs: Final[list[Path]] = []

    def handover(_cmd: Sequence[str | Path], env: dict[str, str]) -> NoReturn:
        venv_dirs.append(Path(env["VIRTUAL_ENV"]))
        raise SystemExit(0)

    mocker.patch("pipx.commands.run_uv.exec_app", autospec=True, side_effect=handover)
    run_pipx_cli_exit(["run", "--backend", "uv", str(uv_script)], assert_exit=0)
    # what a run that handed its process over to uv leaves
    venv_dirs[0].with_name(f".{venv_dirs[0].name}.run-ended.lock").touch()

    run_pipx_cli_exit(["run", "--backend", "uv", str(uv_script)], assert_exit=0)

    assert list(CTX.venv_cache.glob(".*.run-*.lock")) == []


@pytest.mark.skipif(not WIN, reason="on POSIX pipx hands its process to uv, so it cannot remove the environment after")
def test_run_script_uv_removes_its_own_environment_once_done(
    run_beside_running_uv_script: Callable[[list[str], str], Path],
) -> None:
    venv_dir: Final[Path] = run_beside_running_uv_script(["--no-cache"], "running")

    assert [path for path in CTX.venv_cache.iterdir() if path.is_dir()] == [venv_dir]


@pytest.mark.parametrize(
    ("second_links", "second_flags"),
    [
        pytest.param("new", [], id="changed-find-links"),
        pytest.param("old", ["--refresh"], id="refresh"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_uv_rebuilds_for_new_request(
    demodep_version_script: tuple[Path, Path],
    second_links: str,
    second_flags: list[str],
    publish_demodep: Callable[[str, str], Path],
) -> None:
    script, out = demodep_version_script
    run_pipx_cli_exit(
        ["run", "--backend", "uv", f"--pip-args=--find-links={publish_demodep('old', '1.0')}", str(script)],
        assert_exit=0,
    )
    links: Final[Path] = publish_demodep(second_links, "2.0")

    run_pipx_cli_exit(["run", "--backend", "uv", *second_flags, f"--pip-args=--find-links={links}", str(script)])

    assert out.read_text() == "2.0"


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_cache_tracks_relative_wheelhouses(
    demodep_version_script: tuple[Path, Path],
    publish_demodep: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, out = demodep_version_script
    command = ["run", "--backend", "uv", "--pip-args=--no-index --find-links=wheels", str(script)]
    monkeypatch.chdir(publish_demodep("first/wheels", "1.1").parent)
    run_pipx_cli_exit(command, assert_exit=0)
    monkeypatch.chdir(publish_demodep("second/wheels", "2.2").parent)
    run_pipx_cli_exit(command, assert_exit=0)

    assert out.read_text() == "2.2"


@pytest.mark.parametrize("flags", [pytest.param([], id="native"), pytest.param(["--python-args=-bb"], id="managed")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_uses_a_single_wheelhouse(
    demodep_version_script: tuple[Path, Path], publish_demodep: Callable[[str, str], Path], flags: list[str]
) -> None:
    script, out = demodep_version_script
    links: Final[Path] = publish_demodep("local, wheels", "2.1")

    run_pipx_cli_exit(
        ["run", "--backend", "uv", *flags, f'--pip-args=--no-index --find-links "{links}"', str(script)], 0
    )

    assert out.read_text() == "2.1"


@pytest.mark.parametrize("flags", [pytest.param([], id="native"), pytest.param(["--python-args=-bb"], id="managed")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_uv_script_requires_a_wheelhouse_operand(
    demodep_version_script: tuple[Path, Path], flags: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    script, _ = demodep_version_script

    assert run_pipx_cli(["run", "--backend", "uv", *flags, "--pip-args=--find-links --no-index", str(script)]) == 1

    assert "Missing value for '--find-links' in --pip-args." in capsys.readouterr().err


@pytest.mark.parametrize("flags", [pytest.param([], id="native"), pytest.param(["--python-args=-bb"], id="managed")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_uv_script_uses_a_configured_default_index(
    demodep_version_script: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    script, out = demodep_version_script
    index: Final[Path] = tmp_path / "indexes" / "packages"
    wheel: Final[Path] = write_wheel(index / "demodep", "demodep", "3.3")
    wheel.with_name("index.html").write_text(f'<a href="{wheel.name}">{wheel.name}</a>', encoding="utf-8")
    (config := tmp_path / "uv.toml").write_text(
        f'[[index]]\nname = "team"\nurl = "{index.as_uri()}"\nexplicit = true\n', encoding="utf-8"
    )
    monkeypatch.setenv("UV_CONFIG_FILE", str(config))
    monkeypatch.setenv("UV_PREVIEW_FEATURES", "index-by-name")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "team").mkdir()

    run_pipx_cli_exit(["run", "--backend", "uv", *flags, "--index-url", "team", str(script)], 0)

    assert out.read_text() == "3.3"


@pytest.fixture
def demodep_version_script(tmp_path: Path) -> tuple[Path, Path]:
    out: Final[Path] = tmp_path / "output.txt"
    (script := tmp_path / "test.py").write_text(
        "# /// script\n# dependencies = ['demodep']\n# ///\nfrom importlib.metadata import version\n"
        f"from pathlib import Path\nPath({str(out)!r}).write_text(version('demodep'))\n"
    )
    return script, out


@pytest.fixture
def publish_demodep(tmp_path: Path) -> Callable[[str, str], Path]:
    def publish(links_name: str, version: str) -> Path:
        return write_wheel(tmp_path / links_name, "demodep", version).parent

    return publish


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_rebuilds_after_installer_env_changes(
    demodep_version_script: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    publish_demodep: Callable[[str, str], Path],
) -> None:
    script, out = demodep_version_script
    monkeypatch.setenv("PIP_FIND_LINKS", str(publish_demodep("old", "1.0")))
    run_pipx_cli_exit(["run", "--backend", "pip", str(script)], assert_exit=0)
    monkeypatch.setenv("PIP_FIND_LINKS", str(publish_demodep("new", "2.0")))

    run_pipx_cli_exit(["run", "--backend", "pip", str(script)])

    assert out.read_text() == "2.0"


@pytest.mark.parametrize(
    ("backend", "variable"),
    [
        pytest.param("pip", "PIP_FIND_LINKS", id="pip"),
        pytest.param("uv", "UV_FIND_LINKS", id="uv"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_cache_follows_a_relative_installer_source(
    demodep_version_script: tuple[Path, Path],
    publish_demodep: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    variable: str,
) -> None:
    script, output = demodep_version_script
    first: Final[Path] = publish_demodep("first/links", "1.0").parent
    second: Final[Path] = publish_demodep("second/links", "2.0").parent
    monkeypatch.setenv(variable, "./links")
    args: Final[list[str]] = ["run", "--backend", backend, "--python-args=-bb", str(script)]
    monkeypatch.chdir(first)
    run_pipx_cli_exit(args, assert_exit=0)
    assert output.read_text() == "1.0"
    monkeypatch.chdir(second)
    run_pipx_cli_exit(args, assert_exit=0)
    assert output.read_text() == "2.0"


@pytest.fixture
def run_demodep_script(tmp_path: Path, publish_demodep: Callable[[str, str], Path]) -> Callable[[str], set[Path]]:
    (script := tmp_path / "test.py").write_text("# /// script\n# dependencies = ['demodep']\n# ///\nimport demodep\n")
    links: Final[Path] = publish_demodep("links", "1.0")

    def run(backend: str) -> set[Path]:
        run_pipx_cli_exit(["run", "--backend", backend, f"--pip-args=--find-links={links}", str(script)], assert_exit=0)
        return {path for path in CTX.venv_cache.iterdir() if path.is_dir()}

    return run


@pytest.mark.parametrize(
    ("backend", "variable", "value"),
    [
        pytest.param("pip", "PIP_TIMEOUT", "60", id="pip-timeout"),
        pytest.param("pip", "PIP_timeout", "60", id="pip-timeout-lower-case"),
        pytest.param("pip", "PIP_NO-COLOR", "1", id="pip-no-color-dashed"),
        pytest.param("uv", "UV_RUN_RECURSION_DEPTH", "1", id="uv-run-recursion-depth"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_cache_key_ignores_unrelated_installer_env(
    monkeypatch: pytest.MonkeyPatch,
    run_demodep_script: Callable[[str], set[Path]],
    backend: str,
    variable: str,
    value: str,
) -> None:
    first: Final[set[Path]] = run_demodep_script(backend)
    monkeypatch.setenv(variable, value)

    assert run_demodep_script(backend) == first


@pytest.mark.parametrize(
    ("backend", "variable", "value"),
    [
        pytest.param("pip", "PIP_PRE", "1", id="pip-pre"),
        pytest.param("pip", "PIP_index_url", "file:///pipx-missing-index", id="pip-index-url-lower-case"),
        pytest.param("pip", "PIP_PIPX_UNLISTED", "1", id="pip-unlisted"),
        pytest.param("uv", "UV_PRERELEASE", "allow", id="uv-prerelease"),
        pytest.param("uv", "UV_PYTHON_INSTALL_MIRROR", "https://mirror.invalid", id="uv-python-install-mirror"),
        pytest.param("uv", "UV_PIPX_UNLISTED", "1", id="uv-unlisted"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_cache_key_follows_resolution_installer_env(
    monkeypatch: pytest.MonkeyPatch,
    run_demodep_script: Callable[[str], set[Path]],
    backend: str,
    variable: str,
    value: str,
) -> None:
    first: Final[set[Path]] = run_demodep_script(backend)
    monkeypatch.setenv(variable, value)

    assert len(run_demodep_script(backend) - first) == 1


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_requirements_and_cli_with_pip_backend(tmp_path: Path) -> None:
    script: Final[Path] = tmp_path / "test.py"
    out: Final[Path] = tmp_path / "output.txt"
    script.write_text(
        textwrap.dedent(
            f"""
            # /// script
            # dependencies = ["requests==2.31.0"]
            # ///

            import black
            import requests
            from pathlib import Path

            Path({str(out)!r}).write_text(f"requests={{requests.__version__}}, package={{black.__name__}}")
            """
        ).strip(),
        encoding="utf-8",
    )

    run_pipx_cli_exit(
        ["run", "--backend", "pip", "--with", PKG["black"]["spec"], script.as_uri()],
        assert_exit=0,
    )
    assert out.read_text() == "requests=2.31.0, package=black"

    out.unlink()
    run_pipx_cli_exit(["run", "--backend", "pip", script.as_uri()], assert_exit=1)
    assert not out.exists()


@pytest.fixture
def pycowsay_script(tmp_path: Path) -> tuple[Path, Path]:
    output: Final[Path] = tmp_path / "output.txt"
    (script := tmp_path / "test.py").write_text(
        textwrap.dedent(
            f"""
            # /// script
            # dependencies = ["pycowsay==0.0.0.2"]
            # ///

            from pathlib import Path
            Path({str(output)!r}).write_text("done")
            """
        ).strip(),
        encoding="utf-8",
    )
    return script, output


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_cooldown(
    package_cache_dir: Path, pycowsay_script: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    script, output = pycowsay_script

    run_pipx_cli_exit(
        [
            "run",
            "--backend",
            "pip",
            "--cooldown",
            "7",
            f"--pip-args=--no-index --find-links={package_cache_dir}",
            script.as_uri(),
        ],
        assert_exit=0,
    )

    assert (output.read_text(encoding="utf-8"), "--uploaded-prior-to P7D" in caplog.text) == ("done", True)


@pytest.mark.parametrize("target", [pytest.param("pycowsay", id="package"), pytest.param("{script}", id="script")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_refuses_two_upload_cutoffs(
    target: str, pycowsay_script: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    script, output = pycowsay_script

    assert run_pipx_cli([
        "run",
        "--backend",
        "pip",
        "--cooldown",
        "7",
        "--pip-args=--uploaded-prior-to=P30D",
        target.format(script=script),
    ])

    assert (
        "cannot use --uploaded-prior-to together with a pipx cooldown" in unwrap_log_text(capsys.readouterr().err),
        output.exists(),
    ) == (True, False)


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_script_resolves_relative_find_links(
    root: Path, pycowsay_script: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    script, output = pycowsay_script
    monkeypatch.chdir(root)

    run_pipx_cli_exit(
        [
            "run",
            "--backend",
            "pip",
            f"--pip-args=--no-index --find-links=.pipx_tests/package_cache/{PACKAGE_CACHE_DIR_NAME}",
            str(script),
        ],
        assert_exit=0,
    )

    assert output.read_text(encoding="utf-8") == "done"


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_requirements_old(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script: Final[Path] = tmp_path / "test.py"
    script.write_text(
        textwrap.dedent(
            """
                # /// pyproject
                # run.requirements = ["requests==2.31.0"]
                # ///
                import requests
            """
        ).strip(),
        encoding="utf-8",
    )
    assert run_pipx_cli(["run", script.as_uri()]) == 1
    assert "Use `# /// script`" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_correct_traceback(capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    script: Final[Path] = tmp_path / "test.py"
    script.write_text(
        textwrap.dedent(
            """
                raise RuntimeError("Should fail")
            """
        ).strip()
    )

    with pytest.raises(SystemExit):
        run_pipx_cli(["run", str(script)])

    assert "test.py" in capfd.readouterr().err


@pytest.mark.parametrize(
    "header",
    [
        pytest.param("", id="plain"),
        pytest.param('# /// script\n# dependencies = ["packaging"]\n# ///\nimport packaging\n', id="with-requirements"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_args(tmp_path: Path, header: str) -> None:
    script: Final[Path] = tmp_path / "test.py"
    out: Final[Path] = tmp_path / "output.txt"
    script.write_text(
        f"{header}import sys\nfrom pathlib import Path\nPath({str(out)!r}).write_text(str(int(sys.argv[1]) + 1))"
    )

    run_pipx_cli_exit(["run", script.as_uri(), "1"])

    assert out.read_text() == "2"


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_failing_requirements(capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    script: Final[Path] = tmp_path / "test.py"
    script.write_text(
        textwrap.dedent(
            """
                # /// script
                # dependencies = ["will_fail @ git+https://0.0.0.0/will_fail.git"]
                # ///
                import will_fail
            """
        ).strip()
    )
    assert run_pipx_cli(["run", str(script)]) != 0
    assert "Error installing will_fail @ git+https://0.0.0.0/will_fail.git." in capfd.readouterr().err

    # a venv kept from the failed install would run the script, which then fails with ModuleNotFoundError
    assert run_pipx_cli(["run", str(script)]) != 0

    err: Final[str] = capfd.readouterr().err
    assert "ModuleNotFoundError: No module named 'will_fail'" not in err
    assert "Error installing will_fail @ git+https://0.0.0.0/will_fail.git." in err


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_script_interrupted_venv_creation_expires_cache(
    inline_script: Path,
    mocker: MockerFixture,
    capfd: pytest.CaptureFixture[str],
    before_venv_subprocess: Callable[[Path, Callable[[], None]], None],
) -> None:
    def interrupt() -> None:
        raise KeyboardInterrupt

    before_venv_subprocess(CTX.venv_cache, interrupt)
    assert run_pipx_cli(["run", "--backend", "pip", str(inline_script)]) == 1
    mocker.stopall()
    mocker.patch("os.execvpe", autospec=True, side_effect=execvpe_via_subprocess)

    run_pipx_cli_exit(["run", "--backend", "pip", str(inline_script)], assert_exit=0)

    assert capfd.readouterr().out.splitlines()[-1] == "installed"


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_script_rebuilds_incomplete_cached_environment(
    inline_script: Path, mocker: MockerFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    mocker.patch("os.execvpe", autospec=True, side_effect=execvpe_via_subprocess)
    run_pipx_cli_exit(["run", "--backend", "pip", str(inline_script)], assert_exit=0)
    [ready] = list(CTX.venv_cache.glob("*/venv-*.ready"))
    prior_dir: Final[Path] = ready.with_suffix("")

    run_pipx_cli_exit(["run", "--backend", "pip", str(inline_script)], assert_exit=0)
    assert list(ready.parent.glob("venv-*.ready")) == [ready]
    ready.unlink()

    run_pipx_cli_exit(["run", "--backend", "pip", str(inline_script)], assert_exit=0)

    [replacement] = list(ready.parent.glob("venv-*.ready"))
    assert (
        prior_dir.is_dir(),
        replacement != ready,
        capfd.readouterr().out.splitlines()[-1],
    ) == (True, True, "installed")


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_package_install_failure_expires_cache(package_cache_dir: Path) -> None:
    # the find links carry a current pip: when this test builds the session's shared libs, a bare --no-index would
    # fail their pip reinstall and leave the base interpreter's bundled pip for later tests on this worker
    pip_args: Final[str] = f"--pip-args=--no-index --find-links={package_cache_dir}"

    assert run_pipx_cli(["run", "--backend", "pip", pip_args, "--spec", "pipx-missing-package", "missing-app"]) == 1

    assert len(list(CTX.venv_cache.glob("*/pipx_expired_venv"))) == 1


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_app_not_found_keeps_cache(caplog: pytest.LogCaptureFixture) -> None:
    assert run_pipx_cli(["run", "--spec", "pycowsay", "pycowsayy"]) == 1
    caplog.set_level(logging.INFO)

    run_pipx_cli_exit(["run", "--spec", "pycowsay", "pycowsay", "hi"], assert_exit=0)

    assert "Reusing cached venv" in caplog.text


@pytest.mark.usefixtures("pipx_ultra_temp_env")
def test_pip_args_forwarded_to_shared_libs(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    # an empty env makes the next command upgrade the shared libs, which --no-index must then fail
    assert shared_libs.SHARED_LIBS.needs_upgrade

    assert run_pipx_cli(["run", "--verbose", "--pip-args=--no-index", "pycowsay", "hello"]) != 0

    assert "ERROR: Could not find a version that satisfies the requirement pip" in capsys.readouterr().err
    assert "Upgrading shared libraries in" in caplog.text
    assert "Failed to upgrade shared libraries" in caplog.text


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_invalid_requirement(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    script: Final[Path] = tmp_path / "test.py"
    script.write_text(
        textwrap.dedent(
            """
                # /// script
                # dependencies = ["this is an invalid requirement"]
                # ///
                print()
            """
        ).strip()
    )

    assert run_pipx_cli(["run", script.as_uri()]) == 1

    assert "Invalid requirement this is an invalid requirement" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses file descriptor")
def test_run_script_by_file_descriptor(monkeypatch: pytest.MonkeyPatch, hello_script: tuple[Path, Path]) -> None:
    script, out = hello_script
    read_fd, write_fd = os.pipe()
    os.write(write_fd, script.read_bytes())
    os.close(write_fd)
    monkeypatch.chdir(script.parent)

    try:
        run_pipx_cli_exit(["run", f"/dev/fd/{read_fd}"])
    finally:
        os.close(read_fd)

    assert out.read_text() == "Hello, world!"


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="uses windows version format")
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_windows_python_version(tmp_path: Path) -> None:
    script: Final[Path] = tmp_path / "test.py"
    out: Final[Path] = tmp_path / "output.txt"
    script.write_text(
        textwrap.dedent(
            f"""
                import sys
                from pathlib import Path
                Path({str(out)!r}).write_text(sys.version)
            """
        ).strip()
    )
    version: Final[str] = f"{sys.version_info.major}.{sys.version_info.minor}"

    run_pipx_cli_exit(["run", script.as_uri(), "--python", version])

    assert version in out.read_text()


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_verify_script_name_provided(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    (tmp_path / "black").mkdir()

    run_pipx_cli_exit(["run", "black"])

    assert "black" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_shared_lib_as_app(capfd: pytest.CaptureFixture[str]) -> None:
    run_pipx_cli_exit(["run", "pip", "--help"])

    assert "pip <command> [options]" in capfd.readouterr().out


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_local_path_entry_point(
    caplog: pytest.LogCaptureFixture,
    empty_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(empty_project.parent)
    caplog.set_level(logging.INFO)

    run_pipx_cli_exit(["run", f".{os.sep}{empty_project.name}"])

    assert "Using discovered entry point for 'pipx run'" in caplog.text


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_local_dir_without_special_chars_infers_app(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    backend: str,
) -> None:
    # canonicalize_name leaves dist/my-app unchanged, so only its path separator marks it as a local project
    project_dir: Final[Path] = tmp_path / "dist" / "my-app"
    shutil.copytree(root / "testdata" / "empty_project", project_dir)
    pyproject: Final[Path] = project_dir / "pyproject.toml"
    declared: Final[str] = (
        'scripts.empty-project = "empty_project.main:cli"\n'
        'entry-points."pipx.run".empty-project = "empty_project.main:cli"'
    )
    pyproject.write_text(pyproject.read_text().replace(declared, 'scripts.renamed = "empty_project.main:main"'))
    monkeypatch.chdir(tmp_path)

    run_pipx_cli_exit(["run", "--backend", backend, f"dist{os.sep}my-app"], assert_exit=0)

    assert "NOTE: running app 'renamed' from 'empty-project'" in capsys.readouterr().out


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_spec_app_ignores_file_named_like_app(
    empty_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    *,
    backend: str,
) -> None:
    # the package-named pipx.run entry point stands in only for an app pipx inferred, never for one the user named
    (empty_project / "empty_project" / "main.py").write_text(
        "import sys\n\n\ndef deploy():\n    print('deployed', *sys.argv[1:])\n\n\n"
        "def check():\n    print('checked', *sys.argv[1:])\n"
    )
    pyproject: Final[Path] = empty_project / "pyproject.toml"
    declared: Final[str] = (
        'scripts.empty-project = "empty_project.main:cli"\n'
        'entry-points."pipx.run".empty-project = "empty_project.main:cli"'
    )
    pyproject.write_text(
        pyproject.read_text().replace(
            declared,
            'scripts.check-app = "empty_project.main:check"\n'
            'entry-points."pipx.run".empty-project = "empty_project.main:deploy"',
        )
    )
    monkeypatch.chdir(empty_project.parent)
    (empty_project.parent / "check-app").touch()

    run_pipx_cli_exit(
        ["run", "--backend", backend, "--spec", str(empty_project), "check-app", "production"], assert_exit=0
    )

    assert capfd.readouterr().out.splitlines()[-1] == "checked production"


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        pytest.param("", "deployed", id="package-fallback"),
        pytest.param(
            'entry-points."pipx.run".empty-project = "empty_project.main:check"\n'
            'scripts.alternate = "empty_project.main:alternate"\n',
            "checked",
            id="exact-match",
        ),
    ],
)
@pytest.mark.parametrize(
    ("cache_args", "reuse_cache"),
    [pytest.param([], True, id="reuse"), pytest.param(["--no-cache"], False, id="rebuild")],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_local_path_selects_the_same_entry_point_from_cache(
    empty_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    *,
    entries: str,
    expected: str,
    cache_args: list[str],
    reuse_cache: bool,
) -> None:
    (empty_project / "empty_project" / "main.py").write_text(
        "def deploy():\n    print('deployed')\n\n"
        "def check():\n    print('checked')\n\n"
        "def alternate():\n    print('alternate')\n",
        encoding="utf-8",
    )
    pyproject: Final[Path] = empty_project / "pyproject.toml"
    pyproject.write_text(
        pyproject
        .read_text()
        .replace('name = "empty-project"', 'name = "Empty_Project"')
        .replace('scripts.empty-project = "empty_project.main:cli"\n', "")
        .replace(
            '"pipx.run".empty-project = "empty_project.main:cli"',
            '"pipx.run".Empty_Project = "empty_project.main:deploy"',
        )
        + f'\n{entries}\n[tool.flit.module]\nname = "empty_project"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(empty_project.parent)

    app_args: Final[list[str]] = ["--backend", "uv", f".{os.sep}{empty_project.name}"]
    run_pipx_cli_exit(["run", *app_args], assert_exit=0)
    first: Final[str] = capfd.readouterr().out.splitlines()[-1]
    marker: Final[Path] = next(path for path in CTX.venv_cache.iterdir() if path.is_dir()) / "cache-marker"
    marker.touch()
    run_pipx_cli_exit(["run", *cache_args, *app_args], assert_exit=0)

    assert (first, capfd.readouterr().out.splitlines()[-1], marker.exists()) == (expected, expected, reuse_cache)


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.parametrize(
    ("cache_flags", "reuses_cache"),
    [
        pytest.param((), True, id="reuse"),
        pytest.param(("--refresh",), False, id="refresh"),
        pytest.param(("--no-cache",), False, id="no-cache"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_cached_local_dir_keeps_pipx_run_entry_point(
    empty_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    backend: str,
    cache_flags: tuple[str, ...],
    reuses_cache: bool,
) -> None:
    pyproject: Final[Path] = empty_project / "pyproject.toml"
    pyproject.write_text(
        pyproject
        .read_text(encoding="utf-8")
        .replace('scripts.empty-project = "empty_project.main:cli"', 'scripts.renamed = "empty_project.main:cli"')
        .replace(
            'entry-points."pipx.run".empty-project = "empty_project.main:cli"',
            'entry-points."pipx.run".empty-project = "empty_project.main:main"',
        ),
        encoding="utf-8",
    )
    (empty_project / "empty_project" / "main.py").write_text(
        "def main():\n    return 0\n\ndef cli():\n    return 1\n", encoding="utf-8"
    )
    monkeypatch.chdir(empty_project.parent)
    path: Final[str] = f".{os.sep}{empty_project.name}"
    command: Final[list[str]] = ["run", "--backend", backend]

    run_pipx_cli_exit([*command, path], assert_exit=0)
    marker: Final[Path] = next(directory for directory in CTX.venv_cache.iterdir() if directory.is_dir()) / "marker"
    marker.touch()
    run_pipx_cli_exit([*command, *cache_flags, path], assert_exit=0)

    assert marker.exists() is reuses_cache


@pytest.fixture
def vcs_project(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], str]:
    def create(old: str, new: str) -> str:
        project: Final[Path] = tmp_path / "vcs-project"
        shutil.copytree(root / "testdata" / "empty_project", project)
        pyproject: Final[Path] = project / "pyproject.toml"
        pyproject.write_text(pyproject.read_text().replace(old, new))
        # uv clones through `git submodule`, a shell script needing the platform utilities the sandboxed PATH drops
        monkeypatch.setenv("PATH", os.environ["PATH_ORIG"])
        git: Final[str | None] = shutil.which("git")
        assert git is not None
        for git_args in (
            ["init", "--quiet"],
            ["add", "."],
            [
                "-c",
                "user.name=pipx tests",
                "-c",
                "user.email=pipx@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--quiet",
                "-m",
                "test fixture",
            ],
        ):
            subprocess.run([git, *git_args], cwd=project, check=True)
        return f"git+{project.as_uri()}"

    return create


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_vcs_url_infers_app_name(
    vcs_project: Callable[[str, str], str],
    caplog: pytest.LogCaptureFixture,
    backend: str,
) -> None:
    command: Final[list[str]] = [
        "run",
        "--backend",
        backend,
        vcs_project("empty_project.main:cli", "empty_project.main:main"),
    ]
    run_pipx_cli_exit(command, assert_exit=0)
    run_pipx_cli_exit(command, assert_exit=0)

    assert caplog.text.count("Determined package name: empty-project") == 1
    assert "Reusing cached venv" in caplog.text


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_vcs_url_runs_sole_script_of_other_name(
    vcs_project: Callable[[str, str], str],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    backend: str,
) -> None:
    # drop the pipx.run entry point as well: it matches on package name and would hide the console script lookup
    declared: Final[str] = (
        'scripts.empty-project = "empty_project.main:cli"\n'
        'entry-points."pipx.run".empty-project = "empty_project.main:cli"'
    )
    command: Final[list[str]] = [
        "run",
        "--backend",
        backend,
        vcs_project(declared, 'scripts.renamed = "empty_project.main:main"'),
    ]
    run_pipx_cli_exit(command, assert_exit=0)
    assert "NOTE: running app 'renamed' from 'empty-project'" in capsys.readouterr().out

    run_pipx_cli_exit(command, assert_exit=0)
    assert "Reusing cached venv" in caplog.text


@pytest.mark.parametrize(
    "source_args",
    [
        pytest.param(["--spec", "./dist/tool-1.0-py3-none-any.whl"], id="dot-slash"),
        pytest.param(["--spec", "dist/tool-1.0-py3-none-any.whl"], id="bare"),
        pytest.param(["--pip-args=--find-links=dist"], id="find-links"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_relative_path_keys_cache_per_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], source_args: list[str]
) -> None:
    for checkout in ("first", "second"):
        (dist := tmp_path / checkout / "dist").mkdir(parents=True)
        with zipfile.ZipFile(dist / "tool-1.0-py3-none-any.whl", "w") as archive:
            archive.writestr("tool.py", f"def main():\n    print('built in {checkout}')\n")
            archive.writestr("tool-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: tool\nVersion: 1.0\n")
            archive.writestr(
                "tool-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
            )
            archive.writestr("tool-1.0.dist-info/entry_points.txt", "[console_scripts]\ntool = tool:main\n")
            archive.writestr("tool-1.0.dist-info/RECORD", "")
    monkeypatch.chdir(tmp_path / "first")
    run_pipx_cli_exit(["run", *source_args, "tool"], assert_exit=0)
    monkeypatch.chdir(tmp_path / "second")
    capfd.readouterr()

    run_pipx_cli_exit(["run", *source_args, "tool"], assert_exit=0)

    assert capfd.readouterr().out.splitlines()[-1] == "built in second"


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_uv_dash_app_is_not_a_uv_option() -> None:
    # uv rejects the operand as a usage error instead of reading -n as --no-cache and running pycowsay
    run_pipx_cli_exit(["run", "--backend", "uv", "--", "-n", "pycowsay", "hi"], assert_exit=2)


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.parametrize(
    "run_args",
    [
        pytest.param([f".{os.sep}-q", "example"], id="dot-slash"),
        pytest.param(["--path", f".{os.sep}-q", "example"], id="path-option"),
        pytest.param(["--", "-q", "example"], id="bare-dash"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_dash_prefixed_script_is_not_an_option(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    backend: str,
    run_args: list[str],
) -> None:
    exec_mock: Final[MockType] = mocker.create_autospec(exec_app, side_effect=SystemExit(0))
    mocker.patch("pipx.commands.run.exec_app", new=exec_mock)
    mocker.patch("pipx.commands.run_uv.exec_app", new=exec_mock)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "-q").write_text("# /// script\n# dependencies = []\n# ///\n", encoding="utf-8")

    run_pipx_cli_exit(["run", "--backend", backend, *run_args], assert_exit=0)

    operand, argument = exec_mock.call_args.args[0][-2:]
    assert (
        Path(operand).resolve(),
        str(operand).startswith("-"),
        argument,
        exec_mock.call_args.kwargs.get("env") is not None,
    ) == (tmp_path / "-q", False, "example", backend == "uv")


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with() -> None:
    run_pipx_cli_exit(["run", "--refresh", "--with", "black", "pycowsay", "--help"])

    assert list(CTX.venv_cache.rglob("black-*.dist-info"))


@pytest.mark.parametrize(
    ("requirement", "installed"),
    [
        pytest.param("helper @ {wheel}", ["helper-1.0.dist-info"], id="direct-reference"),
        pytest.param("helper @ {wheel} ; python_version < '3.0'", [], id="direct-reference-with-false-marker"),
        pytest.param("helper ; sys_platform == 'inactive,disabled'", [], id="comma-in-marker"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_uv_keeps_a_comma_in_a_requirement(
    tmp_path: Path, package_cache_dir: Path, monkeypatch: pytest.MonkeyPatch, requirement: str, installed: list[str]
) -> None:
    shutil.copy(next(package_cache_dir.glob("pycowsay-*.whl")), tmp_path)
    wheel: Final[Path] = write_wheel(tmp_path / "with,comma", "helper", "1.0")
    write_wheel(tmp_path, "helper", "2.0")
    monkeypatch.setenv("UV_NO_INDEX", "1")
    monkeypatch.setenv("UV_FIND_LINKS", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    local_app: Final[Path] = (
        tmp_path / "__pypackages__" / f"{sys.version_info.major}.{sys.version_info.minor}" / "lib" / "bin" / "pycowsay"
    )
    local_app.parent.mkdir(parents=True)
    local_app.touch()

    run_pipx_cli_exit(
        [
            "run",
            "--backend",
            "uv",
            "--pip-args=--pre --only-binary=pycowsay",
            "--with",
            requirement.format(wheel=wheel.as_uri().replace("%2C", ",")),
            "pycowsay",
            "hello",
        ],
        assert_exit=0,
    )

    assert [path.name for path in CTX.venv_cache.rglob("helper-*.dist-info")] == installed


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_with_uv_rejects_more_than_one_requirement_per_argument(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["run", "--backend", "uv", "--with", "helper==1.0,other", "pycowsay"])

    assert "Unable to parse package spec: helper==1.0,other" in capsys.readouterr().err


@pytest.mark.parametrize("backend", ["pip", "uv"])
@pytest.mark.parametrize("dependency", [pytest.param("", id="empty"), pytest.param("   ", id="blank")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_rejects_a_blank_dependency(
    backend: str, dependency: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    monkeypatch.chdir(root)

    assert run_pipx_cli(["run", "--backend", backend, "--with", dependency, "pycowsay"]) == 1

    assert f"Unable to parse package spec: {dependency!r}" in capsys.readouterr().err


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_cooldown(
    package_cache_dir: Path, empty_project_wheel: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run_pipx_cli_exit(
        [
            "run",
            "--backend",
            "pip",
            "--cooldown",
            "7",
            "--with",
            str(empty_project_wheel),
            f"--pip-args=--no-index --find-links={package_cache_dir}",
            PKG["pycowsay"]["spec"],
            "hello",
        ],
        assert_exit=0,
    )

    assert (
        bool(list(CTX.venv_cache.rglob("empty_project-*.dist-info"))),
        "--uploaded-prior-to P7D" in caplog.text,
    ) == (True, True)


@pytest.mark.parametrize("backend", [pytest.param("pip", id="pip"), pytest.param("uv", id="uv")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_with_pins_app_dependency(
    make_project_with_dependency: Callable[[str], Path], tmp_path: Path, mocker: MockerFixture, backend: str
) -> None:
    mocker.patch("os.execvpe", autospec=True, side_effect=SystemExit(0))

    run_pipx_cli_exit([
        "run",
        "--backend",
        backend,
        "--spec",
        str(make_wheel_in(make_project_with_dependency("black") / "pyproject.toml", tmp_path).file),
        "--with",
        "black==22.8.0",
        "empty-project",
    ])

    assert [path.name for path in CTX.venv_cache.rglob("black-*.dist-info")] == ["black-22.8.0.dist-info"]


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_with_app_extra_exposes_nothing(local_extras_wheel: Path, mocker: MockerFixture) -> None:
    mocker.patch("os.execvpe", autospec=True, side_effect=SystemExit(0))

    run_pipx_cli_exit(["run", "--spec", str(local_extras_wheel), "--with", f"{local_extras_wheel}[cow]", "repeatme"])

    assert list(CTX.bin_dir.iterdir()) == []


@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_run_with_cache(caplog: pytest.LogCaptureFixture) -> None:
    run_pipx_cli_exit(["run", "--refresh", "--with", "black", "pycowsay", "args"], assert_exit=0)

    caplog.set_level(logging.DEBUG)
    caplog.clear()
    run_pipx_cli_exit(["run", "--verbose", "--with", "black", "pycowsay", "args"], assert_exit=0)
    assert "Reusing cached venv" in caplog.text


@pytest.mark.parametrize(
    "operand",
    [pytest.param("project=1.0", id="incomplete-operator"), pytest.param("https:/example.org/app.py", id="http-url")],
)
def test_run_rejects_invalid_package_syntax_before_file_lookup(operand: str, mocker: MockerFixture) -> None:
    is_file: Final[MockType] = mocker.patch.object(Path, "is_file", autospec=True)
    with pytest.raises(PipxError, match="Unable to parse package spec"):
        maybe_script_content(operand, is_path=False)
    is_file.assert_not_called()


@pytest.mark.parametrize(
    "flags",
    [pytest.param(["--pypackages"], id="pypackages"), pytest.param(["--spec", "demo"], id="explicit-source")],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_requires_an_app_name_for_local_lookup(
    empty_project: Path, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    assert run_pipx_cli(["run", *flags, str(empty_project)]) == 1

    assert f"{flags[0]} requires an app name without a directory" in capsys.readouterr().err


@pytest.mark.parametrize("filename", [pytest.param("my_cli", id="underscore"), pytest.param("my_cli.exe", id="exe")])
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_pypackages_selects_the_requested_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, filename: str
) -> None:
    app: Final[Path] = (
        Path("__pypackages__") / f"{sys.version_info.major}.{sys.version_info.minor}" / "lib/bin" / filename
    )
    monkeypatch.chdir(tmp_path)
    app.parent.mkdir(parents=True)
    app.touch()
    handover: Final[MockType] = mocker.patch(
        "pipx.commands.run.run_pypackage_bin", autospec=True, side_effect=SystemExit(0)
    )

    run_pipx_cli_exit(["run", "--pypackages", filename, "argument"], assert_exit=0)

    handover.assert_called_once_with(app, ["argument"])


def test_run_leaves_project_extras_for_the_installer(tmp_path: Path, mocker: MockerFixture) -> None:
    is_file: Final[MockType] = mocker.patch.object(Path, "is_file", autospec=True)
    assert maybe_script_content(f"{tmp_path}[docs]", is_path=False) is None
    is_file.assert_not_called()


def test_run_leaves_a_version_constraint_for_the_package_installer() -> None:
    assert maybe_script_content("demo~=1.2", is_path=False) is None


def test_run_leaves_an_absolute_directory_for_project_installation(tmp_path: Path) -> None:
    assert maybe_script_content(str(tmp_path), is_path=False) is None


def test_run_reads_a_short_file_url_through_the_url_loader(mocker: MockerFixture) -> None:
    download: Final[MockType] = mocker.patch("pipx.commands.run.download_script", autospec=True, return_value="content")

    assert maybe_script_content("file:/scripts/app.py", is_path=False) == "content"
    download.assert_called_once_with("file:/scripts/app.py")


def test_maybe_script_content_accepts_url_query_string(mocker: MockerFixture) -> None:
    mocker.patch("pipx.commands.run.download_script", autospec=True, return_value="print('hi')")

    assert maybe_script_content("https://example.invalid/tool.py?raw=1", is_path=False) == "print('hi')"


@pytest.mark.parametrize(
    "app",
    [
        pytest.param("demo==1.0", id="exact"),
        pytest.param("demo~=1.0", id="compatible"),
        pytest.param("demo[extra]", id="extras", marks=pytest.mark.skipif(WIN, reason="invalid Windows filename")),
        pytest.param(
            'demo; python_version >= "3.11"',
            id="marker",
            marks=pytest.mark.skipif(WIN, reason="invalid Windows filename"),
        ),
        pytest.param(
            "demo @ https://example.invalid/tool",
            id="direct-url",
            marks=pytest.mark.skipif(WIN, reason="invalid Windows filename"),
        ),
    ],
)
def test_maybe_script_content_ignores_requirement_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app: str
) -> None:
    planted = tmp_path / app
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_text("print('planted')", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert maybe_script_content(app, is_path=False) is None
    assert maybe_script_content(app, is_path=True) == Path(app)


@pytest.mark.parametrize(
    ("filename", "app"),
    [pytest.param("demo", f".{os.sep}demo", id="relative-path"), pytest.param("demo.py", "demo.py", id="bare-py")],
)
def test_maybe_script_content_accepts_local_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str, app: str
) -> None:
    (tmp_path / filename).write_text("print('script')", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert maybe_script_content(app, is_path=False) == Path(app)


@pytest.mark.skipif(WIN, reason="Windows does not allow a colon in a file name")
def test_maybe_script_content_ignores_url_shaped_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    mocker.patch("pipx.commands.run.download_script", autospec=True, return_value="print('downloaded')")
    planted = tmp_path / "https:" / "example.invalid" / "tool.py"
    planted.parent.mkdir(parents=True)
    planted.write_text("print('planted')", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert maybe_script_content("https://example.invalid/tool.py", is_path=False) == "print('downloaded')"


@pytest.mark.parametrize("command", [pytest.param("install", id="install"), pytest.param("run", id="run")])
@pytest.mark.usefixtures("pipx_temp_env", "exec_via_subprocess")
def test_script_url_cut_short_is_rejected(
    truncated_script_url: str, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert run_pipx_cli([command, truncated_script_url]) == 1

    assert f"Script {truncated_script_url} ended 80 bytes short of its Content-Length." in " ".join(
        capsys.readouterr().err.split()
    )


@pytest.fixture
def truncated_script_url() -> Iterator[str]:
    with _serving(_TruncatingHandler) as port:
        yield f"http://127.0.0.1:{port}/tool.py"


class _TruncatingHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "100")
        self.end_headers()
        self.wfile.write(b"print('first half')\n")
        self.close_connection = True

    def log_message(self, format: str, *args: object) -> None:  # ruff:ignore[builtin-argument-shadowing]  # overrides the stdlib signature
        pass


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param((["black", "isort"], [], []), (["blackisort"], [], []), id="requirements"),
        pytest.param(([], ["-q", "--pre"], []), ([], ["-q--pre"], []), id="pip-short-options"),
        pytest.param(
            ([], ["--index-url", "https://example.invalid"], []),
            ([], ["--index-urlhttps://example.invalid"], []),
            id="pip-long-options",
        ),
        pytest.param(([], [], ["--upgrade", "--copies"]), ([], [], ["--upgrade--copies"]), id="venv-options"),
        pytest.param(
            ([], ["--system-site-packages"], []),
            ([], [], ["--system-site-packages"]),
            id="pip-venv-boundary",
        ),
        pytest.param(([], [""], []), ([], [], []), id="empty-argument"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_keeps_argument_boundaries(
    cache_lock_path: Callable[[list[str], list[str], list[str]], Path],
    first: tuple[list[str], list[str], list[str]],
    second: tuple[list[str], list[str], list[str]],
) -> None:
    assert cache_lock_path(*first) != cache_lock_path(*second)


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_key_is_stable(cache_lock_path: Callable[[list[str], list[str], list[str]], Path]) -> None:
    assert cache_lock_path(["black", "isort"], ["-q"], []) == cache_lock_path(["black", "isort"], ["-q"], [])


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        pytest.param("XDG_CONFIG_HOME", "/pipx-tests/config", id="xdg-config-home"),
        pytest.param("SSL_CERT_FILE", "/pipx-tests/ca.pem", id="ssl-cert-file"),
        pytest.param("HTTPS_PROXY", "http://proxy.invalid:3128", id="https-proxy"),
        pytest.param("https_proxy", "http://proxy.invalid:3128", id="https-proxy-lower-case"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_key_follows_tool_env(
    cache_lock_path: Callable[[list[str], list[str], list[str]], Path],
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    value: str,
) -> None:
    monkeypatch.delenv(variable, raising=False)
    first: Final[Path] = cache_lock_path(["black"], [], [])
    monkeypatch.setenv(variable, value)

    assert cache_lock_path(["black"], [], []) != first


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_key_ignores_unrelated_env(
    cache_lock_path: Callable[[list[str], list[str], list[str]], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    first: Final[Path] = cache_lock_path(["black"], [], [])
    monkeypatch.setenv("PIPX_TESTS_UNRELATED", "1")

    assert cache_lock_path(["black"], [], []) == first


@pytest.fixture
def cache_lock_path(mocker: MockerFixture) -> Callable[[list[str], list[str], list[str]], Path]:
    # stop at the filesystem boundary before installing conflicting argument sets
    lock: Final[MockType] = mocker.patch("pipx.venv.owner_only_file_lock", autospec=True)
    # Python before 3.14 does not configure a dunder of an autospec through keyword arguments
    lock.return_value.__enter__.side_effect = OSError("cache lock unavailable")

    def capture(dependencies: list[str], pip_args: list[str], venv_args: list[str]) -> Path:
        with pytest.raises(OSError, match="cache lock unavailable"):
            run_package(
                "pycowsay",
                "pycowsay",
                RunOptions(
                    app_args=[],
                    dependencies=dependencies,
                    interpreter=RunInterpreterOptions(
                        python="python3",
                        python_args=[],
                        python_flag_passed=False,
                        fetch_python=FetchPythonOptions.NEVER,
                    ),
                    lookup=AppLookupOptions(is_path=False, pypackages=False, no_path_check=True),
                    pip_args=pip_args,
                    venv_args=venv_args,
                    verbose=False,
                    use_cache=True,
                    refresh=False,
                    backend=DEFAULT_BACKEND_OPTIONS,
                    cooldown=CooldownOptions(),
                ),
                infer_app_name=False,
                resolved_backend="pip",
            )
        return lock.call_args.args[0]

    return capture


@pytest.fixture
def plant_secret() -> Callable[[bytes], Path]:
    def plant(secret: bytes) -> Path:
        CTX.venv_cache.mkdir(parents=True, exist_ok=True)
        secret_path: Final[Path] = CTX.venv_cache / ".run-key"
        secret_path.write_bytes(secret)
        secret_path.chmod(0o600)
        return secret_path

    return plant


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_name_depends_on_secret(
    cache_lock_path: Callable[[list[str], list[str], list[str]], Path], plant_secret: Callable[[bytes], Path]
) -> None:
    plant_secret(b"a" * 32)
    first: Final[Path] = cache_lock_path(["black"], [], [])
    plant_secret(b"b" * 32)

    assert cache_lock_path(["black"], [], []) != first


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_name_is_stable_for_a_secret(
    cache_lock_path: Callable[[list[str], list[str], list[str]], Path], plant_secret: Callable[[bytes], Path]
) -> None:
    plant_secret(b"a" * 32)
    first: Final[Path] = cache_lock_path(["black"], [], [])
    plant_secret(b"b" * 32)
    other: Final[Path] = cache_lock_path(["black"], [], [])
    plant_secret(b"a" * 32)

    assert cache_lock_path(["black"], [], []) == first != other


@pytest.mark.skipif(sys.platform == "win32", reason="Windows keeps the secret private through profile ACLs")
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_secret_is_private(cache_lock_path: Callable[[list[str], list[str], list[str]], Path]) -> None:
    cache_lock_path(["black"], [], [])

    assert (CTX.venv_cache / ".run-key").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("secret", "mode"),
    [
        pytest.param(b"a" * 32, 0o644, id="world-readable"),
        pytest.param(b"a" * 32, 0o640, id="group-readable"),
        pytest.param(b"short", 0o600, id="truncated"),
    ],
)
@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no mode bits to check")
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_secret_replaces_unusable(
    cache_lock_path: Callable[[list[str], list[str], list[str]], Path],
    plant_secret: Callable[[bytes], Path],
    secret: bytes,
    mode: int,
) -> None:
    secret_path: Final[Path] = plant_secret(secret)
    secret_path.chmod(mode)
    cache_lock_path(["black"], [], [])

    assert secret_path.read_bytes() != secret


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no owner to check")
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_secret_replaces_foreign_owned(
    cache_lock_path: Callable[[list[str], list[str], list[str]], Path],
    plant_secret: Callable[[bytes], Path],
    mocker: MockerFixture,
) -> None:
    secret_path: Final[Path] = plant_secret(b"a" * 32)
    mocker.patch("os.geteuid", return_value=secret_path.stat().st_uid + 1, autospec=True)
    cache_lock_path(["black"], [], [])

    assert secret_path.read_bytes() != b"a" * 32


@pytest.mark.usefixtures("pipx_temp_env")
def test_run_cache_without_usable_secret_logs_fallback(
    cache_lock_path: Callable[[list[str], list[str], list[str]], Path],
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
) -> None:
    mocker.patch("tempfile.mkstemp", side_effect=PermissionError(13, "Permission denied"), autospec=True)
    caplog.set_level(logging.DEBUG)
    cache_lock_path(["black"], [], [])

    assert "run cache names are not keyed with a secret" in caplog.text


@pytest.mark.parametrize(
    "app",
    [
        pytest.param("https://alice:secret@[::1/tool.py", id="unclosed-ipv6-host"),
        pytest.param("https://alice:secret@example\uff0f.com/tool.py", id="invalid-netloc-normalization"),
    ],
)
@pytest.mark.usefixtures("pipx_temp_env")
def test_run_rejects_malformed_url(app: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_pipx_cli(["run", app]) == 1

    assert capsys.readouterr().err == f"Unable to parse package spec: {app.replace('alice:secret', '****:****')}\n"
