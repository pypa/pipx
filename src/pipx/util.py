from __future__ import annotations  # simplint: ignore[catch-all-module]  # shared helpers have callers across pipx

__lazy_modules__ = ["contextlib", "locale", "pathlib", "pipx.redact", "pipx.wrap", "shutil"]

import locale
import logging
import os
import shutil
import stat
import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Final

from pipx.constants import MINGW, WINDOWS
from pipx.redact import redact_url_credentials
from pipx.wrap import pipx_wrap, unwrapped

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from filelock import BaseFileLock

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_OWNER_ONLY_MODE: Final[int] = 0o600


class PipxError(Exception):
    """Error that a pipx command reports to the user.

    :param message: the message to show.
    :param wrap_message: wrap the message to the width of the terminal.
    :param keep_newlines: wrap each line of the message on its own, keeping its line breaks, and leave an indented line,
        such as a command to run or the installer's own layout, as written.
    :param backend_output: the output of pip or uv, which a result envelope carries when the terminal already showed it.
    :ivar raw_message: the message without wrapping; a message given for wrapping is joined into one line, as the
        wrapped text joins it, unless ``keep_newlines`` keeps its lines.
    """

    def __init__(
        self, message: str, *, wrap_message: bool = True, keep_newlines: bool = False, backend_output: str = ""
    ) -> None:
        # a message written as an indented triple-quoted string must not carry its source layout into a JSON envelope
        self.raw_message: Final[str] = unwrapped(message) if wrap_message and not keep_newlines else message
        # what pip or uv said, for a result envelope to carry when the terminal already showed it live
        self.backend_output: Final[str] = backend_output
        # main prints a PipxError to standard error
        if not wrap_message:
            super().__init__(message)
        elif keep_newlines:
            super().__init__("\n".join(map(self._wrap_prose, message.splitlines())))
        else:
            super().__init__(pipx_wrap(message, stream=sys.stderr))

    @staticmethod
    def _wrap_prose(line: str) -> str:
        # wrapping an indented line would split a command a user copies, or redo the layout pip or uv chose
        return line if line[:1].isspace() else pipx_wrap(line, stream=sys.stderr)


class InstalledNameMismatchError(PipxError):
    """Error raised when an installed package has a name other than the one that was requested.

    :param installed_name: the name the installed package has.
    """

    def __init__(self, installed_name: str) -> None:
        self.installed_name: Final[str] = installed_name
        super().__init__(f"The package spec installed {installed_name!r}, a different name than expected.")


def mkdir(path: Path) -> None:
    """Create a directory and its parents, unless it exists already.

    :param path: the directory to create.
    """
    if path.is_dir():
        return
    _LOGGER.info("creating directory %s", path)
    mkdir_managed(path)


def mkdir_managed(path: Path, *, mode: int = 0o755) -> None:
    """Create pipx directories without granting group or other write access to newly created parents.

    :param path: the directory to create.
    :param mode: the requested mode of the leaf directory, before applying the umask.
    """
    if WINDOWS:
        path.mkdir(mode=mode, parents=True, exist_ok=True)
        return
    try:
        path.mkdir(mode=mode, exist_ok=True)
    except FileNotFoundError:
        # Path.mkdir applies its mode to the leaf only when parents=True.
        mkdir_managed(path.parent)
        path.mkdir(mode=mode, exist_ok=True)


