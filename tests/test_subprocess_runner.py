from __future__ import annotations

import gc
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol
from venv import EnvBuilder

import pytest

from harness import SKIP_IF_WINDOWS, WIN
from pipx.fanout import fan_out
from pipx.redact import redact_url_credentials
from pipx.subprocess_runner import (
    exec_app,
    get_site_packages,
    run_pypackage_bin,
    run_subprocess,
    stream_subprocess_stdout_to_stderr,
    subprocess_post_check,
)
from pipx.util import PipxError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_mock import MockerFixture, MockType


_FORCED_EXIT_CODE: Final[int] = 1 if WIN else -getattr(signal, "SIGKILL", signal.SIGTERM)
_UNDECODABLE_OUTPUT: Final[str] = "import os; os.write(1, b'\\xff bad\\n'); os.write(1, b'after\\n')"
_COLOURED_OUTPUT: Final[str] = "satisfy\n\x1b[31m      \x1b[0mPython>=3.12 \x1b]8;;https://x\x07link\x1b]8;;\x1b\\\n"


_STREAM_ENCODING: Final[MappingProxyType[str, str]] = MappingProxyType({
    "PYTHONIOENCODING": "cp850",
    "PYTHONLEGACYWINDOWSSTDIO": "cp850",
})


def test_exec_app_preserves_stream_encoding_on_posix(mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pipx.subprocess_runner.WINDOWS", False)
    execvpe: Final[MockType] = mocker.patch(
        "pipx.subprocess_runner.os.execvpe", autospec=True, side_effect=RuntimeError
    )

    with pytest.raises(RuntimeError):
        exec_app(["python"], dict(_STREAM_ENCODING))

    assert {name: execvpe.call_args.args[2][name] for name in _STREAM_ENCODING} == _STREAM_ENCODING


def test_exec_app_preserves_stream_encoding_on_windows(mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pipx.subprocess_runner.WINDOWS", True)
    run: Final[MockType] = mocker.patch(
        "pipx.subprocess_runner.subprocess.run", autospec=True, side_effect=RuntimeError
    )

    with pytest.raises(RuntimeError):
        exec_app(["python"], dict(_STREAM_ENCODING))

    assert {name: run.call_args.kwargs["env"][name] for name in _STREAM_ENCODING} == _STREAM_ENCODING


def test_pypackage_launcher_adds_only_its_library_to_the_import_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    bin_path: Final[Path] = Path("__pypackages__") / "3.14" / "lib" / "bin" / "demo"
    bin_path.parent.mkdir(parents=True)
    bin_path.touch()
    launch: Final[MockType] = mocker.patch("pipx.subprocess_runner.exec_app", autospec=True, side_effect=RuntimeError)

    with pytest.raises(RuntimeError):
        run_pypackage_bin(bin_path, ["--help"])

    launch.assert_called_once_with(
        [str(bin_path.resolve()), "--help"], extra_python_paths=[str(bin_path.parent.parent)]
    )


def test_subprocess_keyring_provider_defaults_to_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIP_KEYRING_PROVIDER", raising=False)

    result: Final[subprocess.CompletedProcess[str]] = run_subprocess([
        sys.executable,
        "-c",
        "import os; print(os.environ['PIP_KEYRING_PROVIDER'])",
    ])

    assert result.stdout.strip() == "subprocess"


@pytest.mark.parametrize(
    ("variable", "value", "expected"),
    [
        pytest.param("PIP_KEYRING_PROVIDER", "import", "import", id="keyring-provider-preserved"),
        pytest.param("PIP_TARGET", "/some/custom/target", "unset", id="pip-target-removed"),
        pytest.param("PIP_USER", "1", "0", id="pip-user-disabled"),
    ],
)
def test_subprocess_env_seen_by_the_child(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str, expected: str
) -> None:
    monkeypatch.setenv(variable, value)

    result: Final[subprocess.CompletedProcess[str]] = run_subprocess([
        sys.executable,
        "-c",
        f"import os; print(os.environ.get({variable!r}, 'unset'))",
    ])

    assert result.stdout.strip() == expected


def test_subprocess_pythonsafepath_set_for_python_commands() -> None:
    result: Final[subprocess.CompletedProcess[str]] = run_subprocess([
        sys.executable,
        "-c",
        "import os, sys; sys.stdout.write(os.environ.get('PYTHONSAFEPATH', ''))",
    ])

    assert result.stdout == "1"


@pytest.mark.parametrize(
    ("capture_stderr", "stream_output"),
    [
        pytest.param(False, False, id="uncaptured"),
        pytest.param(True, True, id="streamed"),
    ],
)
def test_subprocess_holds_output_of_fan_out_task_waiting_its_turn(
    capfd: pytest.CaptureFixture[str], capture_stderr: bool, stream_output: bool
) -> None:
    second_done: Final[threading.Event] = threading.Event()

    def first() -> None:
        second_done.wait(timeout=5)
        sys.stderr.write("first ")
        sys.stderr.flush()

    def second() -> None:
        run_subprocess(
            [sys.executable, "-c", "import sys; sys.stderr.write('second')"],
            capture_stderr=capture_stderr,
            stream_output=stream_output,
        )
        second_done.set()

    fan_out([first, second], sequential=False)

    assert capfd.readouterr().err == "first second"


def test_subprocess_held_uncaptured_stderr_stays_unset() -> None:
    second_done: Final[threading.Event] = threading.Event()

    def second() -> str | None:
        stderr = run_subprocess([sys.executable, "-c", "import sys"], capture_stderr=False).stderr
        second_done.set()
        return stderr

    assert fan_out([lambda: second_done.wait(timeout=5), second], sequential=False) == [True, None]


@pytest.mark.parametrize("stream_output", [pytest.param(False, id="captured"), pytest.param(True, id="streamed")])
@pytest.mark.usefixtures("typed_input")
def test_subprocess_of_fan_out_task_waiting_its_turn_reads_no_input(stream_output: bool) -> None:
    second_done: Final[threading.Event] = threading.Event()

    def second() -> str:
        stdout = run_subprocess(
            [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], stream_output=stream_output
        ).stdout
        second_done.set()
        return stdout

    assert fan_out([lambda: second_done.wait(timeout=5), second], sequential=False) == [True, "''\n"]


@pytest.fixture
def typed_input() -> Iterator[None]:
    read_end, write_end = os.pipe()
    os.write(write_end, b"typed")
    os.close(write_end)
    saved: Final[int] = os.dup(0)
    os.dup2(read_end, 0)
    os.close(read_end)
    try:
        yield
    finally:
        os.dup2(saved, 0)
        os.close(saved)


def test_subprocess_streams_and_captures_output(capsys: pytest.CaptureFixture[str]) -> None:
    result: Final[subprocess.CompletedProcess[str]] = run_subprocess(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.stdout.buffer.write('stdøut 1\\rstdøut 2\\r'.encode()); sys.stdout.flush(); "
                "sys.stderr.buffer.write('stdërr 1\\rstdërr 2\\r\\n'.encode()); sys.stderr.flush()"
            ),
        ],
        stream_output=True,
    )

    captured = capsys.readouterr()
    assert (captured.out, captured.err, result.stdout, result.stderr) == (
        "stdøut 1\rstdøut 2\r",
        "stdërr 1\rstdërr 2\n",
        "stdøut 1\rstdøut 2\r",
        "stdërr 1\rstdërr 2\n",
    )


