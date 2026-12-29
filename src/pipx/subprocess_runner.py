from __future__ import annotations

from pipx.animate import show_cursor

__lazy_modules__ = [
    "concurrent.futures",
    "fcntl",
    "itertools",
    "json",
    "pathlib",
    "pipx.fanout",
    "pipx.redact",
    "pipx.util",
    "pipx.wrap",
    "pty",
    "select",
    "struct",
    "subprocess",
    "termios",
]

import codecs
import errno
import json
import logging
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Final,
    NoReturn,
    TextIO,
    TypeVar,
)

from pipx.constants import MINGW, WINDOWS
from pipx.fanout import output_is_held, stop_process_group, stopped_on_interrupt, uninterrupted
from pipx.redact import has_url_credentials_requiring_protection, redact_command_line, redact_url_credentials
from pipx.util import PipxError, mkdir_managed
from pipx.wrap import terminal_size

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from concurrent.futures import Future
    from contextvars import Token

if not WINDOWS:
    import fcntl
    import pty
    import select
    import struct
    import termios

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_VCS_SCHEME: Final[re.Pattern[str]] = re.compile(
    r"""
    (?:^|^-[ie]|[@=\s])        # bare, attached or named requirement
    (?:git|hg|svn|bzr) \+     # version control backend
    [-a-z0-9.]+ $              # transport before ://
    """,
    re.VERBOSE | re.IGNORECASE,
)
_StartedProcess = TypeVar("_StartedProcess", bound="subprocess.Popen[str] | subprocess.Popen[bytes]")
_PRIVATE_INSTALL_DIR: Final[ContextVar[Path | None]] = ContextVar("private_install_dir", default=None)
_STREAM_STDOUT_TO_STDERR: Final[ContextVar[bool]] = ContextVar("stream_stdout_to_stderr", default=False)
_TERMINAL_ESCAPE: Final[re.Pattern[str]] = re.compile(
    r"""
    \x1b(?:
        \[[0-?]*[\ -/]*[@-~]         # control sequence: parameters, intermediates, final byte
      | \][^\x07\x1b]*(?:\x07|\x1b\\)  # operating system command: text ended by BEL or ST
      | [@-Z\\-_]                     # two-byte escape
    )
    """,
    re.VERBOSE,
)


def run_pypackage_bin(bin_path: Path, args: list[str]) -> NoReturn:
    """Replace the current process with a script in a ``__pypackages__`` directory.

    :param bin_path: the script to run.
    :param args: the arguments to pass to the script.
    """
    exec_app(
        [str(bin_path.resolve()), *args],
        extra_python_paths=[str(bin_path.parent.parent)],
    )


def exec_app(
    cmd: Sequence[str | Path],
    env: dict[str, str] | None = None,
    extra_python_paths: list[str] | None = None,
) -> NoReturn:
    """Run a command in place of the current process and exit with its return code.

    :param cmd: the command and its arguments.
    :param env: the environment of the command, the current one when None.
    :param extra_python_paths: directories to add to ``PYTHONPATH`` for the command.
    """
    environment: Final[dict[str, str]] = _fix_subprocess_env(dict(os.environ) if env is None else env, force_utf8=False)

    if extra_python_paths is not None:
        environment["PYTHONPATH"] = os.path.pathsep.join(
            extra_python_paths + (inherited.split(os.path.pathsep) if (inherited := os.getenv("PYTHONPATH")) else [])
        )

    # the app takes over the terminal, so bring back a cursor a spinner may have hidden
    show_cursor()

    _LOGGER.info("exec_app: %s", redact_command_line(cmd))

    if WINDOWS:
        sys.exit(subprocess.run(cmd, env=environment, check=False).returncode)
    os.execvpe(str(cmd[0]), [str(x) for x in cmd], environment)  # ruff:ignore[start-process-with-no-shell]  # pipx replaces itself with the requested app by design


