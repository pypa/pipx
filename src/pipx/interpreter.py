from __future__ import annotations

from pipx.constants import WINDOWS, FetchPythonOptions

__lazy_modules__ = ["configparser", "importlib.util", "packaging", "pathlib", "pipx.self_install", "subprocess"]

import logging
import os
import re
import subprocess
import sys
from configparser import ConfigParser
from configparser import Error as ConfigParserError
from functools import cache
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self

from packaging import version

from pipx.self_install import get_environment_value
from pipx.util import PipxError, which_on_path

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_LAUNCHER_VERSION: Final[re.Pattern[str]] = re.compile(
    r"""
    [0-9]+        # major version
    (?:\.[0-9]+)?  # optional minor version
    """,
    re.VERBOSE,
)

if TYPE_CHECKING:
    #: The default Python, which the module ``__getattr__`` computes on first access.
    DEFAULT_PYTHON: str


def find_python_interpreter(python_version: str, fetch_python: FetchPythonOptions) -> str:
    """Find the interpreter for a Python version, fetching a standalone one when the options allow it.

    :param python_version: the Python version or path to find.
    :param fetch_python: when to fetch a standalone Python.
    :returns: the path of the interpreter.
    :raises InterpreterResolutionError: when no interpreter is found.
    :raises PipxError: when pipx cannot fetch the requested standalone build.
    """
    if fetch_python == FetchPythonOptions.ALWAYS:
        if _has_path_separator(python_version) or Path(python_version).drive:
            msg = (
                f"--fetch-python={FetchPythonOptions.ALWAYS} requires a Python version "
                f"(e.g. '3.13'), got '{python_version}'."
            )
            raise PipxError(msg)
        return _fetch_standalone_interpreter(python_version)

    # a bare name such as 3.11 must not match a file of that name in the working directory
    if _has_path_separator(python_version) and Path(python_version).is_file():
        return python_version
    if found := _python_command(python_version):
        return found

    try:
        if found := _system_python_version(python_version):
            return found
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        if fetch_python != FetchPythonOptions.MISSING:
            raise InterpreterResolutionError(source="py launcher", version=python_version) from error

    if fetch_python == FetchPythonOptions.MISSING:
        return _fetch_standalone_interpreter(python_version)

    raise InterpreterResolutionError(source="PATH", version=python_version)


def _has_path_separator(python: str) -> bool:
    return os.sep in python or "/" in python


def _fetch_standalone_interpreter(python_version: str) -> str:
    from pipx import standalone_python  # ruff:ignore[import-outside-top-level]  # pulls in http.client, slows startup

    try:
        return standalone_python.download_python_build_standalone(python_version)
    except standalone_python.NoMatchingPythonError as error:
        raise InterpreterResolutionError(
            source="the python-build-standalone project", version=python_version
        ) from error


def _python_command(python: str) -> str | None:
    try:
        version.Version(python)
    except version.InvalidVersion:
        # Resolve command names here because uv might treat them as a version and search outside PATH.
        return which_on_path(python)
    return None


def _system_python_version(python: str) -> str | None:
    if not WINDOWS:
        return _find_unix_command_python(python) or find_py_launcher_python(python)
    if _LAUNCHER_VERSION.fullmatch(python) and (command := which_on_path(f"python{python}")):
        # Standalone builds can provide a versioned command without registering it with the Windows launcher.
        try:
            return find_py_launcher_python(python) or command
        except (subprocess.CalledProcessError, FileNotFoundError):
            return command
    return find_py_launcher_python(python)