@pytest.mark.parametrize("stream_output", [pytest.param(False, id="captured"), pytest.param(True, id="streamed")])
def test_subprocess_captures_output_without_terminal_escapes(mocker: MockerFixture, stream_output: bool) -> None:
    mocker.patch("pipx.subprocess_runner.sys.stdout", StringIO())
    result: Final[subprocess.CompletedProcess[str]] = run_subprocess(
        [sys.executable, "-c", f"import sys; sys.stdout.write({_COLOURED_OUTPUT!r})"],
        capture_stderr=False,
        stream_output=stream_output,
    )

    assert result.stdout == "satisfy\n      Python>=3.12 link\n"


def test_subprocess_stream_keeps_terminal_escapes_on_screen(mocker: MockerFixture) -> None:
    destination: Final[StringIO] = StringIO()
    mocker.patch("pipx.subprocess_runner.sys.stdout", destination)
    run_subprocess(
        [sys.executable, "-c", f"import sys; sys.stdout.write({_COLOURED_OUTPUT!r})"],
        capture_stderr=False,
        stream_output=True,
    )

    assert destination.getvalue() == _COLOURED_OUTPUT


@pytest.mark.parametrize(
    ("stdout_is_a_terminal", "expected"),
    [
        pytest.param(True, "1 120", id="terminal"),
        pytest.param(False, "unset unset", id="pipe"),
    ],
)
def test_subprocess_stream_reports_the_terminal_to_the_child(
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    stdout_is_a_terminal: bool,
    expected: str,
) -> None:
    monkeypatch.delenv("TTY_COMPATIBLE", raising=False)
    monkeypatch.delenv("COLUMNS", raising=False)
    mocker.patch("pipx.subprocess_runner.sys.stdout.isatty", return_value=stdout_is_a_terminal, autospec=True)
    mocker.patch("pipx.subprocess_runner.terminal_size", return_value=os.terminal_size((120, 40)), autospec=True)
    result: Final[subprocess.CompletedProcess[str]] = run_subprocess(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ.get('TTY_COMPATIBLE', 'unset'), os.environ.get('COLUMNS', 'unset'))",
        ],
        stream_output=True,
    )

    assert result.stdout.strip() == expected