def _fix_subprocess_env(env: dict[str, str], *, force_utf8: bool = True) -> dict[str, str]:
    # some platforms (macOS with Homebrew) add pipx directories to PYTHONPATH, which makes pipx's dependencies look
    # installed in the venv (#233), and __PYVENV_LAUNCHER__ can start the wrong python binary (#334)
    for env_to_remove in ("PYTHONPATH", "__PYVENV_LAUNCHER__"):
        env.pop(env_to_remove, None)

    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    if force_utf8:
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONLEGACYWINDOWSSTDIO"] = "utf-8"
    # install into the venv, not the user base or a custom target directory
    env["PIP_USER"] = "0"
    env.pop("PIP_TARGET", None)
    env.setdefault("PIP_KEYRING_PROVIDER", "subprocess")
    return env


def get_site_packages(python: Path) -> list[Path]:
    """Return the site-packages directories of an interpreter.

    :param python: the interpreter.
    :returns: the directories, the pure and the platform ones when they differ.
    :raises PipxError: when the interpreter cannot identify site-packages inside its environment.
    """
    venv: Final[Path] = python.parent.parent
    # reading the directories a CPython venv creates spares starting its interpreter; any other layout asks sysconfig
    if WINDOWS and not MINGW and (windows_site_packages := venv / "Lib" / "site-packages").is_dir():
        return [windows_site_packages]
    match [path for path in venv.glob("lib/python3*/site-packages") if path.is_dir()]:
        case [purelib_dir]:
            lib64_dir: Final[Path] = venv / "lib64" / purelib_dir.parent.name / "site-packages"
            return (
                [purelib_dir, lib64_dir]
                if lib64_dir.is_dir() and not lib64_dir.samefile(purelib_dir)
                else [purelib_dir]
            )
    probe: Final[subprocess.CompletedProcess[str]] = run_subprocess(
        [
            python,
            "-I",
            "-c",
            "import json, sysconfig; print(json.dumps([sysconfig.get_path(key) for key in ('purelib', 'platlib')]))",
        ],
        capture_stderr=False,
    )
    if not probe.returncode and (paths := _site_packages_from_probe(venv, probe.stdout)) is not None:
        return paths
    msg = f"Could not determine site-packages for {python}."
    raise PipxError(msg)