def which_on_path(executable: str) -> str | None:
    """Find an executable by explicit path or in the directories on PATH.

    :param executable: a program name or explicit path.
    :returns: the executable path, if found.
    """
    if not WINDOWS or os.sep in executable or "/" in executable or Path(executable).drive:
        return shutil.which(executable)
    path: Final[str | None] = os.environ.get("PATH")
    if path is None:
        directories = [entry for entry in os.defpath.split(os.pathsep) if Path(entry).is_absolute()]
    elif path:
        directories = path.split(os.pathsep)
    else:
        return None
    # Check full filenames because Python 3.11 only applies PATHEXT to bare commands, which also search the cwd.
    extensions: Final[tuple[str, ...]] = tuple(
        extension.rstrip(".") if sys.version_info >= (3, 12) else extension
        for extension in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.WS;.MSC").split(os.pathsep)
        if extension and ":" not in extension and (extension == "." or extension == Path(extension).name)
    )
    names = tuple(executable + extension for extension in extensions)
    if executable.casefold().endswith(tuple(extension.casefold() for extension in extensions)):
        names = (executable,) if sys.version_info < (3, 12) else tuple(dict.fromkeys((executable, *names)))
    for directory in directories:
        # Path.absolute on Python 3.11 leaves a PATH entry relative to another drive unresolved.
        base: Final[Path] = Path(os.path.abspath(directory))  # ruff:ignore[os-path-abspath]  # preserve Windows drive-relative lookup
        for name in names:
            candidate: Final[Path] = base / name
            with suppress(OSError):
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
    return None


def get_pypackage_bin_path(binary_name: str) -> Path:
    """Return the path of a binary in a ``__pypackages__`` directory for the running Python version.

    :param binary_name: the file name of the binary, without a directory.
    :returns: the path of the binary.
    """
    return Path("__pypackages__") / f"{sys.version_info.major}.{sys.version_info.minor}" / "lib" / "bin" / binary_name


if WINDOWS:

    def get_venv_paths(root: Path) -> tuple[Path, Path, Path]:
        """Return the bin directory, the interpreter and the man directory of a virtual environment.

        :param root: the directory of the virtual environment.
        :returns: the three paths.
        """
        # the Microsoft Store Python redirects paths for sandboxing, so work from the real root:
        # https://github.com/pypa/pipx/issues/1164
        real_root: Final[Path] = root.resolve()
        bin_path: Final[Path] = real_root / ("bin" if MINGW else "Scripts")
        return (  # simplint: ignore[long-tuple-return]  # preserve the tuple return contract
            bin_path,
            bin_path / "python.exe",
            real_root / "share" / "man",
        )

else:

    def get_venv_paths(root: Path) -> tuple[Path, Path, Path]:
        """Return the bin directory, the interpreter and the man directory of a virtual environment.

        :param root: the directory of the virtual environment.
        :returns: the three paths.
        """
        bin_path: Final[Path] = root / "bin"
        return (  # simplint: ignore[long-tuple-return]  # preserve the tuple return contract
            bin_path,
            bin_path / "python",
            root / "share" / "man",
        )


def open_owner_only(path: str | os.PathLike[str], flags: int) -> int:
    """Open a file that only its owner can read.

    :param path: the file to open.
    :param flags: the flags to open the file with, as for ``os.open``.
    :returns: the file descriptor.
    """
    # logs record command lines that can carry secrets, and a global store keeps them under a world-readable /opt/pipx
    return os.open(path, flags, _OWNER_ONLY_MODE)


def owner_only_file_lock(path: Path) -> BaseFileLock:
    """Return a lock with owner-only permissions on POSIX.

    :param path: the path of the lock file.
    :returns: the lock, which is not yet held.
    """
    from filelock import FileLock  # ruff:ignore[import-outside-top-level]  # pulls in asyncio, slows startup

    if WINDOWS:
        return FileLock(path)
    _restrict_existing_lock(path)
    return FileLock(path, mode=_OWNER_ONLY_MODE)


def _restrict_existing_lock(path: Path) -> None:
    from os import O_NOFOLLOW, O_NONBLOCK, fchmod, fstat, geteuid  # ruff:ignore[import-outside-top-level]  # POSIX only

    try:
        descriptor: Final[int] = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    except OSError:
        return  # FileLock handles missing, inaccessible and invalid lock files.
    try:
        details: Final[os.stat_result] = fstat(descriptor)
        if (
            details.st_uid == geteuid()
            and details.st_nlink == 1
            and stat.S_ISREG(details.st_mode)
            and stat.S_IMODE(details.st_mode) != _OWNER_ONLY_MODE
        ):
            fchmod(descriptor, _OWNER_ONLY_MODE)
    finally:
        os.close(descriptor)