@SKIP_IF_WINDOWS
def test_subprocess_stream_sizes_the_child_by_the_terminal_it_writes_to(monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl  # ruff:ignore[import-outside-top-level]  # only available on POSIX
    import pty  # ruff:ignore[import-outside-top-level]  # only available on POSIX
    import struct  # ruff:ignore[import-outside-top-level]  # only needed to pack the terminal size
    import termios  # ruff:ignore[import-outside-top-level]  # only available on POSIX

    controller, terminal = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 50, 0, 0))
    monkeypatch.delenv("COLUMNS", raising=False)
    monkeypatch.delenv("LINES", raising=False)
    monkeypatch.setattr(sys, "__stdout__", StringIO())
    with (
        os.fdopen(terminal, "w", encoding="utf-8") as stderr,
        os.fdopen(controller, "rb", buffering=0),
        stream_subprocess_stdout_to_stderr(enabled=True),
    ):
        monkeypatch.setattr(sys, "stderr", stderr)
        result: Final[subprocess.CompletedProcess[str]] = run_subprocess(
            [sys.executable, "-c", "import os; print(os.environ['COLUMNS'], os.get_terminal_size(1).columns)"],
            stream_output=True,
        )

    assert result.stdout.split() == ["50", "50"]


@pytest.mark.parametrize(
    ("destination_is_a_terminal", "expected"),
    [
        pytest.param(True, "True", id="hands-a-terminal", marks=SKIP_IF_WINDOWS),
        pytest.param(False, "False", id="leaves-a-pipe"),
    ],
)
def test_subprocess_stream_child_sees_a_terminal_only_behind_one(
    mocker: MockerFixture, destination_is_a_terminal: bool, expected: str
) -> None:
    destination: Final[StringIO] = StringIO()
    mocker.patch.object(destination, "isatty", return_value=destination_is_a_terminal, autospec=True)
    mocker.patch("pipx.subprocess_runner.sys.stdout", destination)
    result: Final[subprocess.CompletedProcess[str]] = run_subprocess(
        [sys.executable, "-c", "import sys; print(sys.stdout.isatty())"],
        capture_stderr=False,
        stream_output=True,
    )

    assert result.stdout.strip() == expected


def test_subprocess_stream_normalizes_split_crlf(mocker: MockerFixture) -> None:
    destination: Final[StringIO] = StringIO()
    mocker.patch("pipx.subprocess_runner.sys.stdout", destination)
    read_size: Final[int] = 8 * 1024
    result: Final[subprocess.CompletedProcess[str]] = run_subprocess(
        [
            sys.executable,
            "-c",
            f"import os, sys; os.write(sys.stdout.fileno(), b'x' * {read_size - 1} + b'\\r\\n')",
        ],
        capture_stderr=False,
        stream_output=True,
    )
    expected: Final[str] = f"{'x' * (read_size - 1)}\n"

    assert (destination.getvalue(), result.stdout) == (expected, expected)


@pytest.mark.parametrize(
    "statement",
    [
        pytest.param("print('stdout')", id="stdout"),
        pytest.param("print('stderr', file=sys.stderr)", id="stderr"),
    ],
)
def test_subprocess_stream_does_not_log_capture(
    caplog: pytest.LogCaptureFixture,
    statement: str,
) -> None:
    with caplog.at_level(logging.DEBUG, logger="pipx.subprocess_runner"):
        run_subprocess(
            [sys.executable, "-c", f"import sys; {statement}"],
            stream_output=True,
        )

    assert [record.getMessage() for record in caplog.records if record.levelno == logging.DEBUG] == ["returncode: 0"]