def run_subprocess(  # ruff:ignore[too-many-arguments]  # thin wrapper over subprocess.run exposing its capture and logging switches
    cmd: Sequence[str | Path],
    *,
    capture_stdout: bool = True,
    capture_stderr: bool = True,
    log_cmd_str: str | None = None,
    log_stdout: bool = True,
    log_stderr: bool = True,
    run_dir: str | None = None,
    env_overrides: dict[str, str | None] | None = None,
    stream_output: bool = False,
    interactive: bool = False,
    managed_venv_write: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a command and return its completed process.

    :param cmd: the command and its arguments.
    :param capture_stdout: capture the standard output instead of showing it.
    :param capture_stderr: capture the standard error instead of showing it.
    :param log_cmd_str: the text to log for the command, the command itself when None.
    :param log_stdout: log the standard output.
    :param log_stderr: log the standard error.
    :param run_dir: the directory to run the command in.
    :param env_overrides: variables to set for the command, with None removing them.
    :param stream_output: show the output while the command runs.
    :param interactive: let the command use the terminal, with nothing captured.
    :param managed_venv_write: mask group and other write bits when creating managed POSIX environment files.
    :returns: the completed process.
    """
    env: Final[dict[str, str]] = _subprocess_env(env_overrides)

    _LOGGER.info("running %s", redact_command_line(cmd) if log_cmd_str is None else log_cmd_str)
    cmd_str_list: Final[list[str]] = _prepare_command(cmd, env, run_dir, managed_venv_write=managed_venv_write)

    if stream_output:
        completed_process = _run_streaming_subprocess(
            cmd_str_list,
            capture_stdout=capture_stdout,
            capture_stderr=capture_stderr,
            cwd=run_dir,
            env=env,
        )
    elif interactive:
        completed_process = subprocess.run(
            cmd_str_list,
            env=env,
            umask=0o077 if _PRIVATE_INSTALL_DIR.get() is not None else -1,
            stdout=subprocess.PIPE if capture_stdout else None,
            stderr=subprocess.PIPE if capture_stderr else None,
            encoding="utf-8",
            errors="replace",
            check=False,
            cwd=run_dir,
        )
    else:
        completed_process = _run_captured(
            cmd_str_list, env, run_dir=run_dir, capture_stdout=capture_stdout, capture_stderr=capture_stderr
        )

    # an installer quotes an operand it rejects as typed, so its output can carry the credentials of a URL
    completed_process.stdout, completed_process.stderr = (
        None if output is None else redact_url_credentials(output)
        for output in (completed_process.stdout, completed_process.stderr)
    )
    if capture_stdout and log_stdout and not stream_output:
        _LOGGER.debug(f"stdout: {completed_process.stdout}".rstrip())
    if capture_stderr and log_stderr and not stream_output:
        _LOGGER.debug(f"stderr: {completed_process.stderr}".rstrip())
    _LOGGER.debug("returncode: %s", completed_process.returncode)

    return completed_process


def _subprocess_env(env_overrides: dict[str, str | None] | None) -> dict[str, str]:
    env: Final[dict[str, str]] = _fix_subprocess_env(dict(os.environ))
    for key, value in (env_overrides or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    if (directory := _PRIVATE_INSTALL_DIR.get()) is not None:
        env.pop("PYTHONPYCACHEPREFIX", None)
        env.update(
            TMPDIR=str(directory), TEMP=str(directory), TMP=str(directory), PIP_LOG=os.devnull, PIP_REPORT=os.devnull
        )
    return env


def _prepare_command(
    cmd: Sequence[str | Path], env: dict[str, str], run_dir: str | None, *, managed_venv_write: bool
) -> list[str]:
    if run_dir and managed_venv_write:
        mkdir_managed(Path(run_dir))
    elif run_dir:
        Path(run_dir).mkdir(parents=True, exist_ok=True)
    cmd_str_list: Final[list[str]] = [str(c) for c in cmd]

    # keeps the working directory off a child Python's sys.path, so a local file cannot shadow a standard library
    # module (#1575)
    if cmd_str_list and "python" in Path(cmd_str_list[0]).name.lower():
        env.setdefault("PYTHONSAFEPATH", "1")
    if cmd_str_list[1:3] == ["-m", "pip"]:
        _protect_pip_arguments(cmd_str_list, env)
    if managed_venv_write and os.name == "posix":
        # Add to the child's inherited mask without changing the mask of pipx or any concurrent task.
        cmd_str_list[:0] = ["/bin/sh", "-c", 'umask go-w && exec "$@"', "pipx"]
    return cmd_str_list


def _protect_pip_arguments(cmd: list[str], env: dict[str, str]) -> None:
    private: Final[list[str]] = [arg for arg in cmd[3:] if has_url_credentials_requiring_protection(arg)]
    if not private:
        return
    if any(_VCS_SCHEME.search(arg.partition("://")[0]) for arg in private):
        msg = "Use your version control credential helper for repository URLs with credentials."
        raise PipxError(msg)
    env["PIPX_PRIVATE_PIP_ARGS"] = json.dumps(cmd[3:])
    # Load only pipx's two stdlib-only modules from its installation, including when pipx runs as a zipapp.
    cmd[1:] = [
        "-c",
        """\
import sys
if sys.path[:1] == [""]:
    del sys.path[0]
from types import ModuleType
package = ModuleType("_pipx_installer")
package.__path__ = [sys.argv.pop(1)]
sys.modules[package.__name__] = package
import runpy
runpy.run_module("_pipx_installer._private_pip", run_name="__main__", alter_sys=True)
""",
        str(Path(__file__).parent),
    ]


def _run_streaming_subprocess(
    cmd: list[str],
    *,
    capture_stdout: bool,
    capture_stderr: bool,
    cwd: str | None,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    stdout_destination: Final[TextIO] = sys.stderr if _STREAM_STDOUT_TO_STDERR.get() else sys.stdout
    # rich, which pip draws its bar with, takes TTY_COMPATIBLE and COLUMNS for the terminal we forward the output to;
    # on Windows the child reads a pipe and cannot measure that terminal itself
    if stdout_destination.isatty():
        env.setdefault("TTY_COMPATIBLE", "1")
        env.setdefault("COLUMNS", str(terminal_size(stdout_destination, fallback=(80, 24)).columns))
    stdout_chunks: Final[list[str]] = []
    stderr_chunks: Final[list[str]] = []
    channels: Final[dict[str, _StreamChannel]] = {
        name: _open_stream_channel(destination)
        for name, destination, capture in (
            ("stdout", stdout_destination, capture_stdout),
            ("stderr", sys.stderr, capture_stderr),
        )
        if capture
    }
    try:
        with (
            _start_interruptible_process(
                lambda: subprocess.Popen(
                    cmd,
                    env=env,
                    umask=0o077 if _PRIVATE_INSTALL_DIR.get() is not None else -1,
                    stdin=subprocess.DEVNULL,
                    stdout=channels["stdout"].child if capture_stdout else None,
                    stderr=channels["stderr"].child if capture_stderr else None,
                    cwd=cwd,
                    start_new_session=True,
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
            ) as process,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            for channel in channels.values():
                if not channel.terminal:
                    channel.close_child()
            sinks: Final[dict[str, tuple[TextIO, list[str]]]] = {
                "stdout": (stdout_destination, stdout_chunks),
                "stderr": (sys.stderr, stderr_chunks),
            }
            try:
                futures: Final[dict[str, Future[None]]] = {
                    # each reader needs the caller's context to buffer the output of a fan-out task waiting its turn
                    name: executor.submit(copy_context().run, _tee_subprocess_output, channel.reader, *sinks[name])
                    for name, channel in channels.items()
                }
                returncode: Final[int] = process.wait()
                for name, channel in channels.items():
                    if channel.terminal:
                        # macOS discards what a pseudo-terminal still queues once its last child end closes, so hold
                        # ours open until the reader has taken everything the exited child wrote
                        _wait_until_drained(channel.reader, futures[name])
            except BaseException:
                # the readers return only once nothing holds the child's ends, a build backend the child started
                # included, so the whole group must go before the executor joins them
                stop_process_group(process)
                raise
            finally:
                # a pseudo-terminal reader returns only once every child end is closed, so ours must close before the
                # executor joins the readers, also when Ctrl-C lands while the readers start or the child runs
                for channel in channels.values():
                    channel.close_child()
            for future in futures.values():
                future.result()
    finally:
        for channel in channels.values():
            channel.close()
    return subprocess.CompletedProcess(
        cmd,
        returncode,
        _without_terminal_escapes("".join(stdout_chunks) if capture_stdout else None),
        _without_terminal_escapes("".join(stderr_chunks) if capture_stderr else None),
    )


def _open_stream_channel(destination: TextIO) -> _StreamChannel:
    # pip and uv draw a progress bar only onto a terminal, and a pipe hides the one pipx forwards the output to, so
    # hand the child a pseudo-terminal instead whenever the platform offers one
    if not WINDOWS and destination.isatty():
        reader, child = pty.openpty()
        size: Final[os.terminal_size] = terminal_size(destination, fallback=(80, 24))
        with suppress(OSError):
            fcntl.ioctl(child, termios.TIOCSWINSZ, struct.pack("HHHH", size.lines, size.columns, 0, 0))
        return _StreamChannel(reader=reader, child=child, terminal=True)
    reader, child = os.pipe()
    return _StreamChannel(reader=reader, child=child, terminal=False)


@dataclass(slots=True, kw_only=True)  # simplint: ignore[dataclass-frozen]  # close() marks descriptors closed
class _StreamChannel:
    reader: int
    child: int
    terminal: bool

    def close(self) -> None:
        self.close_child()
        if self.reader != -1:
            os.close(self.reader)
            self.reader = -1

    def close_child(self) -> None:
        if self.child != -1:
            os.close(self.child)
            self.child = -1


@contextmanager
def _start_interruptible_process(
    start: Callable[[], _StartedProcess],
) -> Generator[_StartedProcess]:
    with ExitStack() as cleanup:
        process: _StartedProcess | None = None
        try:
            # A fast child can signal pipx before Popen returns the handle we need to reap it.
            with uninterrupted():
                process = start()
                cleanup.enter_context(process)
                cleanup.enter_context(stopped_on_interrupt(process))
            yield process
        except KeyboardInterrupt:
            if process is not None and (not WINDOWS or process.poll() is None):
                with uninterrupted():
                    # An interrupt during startup can arrive before anything can drain the child's output.
                    stop_process_group(process, force=True)
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=1)
            raise


def _tee_subprocess_output(source: int, destination: TextIO, chunks: list[str]) -> None:
    write_error: OSError | UnicodeError | None = None
    pending_carriage_return: bool = False
    for decoded in chain(
        codecs.iterdecode(iter(lambda: _read_stream(source), b""), "utf-8", errors="replace"),
        (None,),
    ):
        chunk = ("\r" if pending_carriage_return else "") + (decoded or "")
        if decoded is not None:
            # hold a trailing \r back until the next read shows whether it starts a \r\n
            pending_carriage_return = chunk.endswith("\r")
            chunk = (chunk[:-1] if pending_carriage_return else chunk).replace("\r\n", "\n")
        if not chunk:
            continue
        chunks.append(chunk)
        if write_error is None:
            try:
                destination.write(chunk)
                destination.flush()
            except (OSError, UnicodeError) as error:
                write_error = error
    if write_error is not None:
        raise write_error


def _read_stream(source: int) -> bytes:
    try:
        return os.read(source, 8 * 1024)
    except OSError as error:
        # a pseudo-terminal reports the departed child this way rather than as an end of file
        if error.errno == errno.EIO:
            return b""
        raise


def _wait_until_drained(reader: int, reading: Future[None]) -> None:
    poll_seconds: Final[float] = 0.01
    while not reading.done() and select.select([reader], [], [], poll_seconds)[0]:
        time.sleep(poll_seconds)


def _without_terminal_escapes(output: str | None) -> str | None:
    # a child colours what it writes to a terminal, or to a pipe under FORCE_COLOR, and the escapes split the words pipx
    # reads out of the captured copy
    if output is None:
        return None
    return _TERMINAL_ESCAPE.sub("", output)


def _run_captured(
    cmd_str_list: list[str],
    env: dict[str, str],
    *,
    run_dir: str | None,
    capture_stdout: bool,
    capture_stderr: bool,
) -> subprocess.CompletedProcess[str]:
    # a child writing straight to the terminal would cut into the output of the fan-out task whose turn it is
    hold_stderr: Final[bool] = not capture_stderr and output_is_held()
    with _start_interruptible_process(
        lambda: subprocess.Popen(
            cmd_str_list,
            env=env,
            umask=0o077 if _PRIVATE_INSTALL_DIR.get() is not None else -1,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture_stdout else None,
            stderr=subprocess.PIPE if capture_stderr or hold_stderr else None,
            encoding="utf-8",
            errors="replace",
            text=True,
            cwd=run_dir,
            # a terminal's Ctrl-C then reaches pipx alone, which decides whether the child finishes; a new session
            # rather than just a new group, as the terminal stops a background group reading or writing it
            start_new_session=True,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    ) as process:
        try:
            stdout, stderr = process.communicate()
        except BaseException:
            # like subprocess.run, so an interrupt does not leave the child running
            process.kill()
            raise
    if hold_stderr:
        sys.stderr.write(stderr)
    return subprocess.CompletedProcess(
        process.args,
        process.returncode,
        _without_terminal_escapes(stdout),
        None if hold_stderr else _without_terminal_escapes(stderr),
    )


def _site_packages_from_probe(venv: Path, output: str) -> list[Path] | None:
    with suppress(OSError, RuntimeError, ValueError):  # decoding or resolving malformed paths can fail
        match json.loads(output):
            case [str(purelib), str(platlib)] if (purelib_path := Path(purelib)).is_absolute() and (
                platlib_path := Path(platlib)
            ).is_absolute():
                root: Final[Path] = venv.resolve()
                resolved_purelib, resolved_platlib = purelib_path.resolve(), platlib_path.resolve()
                if resolved_purelib.parent.is_relative_to(root) and resolved_platlib.parent.is_relative_to(root):
                    # Some layouts point both scheme names at the same directory through symlinks.
                    return [purelib_path] if resolved_purelib == resolved_platlib else [purelib_path, platlib_path]
    return None


@contextmanager
def stream_subprocess_stdout_to_stderr(*, enabled: bool) -> Generator[None, None, None]:
    """Send the standard output of the subprocesses of the enclosed block to standard error.

    :param enabled: whether to redirect the output.
    :yields: nothing, while the enclosed block runs.
    """
    token: Final[Token[bool]] = _STREAM_STDOUT_TO_STDERR.set(enabled)
    try:
        yield
    finally:
        _STREAM_STDOUT_TO_STDERR.reset(token)


def subprocess_post_check(completed_process: subprocess.CompletedProcess[str], *, streamed: bool = False) -> None:
    """Raise when a subprocess has failed, after showing the output it captured.

    :param completed_process: the finished process.
    :param streamed: whether its output was already shown live, so it is not shown again.
    :raises PipxError: when the process exited with a non-zero return code.
    """
    if not completed_process.returncode:
        return
    # a streamed run already showed its output live
    if not streamed and completed_process.stdout is not None:
        # JSON output keeps stdout for the envelope
        destination: Final[TextIO] = sys.stderr if _STREAM_STDOUT_TO_STDERR.get() else sys.stdout
        print(completed_process.stdout, file=destination, end="")  # relays subprocess output to the user
    if not streamed and completed_process.stderr is not None:
        print(completed_process.stderr, file=sys.stderr, end="")  # ruff:ignore[print]  # relays subprocess output to the user
    msg = f"{redact_command_line(completed_process.args)!r} failed"
    raise PipxError(msg, backend_output=as_displayed(completed_process.stderr or completed_process.stdout or ""))


def as_displayed(output: str) -> str:
    """Return the output of a process as a terminal last showed it.

    :param output: what the process wrote.
    :returns: the output with each line cut to the text after its last carriage return, and stripped.
    """
    # a progress bar redraws its line after each carriage return, so a terminal keeps only the text after the last
    return "\n".join(line.rpartition("\r")[2].rstrip() for line in output.split("\n")).strip()


@contextmanager
def private_installer_staging(directory: Path | None) -> Generator[None]:
    """Place installer temporary files inside an owner-only directory.

    :param directory: the private staging directory, or None to restore ordinary installer permissions.
    :yields: while installer subprocesses use the directory.
    """
    token: Final[Token[Path | None]] = _PRIVATE_INSTALL_DIR.set(directory)
    try:
        yield
    finally:
        _PRIVATE_INSTALL_DIR.reset(token)


__all__ = [
    "as_displayed",
    "exec_app",
    "get_site_packages",
    "private_installer_staging",
    "run_pypackage_bin",
    "run_subprocess",
    "stream_subprocess_stdout_to_stderr",
    "subprocess_post_check",
]