def _find_unix_command_python(python_version: str) -> str | None:
    try:
        parsed_python_version: Final[version.Version] = version.parse(python_version)
    except version.InvalidVersion:
        _LOGGER.info("Invalid Python version: %s", python_version)
        return None

    if (
        parsed_python_version.epoch != 0
        or parsed_python_version.is_devrelease
        or parsed_python_version.is_postrelease
        or parsed_python_version.is_prerelease
    ):
        _LOGGER.info("Unsupported Python version: %s", python_version)
        return None

    # the commands carry at most the minor version, as python3 or python3.12 do
    python_command: Final[str] = f"python{'.'.join(python_version.split('.')[:2])}"

    if not (python_path := which_on_path(python_command)):
        _LOGGER.info("Command `%s` was not found on the system", python_command)
        return None

    if parsed_python_version.micro != 0:
        _LOGGER.warning(
            "The command '%s' located at '%s' will be used. "
            "It may not match the specified version %s at the micro/patch level.",
            python_command,
            python_path,
            python_version,
        )

    return python_path


def find_py_launcher_python(python_version: str | None = None) -> str | None:
    """Return the path of the py launcher when it can find the requested Python version.

    :param python_version: the Python version to look for, or None to accept any version.
    :returns: the path of the launcher, or None when it cannot provide the version.
    """
    py = which_on_path("py")
    if py and python_version:
        python_semver = python_version
        if python_version.startswith("python"):
            _LOGGER.warning(
                "Removing `python` from the start of the version, as pylauncher just expects the semantic version"
            )
            python_semver = python_semver.lstrip("python")
        # the Unix launcher reads only -X and -X.Y as a version and hands any other flag to the first interpreter its
        # search finds, which can be a .venv in a parent directory; see Action::from_main and venv_path_search in
        # https://github.com/brettcannon/python-launcher/blob/3c9f207c07d5fed612b04dbf2980f67d40aa24b3/src/cli.rs
        if not WINDOWS and not _LAUNCHER_VERSION.fullmatch(python_semver):
            return None
        py = subprocess.run(
            [str(Path(py).absolute()), f"-{python_semver}", "-I", "-S", "-c", "import sys; print(sys.executable)"],
            cwd=Path(sys.executable).anchor,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    return py


class InterpreterResolutionError(PipxError):
    """Error raised when no interpreter matches a Python version.

    :param source: where the search looked.
    :param version: the Python version that was searched for.
    :ivar source: where the search looked.
    :ivar version: the Python version that was searched for.
    """

    def __init__(self, source: str, version: str) -> None:
        self.source: Final[str] = source
        self.version: Final[str] = version
        message = (
            f"No executable for the provided Python version '{version}' found in {source}."
            " Check that the provided version is "
        )
        match source:
            case "py launcher":
                message += "listed when running `py --list`."
            case "PATH":
                message += "on your PATH or the file path is valid. "
                if "/" in version:
                    message += "The provided version looks like a path, but no executable was found there."
                elif "python" not in version:
                    message += (
                        "The provided version looks like a version, "
                        "but neither the python command nor the Python Launcher is on PATH."
                    )
            case "the python-build-standalone project":
                message += "listed in https://github.com/astral-sh/python-build-standalone/releases/latest."
            case "PIPX_DEFAULT_PYTHON":
                message += (
                    "on your PATH or the file path is valid. "
                    "Try setting it to an executable name (e.g. python3.10) "
                    "or a full path (e.g. /usr/bin/python3.10)."
                )
        super().__init__(message)

    # the message is built from the arguments, so pickle and copy rebuild the error from them rather than from it
    def __reduce__(self) -> tuple[type[Self], tuple[str, str]]:
        return type(self), (self.source, self.version)


def get_default_python_spec() -> str:
    """Return the Python spec that new environments use by default.

    :returns: the spec, from ``PIPX_DEFAULT_PYTHON`` or the running interpreter.
    """
    return get_environment_value("PIPX_DEFAULT_PYTHON") or sys.executable


def __getattr__(name: str) -> str:
    if name == "DEFAULT_PYTHON":
        return get_default_python()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


@cache
def get_default_python() -> str:
    """Return the path of the default Python interpreter.

    :returns: the path of the interpreter.
    :raises InterpreterResolutionError: when ``PIPX_DEFAULT_PYTHON`` does not select an available interpreter.
    """
    if not (python := get_environment_value("PIPX_DEFAULT_PYTHON")):
        if WINDOWS:
            return _find_default_windows_python()
        return str(Path(sys.executable).resolve())
    if _has_path_separator(python) and (path := Path(python)).is_file():
        return str(path.resolve())
    if found := _python_command(python):
        return found
    try:
        if found := _system_python_version(python):
            return found
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        raise InterpreterResolutionError(source="PIPX_DEFAULT_PYTHON", version=python) from error
    raise InterpreterResolutionError(source="PIPX_DEFAULT_PYTHON", version=python)


def _find_default_windows_python() -> str:
    # the Windows embeddable distribution ships without venv, so look for a system Python instead; the technique comes
    # from https://github.com/uranusjr/pipx-standalone
    if has_venv():
        return sys.executable
    msg: Final[str] = "No suitable Python found"
    if (python := find_py_launcher_python() or which_on_path("python")) is None:
        raise PipxError(msg)

    if "WindowsApps" not in python:
        return python

    # a Python under WindowsApps may be the Microsoft Store stub, which exits with 9009 or prints no version:
    # https://twitter.com/zooba/status/1212454929379581952
    proc: Final[subprocess.CompletedProcess[bytes]] = subprocess.run(
        [python, "-V"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise PipxError(msg)
    return python


def has_venv() -> bool:
    """Return whether the running Python ships the ``venv`` module.

    :returns: whether the module is available.
    """
    return find_spec("venv") is not None


def recordable_interpreter(python: Path) -> Path | None:
    """Return the interpreter to record for an environment, resolving a virtual environment to the one it was made from.

    :param python: the interpreter the environment was created with.
    :returns: the interpreter to record, or None when the base interpreter cannot be found.
    """
    # an interpreter inside a virtual environment, such as an activated bootstrap's python3, goes away with that
    # environment, and whoever creates the path again decides what install-all runs from a snapshot; the new
    # environment runs on the base interpreter instead
    if not (pyvenv_cfg := python.parent.parent / "pyvenv.cfg").is_file():
        return python
    config: Final[dict[str, str]] = read_pyvenv_cfg(pyvenv_cfg)
    # home keeps the directory the base interpreter ran from, such as a link that survives patch upgrades; executable,
    # resolved and written by venv since 3.11, covers a home without this name, as a macOS framework build has no python
    candidates: Final[list[Path]] = [Path(home) / python.name] if (home := config.get("home")) else []
    if executable := config.get("executable"):
        candidates.append(Path(executable))
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def read_pyvenv_cfg(pyvenv_cfg: Path) -> dict[str, str]:
    """Read the keys of a ``pyvenv.cfg`` file.

    :param pyvenv_cfg: the file to read.
    :returns: the keys and values, empty when the file cannot be read.
    """
    config: Final[ConfigParser] = ConfigParser(interpolation=None)
    try:
        # pyvenv.cfg has no section header, which ConfigParser requires
        config.read_string(f"[DEFAULT]\n{pyvenv_cfg.read_text(encoding='utf-8')}")
    except (OSError, UnicodeDecodeError, ConfigParserError):
        return {}
    return dict(config["DEFAULT"])


def absolute_python_path(interpreter: str | Path) -> str:
    """Anchor a resolved interpreter path before a subprocess changes its working directory.

    :param interpreter: the interpreter path returned by lookup.
    :returns: the absolute interpreter path, preserving symlinks.
    """
    if WINDOWS:
        return os.path.abspath(interpreter)  # ruff:ignore[os-path-abspath]  # Python 3.11 leaves drive paths relative
    return str(Path(interpreter).absolute())


__all__ = [
    "DEFAULT_PYTHON",
    "InterpreterResolutionError",
    "absolute_python_path",
    "find_py_launcher_python",
    "find_python_interpreter",
    "get_default_python",
    "get_default_python_spec",
    "has_venv",
    "read_pyvenv_cfg",
    "recordable_interpreter",
]