def test_subprocess_stream_drains_before_output_error(mocker: MockerFixture) -> None:
    destination: Final[TextIOWrapper] = TextIOWrapper(BytesIO(), encoding="ascii")
    mocker.patch("pipx.subprocess_runner.sys.stdout", destination)

    with pytest.raises(UnicodeEncodeError):
        run_subprocess(
            [sys.executable, "-c", "print('ø' * 100_000)"],
            capture_stderr=False,
            stream_output=True,
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS drops what a closing pseudo-terminal still queues")
@pytest.mark.usefixtures("terminal_stdout")
@pytest.mark.timeout(60)  # 300 process launches take about 30 s on a macOS CI runner
def test_subprocess_stream_keeps_output_of_a_child_that_exits_at_once() -> None:
    # the loss hit about 1 run in 75 on a CI macOS runner, so a few hundred runs catch it reliably
    outputs: Final[set[str]] = {
        run_subprocess([sys.executable, "-c", "print('payload')"], stream_output=True).stdout.strip()
        for _ in range(300)
    }

    assert outputs == {"payload"}


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("terminal_stdout")
def test_subprocess_stream_propagates_ctrl_c() -> None:
    # the interpreter drops a KeyboardInterrupt raised inside a weakref callback, which a collection of earlier tests'
    # garbage can run just as the signal lands, so collect it first and keep the collector off until the signal is in
    gc.collect()
    gc.disable()
    try:
        # Ctrl-C on a terminal reaches the whole foreground process group: pipx and the child alike
        with pytest.raises(KeyboardInterrupt):
            run_subprocess(
                [
                    sys.executable,
                    "-c",
                    "import os, signal; os.kill(os.getppid(), signal.SIGINT); os.kill(os.getpid(), signal.SIGINT)",
                ],
                stream_output=True,
            )
    finally:
        gc.enable()


@pytest.mark.parametrize(
    ("setup", "exit_code"),
    [
        pytest.param("", _FORCED_EXIT_CODE, id="terminates"),
        pytest.param(
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); ",
            -getattr(signal, "SIGKILL", signal.SIGTERM),
            id="ignores-termination",
            marks=SKIP_IF_WINDOWS,
        ),
    ],
)
@pytest.mark.parametrize("stream_output", [pytest.param(True, id="streamed"), pytest.param(False, id="captured")])
def test_subprocess_reaps_a_child_when_interrupted_during_start(
    mocker: MockerFixture, setup: str, exit_code: int, *, stream_output: bool
) -> None:
    command: Final[list[str]] = [
        sys.executable,
        "-c",
        f"import signal, time; {setup}print('ready', flush=True); time.sleep(30)",
    ]
    with subprocess.Popen(command, start_new_session=True, stdout=subprocess.PIPE) as child:

        def start_then_interrupt(
            _command: list[str], **_options: str | int | list[str] | dict[str, str] | None
        ) -> subprocess.Popen[bytes]:
            signal.raise_signal(signal.SIGINT)
            return child

        mocker.patch("pipx.subprocess_runner.subprocess.Popen", autospec=True, side_effect=start_then_interrupt)
        try:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == b"ready"
            with pytest.raises(KeyboardInterrupt):
                run_subprocess(command, stream_output=stream_output)

            assert child.returncode == exit_code
        finally:
            child.kill()


def test_subprocess_reaps_child_when_interrupted_before_readers_start(mocker: MockerFixture) -> None:
    command: Final[list[str]] = [sys.executable, "-c", "import time; time.sleep(30)"]
    with subprocess.Popen(command, start_new_session=True) as child:
        mocker.patch("pipx.subprocess_runner.subprocess.Popen", autospec=True, return_value=child)
        mocker.patch("pipx.subprocess_runner.ThreadPoolExecutor", autospec=True, side_effect=KeyboardInterrupt)
        try:
            with pytest.raises(KeyboardInterrupt):
                run_subprocess(command, stream_output=True)

            assert child.returncode == _FORCED_EXIT_CODE
        finally:
            child.kill()