def read_pth_file(path: Path) -> str:
    """Read a ``.pth`` file with the encoding precedence of the ``site`` module.

    :param path: the file to read.
    :returns: the content of the file.
    """
    # Python 3.12+ decodes a .pth file as UTF-8 first and falls back to the locale encoding, so this reads both the
    # files written before the locale encoding below was used and those written with it
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return path.read_text(encoding=locale.getencoding())


def full_package_description(package_name: str, package_spec: str) -> str:
    """Describe a package for the user, with the credentials in its spec redacted.

    :param package_name: the package name, compared with the spec to decide whether to show both.
    :param package_spec: the spec the package was installed from.
    :returns: the description.
    """
    if package_name == package_spec:
        return redact_url_credentials(package_name)
    return f"{package_name} from spec {redact_url_credentials(package_spec)!r}"


def is_file_name(name: str) -> bool:
    """Return whether a name is a printable plain file name, which stays inside the directory it is joined to.

    :param name: the name to check.
    :returns: whether the name is a printable plain file name.
    """
    # joined to a directory, ".." names its parent and a separator or a drive leads anywhere; a control or other
    # non-printable character, printed by pipx list or an install summary, can rewrite what the terminal shows
    return name not in {"", ".."} and Path(name).name == name and name.isprintable()


def reject_empty_index(pip_args: Sequence[str]) -> None:
    """Refuse an index argument that has no value.

    :param pip_args: the arguments to check.
    :raises PipxError: when an index option has an empty value.
    """
    # an empty value usually comes from an unset variable, as in --index-url "$INDEX_URL", and uv reads it as the
    # default index
    long_options: Final[frozenset[str]] = frozenset({
        "--default-index",
        "--extra-index-url",
        "--index",
        "--index-url",
        "--pypi-url",
    })
    arguments: Final[Iterator[str]] = iter(pip_args)
    for argument in arguments:
        if argument == "--":
            break
        if argument.startswith("--"):
            option, separator, value = argument.partition("=")
            if option not in long_options:
                continue
            resolved: str | None = value if separator else next(arguments, None)
        elif argument.startswith("-") and argument != "-":
            option = "-i"
            resolved = _short_index_value(argument, arguments)
        else:
            continue
        if resolved is not None and not resolved.strip():
            msg = f"{option} is empty; pass the index URL or leave the option out"
            raise PipxError(msg)


def _short_index_value(argument: str, arguments: Iterator[str]) -> str | None:
    for index, letter in enumerate(argument[1:], start=1):
        if letter in "hnqvIUV":
            continue
        if letter != "i":
            break
        if attached := argument[index + 1 :]:
            return attached.removeprefix("=")
        return next(arguments, None)
    return None


def cli_operand_path(path: Path) -> str:
    """Return ``path`` in a form a command-line parser will not treat as an option.

    :param path: the filesystem path to pass as a command operand.
    :returns: the path with a relative prefix added when its first character is a dash.
    """
    rendered: Final[str] = str(path)
    # pathlib drops the current-directory prefix, which keeps a dash from being parsed as an option.
    return f".{os.sep}{rendered}" if rendered.startswith("-") else rendered


__all__ = [
    "InstalledNameMismatchError",
    "PipxError",
    "cli_operand_path",
    "full_package_description",
    "get_pypackage_bin_path",
    "get_venv_paths",
    "is_file_name",
    "mkdir",
    "mkdir_managed",
    "open_owner_only",
    "owner_only_file_lock",
    "read_pth_file",
    "reject_empty_index",
    "which_on_path",
]