@SKIP_IF_WINDOWS
def test_startup_interrupt_stops_the_group_of_an_exited_leader(mocker: MockerFixture) -> None:
    child: Final[MockType] = mocker.create_autospec(subprocess.Popen, instance=True)
    child.poll.return_value = 0
    child.wait.return_value = 0
    stop: Final[MockType] = mocker.patch("pipx.subprocess_runner.stop_process_group", autospec=True)
    mocker.patch("pipx.subprocess_runner.subprocess.Popen", autospec=True, return_value=child)
    mocker.patch("pipx.subprocess_runner.ThreadPoolExecutor", autospec=True, side_effect=KeyboardInterrupt)

    with pytest.raises(KeyboardInterrupt):
        run_subprocess([sys.executable, "--version"], stream_output=True)

    stop.assert_called_once_with(child, force=True)


class _Task(Protocol):
    def __call__(self, *args: object) -> None: ...


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("terminal_stdout")
def test_subprocess_stream_propagates_ctrl_c_while_readers_start(mocker: MockerFixture) -> None:
    submit = ThreadPoolExecutor.submit

    def interrupted_second_reader(executor: ThreadPoolExecutor, fn: _Task, /, *args: object) -> Future[None]:
        # Ctrl-C lands after the terminal's reader started but before the next one did, as seen on free-threaded CI
        if submitted:
            raise KeyboardInterrupt
        submitted.append(True)
        return submit(executor, fn, *args)

    submitted: Final[list[bool]] = []
    mocker.patch.object(ThreadPoolExecutor, "submit", autospec=True, side_effect=interrupted_second_reader)

    with pytest.raises(KeyboardInterrupt):
        run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"], stream_output=True)


@pytest.mark.parametrize("stream_output", [pytest.param(False, id="captured"), pytest.param(True, id="streamed")])
def test_subprocess_replaces_undecodable_output(stream_output: bool) -> None:
    result: Final[subprocess.CompletedProcess[str]] = run_subprocess(
        [sys.executable, "-c", _UNDECODABLE_OUTPUT], capture_stderr=False, stream_output=stream_output
    )

    assert result.stdout == "\ufffd bad\nafter\n"


@SKIP_IF_WINDOWS
@pytest.mark.usefixtures("terminal_stdout")
def test_subprocess_stream_replaces_undecodable_terminal_output() -> None:
    result: Final[subprocess.CompletedProcess[str]] = run_subprocess(
        [sys.executable, "-c", _UNDECODABLE_OUTPUT], capture_stderr=False, stream_output=True
    )

    assert result.stdout == "\ufffd bad\nafter\n"


@SKIP_IF_WINDOWS
def test_subprocess_stream_stops_draining_a_failed_reader(mocker: MockerFixture) -> None:
    destination: Final[StringIO] = StringIO()
    mocker.patch.object(destination, "isatty", return_value=True, autospec=True)
    mocker.patch("pipx.subprocess_runner.sys.stdout", destination)
    destination.close()

    with pytest.raises(ValueError, match="closed file"):
        run_subprocess(
            # the pause leaves the second line unread after the first write kills the reader
            [
                sys.executable,
                "-c",
                "import os, time; os.write(1, b'first\\n'); time.sleep(0.2); os.write(1, b'second\\n')",
            ],
            capture_stderr=False,
            stream_output=True,
        )


@pytest.fixture
def terminal_stdout(mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TTY_COMPATIBLE", raising=False)
    monkeypatch.delenv("COLUMNS", raising=False)
    mocker.patch("pipx.subprocess_runner.sys.stdout.isatty", return_value=True, autospec=True)
    mocker.patch("pipx.subprocess_runner.terminal_size", return_value=os.terminal_size((120, 40)), autospec=True)


@pytest.mark.parametrize(
    ("platform", "site_dirs", "expected"),
    [
        pytest.param(
            (False, False),
            ["lib/python3.99/site-packages", "Lib/site-packages"],
            ["lib/python3.99/site-packages"],
            id="posix",
        ),
        pytest.param(
            (False, False), ["lib/python3.99t/site-packages"], ["lib/python3.99t/site-packages"], id="free-threaded"
        ),
        pytest.param(
            (True, False), ["Lib/site-packages", "lib/python3.99/site-packages"], ["Lib/site-packages"], id="windows"
        ),
        pytest.param(
            (True, True),
            ["Lib/site-packages", "lib/python3.99/site-packages"],
            ["lib/python3.99/site-packages"],
            id="mingw",
        ),
        pytest.param(
            (False, False),
            ["lib/python3.99/site-packages", "lib64/python3.99/site-packages"],
            ["lib/python3.99/site-packages", "lib64/python3.99/site-packages"],
            id="separate-lib64",
        ),
    ],
)
def test_get_site_packages_reads_the_venv_layout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: tuple[bool, bool],
    site_dirs: list[str],
    expected: list[str],
) -> None:
    windows, mingw = platform
    monkeypatch.setattr("pipx.subprocess_runner.WINDOWS", windows)
    monkeypatch.setattr("pipx.subprocess_runner.MINGW", mingw)
    for site_dir in site_dirs:
        (tmp_path / site_dir).mkdir(parents=True)

    # no interpreter exists at this path, so only the layout can answer
    assert get_site_packages(tmp_path / "bin" / "python") == [tmp_path / site_dir for site_dir in expected]


@SKIP_IF_WINDOWS
def test_get_site_packages_skips_a_lib64_linked_to_lib(tmp_path: Path) -> None:
    (purelib := tmp_path / "lib" / "python3.99" / "site-packages").mkdir(parents=True)
    (tmp_path / "lib64").symlink_to("lib")

    assert get_site_packages(tmp_path / "bin" / "python") == [purelib]


@SKIP_IF_WINDOWS
def test_get_site_packages_asks_the_interpreter_when_the_layout_is_ambiguous(tmp_path: Path) -> None:
    EnvBuilder(symlinks=True).create(tmp_path)
    (tmp_path / "lib" / "python3.0" / "site-packages").mkdir(parents=True)
    interpreter: Final[Path] = tmp_path / "bin" / "python"
    output: Final[list[str]] = subprocess.run(
        (
            str(interpreter),
            "-c",
            "import sysconfig; print(sysconfig.get_path('purelib')); print(sysconfig.get_path('platlib'))",
        ),
        capture_output=True,
        check=True,
        text=True,
    ).stdout.splitlines()
    purelib, platlib = (Path(path) for path in output)
    distinct_dirs: Final[set[Path]] = {purelib.resolve(), platlib.resolve()}

    assert get_site_packages(interpreter) == [purelib, platlib][: len(distinct_dirs)]


def test_get_site_packages_preserves_distinct_paths_from_the_scheme(tmp_path: Path, mocker: MockerFixture) -> None:
    interpreter: Final[Path] = tmp_path / "bin" / "python"
    paths: Final[list[Path]] = [tmp_path / "àéîöü" / "purelib", tmp_path / "platlib"]
    mocker.patch(
        "pipx.subprocess_runner.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess([], 0, json.dumps(list(map(str, paths))), ""),
    )

    assert get_site_packages(interpreter) == paths


@pytest.mark.parametrize(
    ("status", "output"),
    [
        pytest.param(1, ["{env}/purelib", "{env}/platlib"], id="failed-probe"),
        pytest.param(0, [], id="no-paths"),
        pytest.param(0, ["{env}/purelib"], id="missing-platlib"),
        pytest.param(0, ["purelib", "platlib"], id="relative-paths"),
        pytest.param(0, ["{env}/purelib", "{other}/platlib"], id="outside-environment"),
    ],
)
def test_get_site_packages_refuses_unusable_probe_results(
    tmp_path: Path, mocker: MockerFixture, status: int, output: list[str]
) -> None:
    env: Final[Path] = tmp_path / "env"
    interpreter: Final[Path] = env / "bin" / "python"
    mocker.patch(
        "pipx.subprocess_runner.run_subprocess",
        autospec=True,
        return_value=subprocess.CompletedProcess(
            [], status, json.dumps([path.format(env=env, other=tmp_path) for path in output]), ""
        ),
    )

    with pytest.raises(PipxError) as error:
        get_site_packages(interpreter)

    assert error.value.raw_message == f"Could not determine site-packages for {interpreter}."


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(
            ["pip", "--index-url", "https://alice:s3cr3t@host/simple"],
            "'pip --index-url https://****:****@host/simple' failed",
            id="password",
        ),
        pytest.param(
            ["pip", "--index-url", "https://alice:correct horse@host/simple"],
            "'pip --index-url https://****:****@host/simple' failed",
            id="space-in-password",
        ),
        pytest.param(
            ["pip", "--index-url", "https://host", "tool @ https://host/tool.whl"],
            "'pip --index-url https://host tool @ https://host/tool.whl' failed",
            id="no-credentials-across-arguments",
        ),
    ],
)
def test_subprocess_post_check_reports_failed_command_without_credentials(args: list[str], expected: str) -> None:
    with pytest.raises(PipxError) as error:
        subprocess_post_check(subprocess.CompletedProcess(args, 1, "", ""))

    assert error.value.raw_message == expected


def test_subprocess_post_check_keeps_what_the_terminal_showed() -> None:
    with pytest.raises(PipxError) as error:
        subprocess_post_check(
            subprocess.CompletedProcess(["pip"], 1, "", "Downloading 10%\rDownloading 100%\nERROR: no space")
        )

    assert (error.value.raw_message, error.value.backend_output) == (
        "'pip' failed",
        "Downloading 100%\nERROR: no space",
    )


def test_pip_loads_private_arguments_inside_the_installer(tmp_path: Path) -> None:
    # A local stand-in records what the installer receives without contacting a package index.
    (tmp_path / "pip.py").write_text(
        "import hashlib, json, os, sys\n"
        "print(json.dumps([sys.argv[1:-1], hashlib.sha256(sys.argv[-1].encode()).hexdigest(), "
        "'PIPX_PRIVATE_PIP_ARGS' in os.environ]))",
        encoding="utf-8",
    )
    url: Final[str] = "https://demo:fixture@example.invalid/git+artifacts/simple"
    args: Final[list[str]] = ["list", "--index-url", url]
    process = run_subprocess([sys.executable, "-m", "pip", *args], env_overrides={"PYTHONPATH": str(tmp_path)})
    assert (process.returncode, url in process.args, json.loads(process.stdout)) == (
        0,
        False,
        [
            ["list", "--index-url"],
            hashlib.sha256(url.encode()).hexdigest(),
            False,
        ],
    )


@pytest.mark.parametrize("version", ["23.3.2", "26.2.2"])
def test_private_index_reaches_the_bundled_pip_resolver(version: str, package_cache_dir: Path) -> None:
    index: Final[str] = "https://example.invalid/simple?token=fixture"
    process = run_subprocess(
        [sys.executable, "-m", "pip", "install", "--no-index", "--index-url", index, "pip>=22"],
        env_overrides={"PYTHONPATH": str(package_cache_dir / f"pip-{version}-py3-none-any.whl")},
    )
    assert (process.returncode, "Requirement already satisfied: pip>=22" in process.stdout, index in process.args) == (
        0,
        True,
        False,
    )


def test_pip_refuses_to_forward_private_urls_to_a_second_interpreter() -> None:
    url: Final[str] = "https://index.invalid/simple?token=fixture"
    process = run_subprocess([sys.executable, "-m", "pip", "--python", sys.executable, "list", "--index-url", url])

    assert (process.returncode != 0, "Use a credential helper" in process.stderr, url in process.stderr) == (
        True,
        True,
        False,
    )


def test_pip_refuses_embedded_vcs_credentials() -> None:
    with pytest.raises(PipxError, match="version control credential helper"):
        run_subprocess([sys.executable, "-m", "pip", "install", "demo @ git+https://demo:fixture@example.invalid/repo"])


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param("git+ssh://git@github.com/psf/black", id="documented-git-ssh"),
        pytest.param("demo @ git+ssh://git@github.com/psf/black", id="pep508-git-ssh"),
        pytest.param("hg+ssh://hg@example.invalid/repo", id="hg-ssh"),
    ],
)
def test_pip_allows_passwordless_ssh_vcs_urls(spec: str) -> None:
    process = run_subprocess([sys.executable, "-m", "pip", "list", spec])

    assert (process.returncode, spec in process.args) == (0, True)


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param("git+ssh://git:fixture@github.com/psf/black", id="ssh-with-password"),
        pytest.param("git+https://fixture@github.com/psf/black", id="https-with-token"),
    ],
)
def test_pip_still_refuses_secret_vcs_urls(spec: str) -> None:
    with pytest.raises(PipxError, match="version control credential helper"):
        run_subprocess([sys.executable, "-m", "pip", "install", spec])


@pytest.mark.parametrize("stream", [pytest.param("stdout", id="stdout"), pytest.param("stderr", id="stderr")])
def test_run_subprocess_masks_url_credentials_in_output(stream: str) -> None:
    url: Final[str] = "https://deploy:s3cr3ttok@host/team/tool"

    process: Final[subprocess.CompletedProcess[str]] = run_subprocess([
        sys.executable,
        "-c",
        f"import sys; print({url!r}, file=sys.{stream})",
    ])

    assert getattr(process, stream).strip() == redact_url_credentials(url)
