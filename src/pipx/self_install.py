from __future__ import annotations

__lazy_modules__ = ["json", "packaging.utils", "shutil", "typing"]

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Final, TypeAlias

from packaging.utils import canonicalize_name

_JsonValue: TypeAlias = bool | int | float | str | list["_JsonValue"] | dict[str, "_JsonValue"] | None
#: The directory that pipx installs into when it runs as a global, self-managed installation.
DEFAULT_PIPX_GLOBAL_HOME: Final[Path] = Path("/opt/pipx")


def discover_self_managed_environment() -> dict[str, str]:
    """Return the environment variables of the self-managed pipx environment that pipx runs from.

    :returns: the variables to apply, empty when pipx does not run from a self-managed environment.
    """
    if os.name == "nt":
        return {}

    venv: Final[Path] = Path(sys.prefix)
    if venv.parent.name != "venvs":
        return {}

    try:
        metadata: Final[_JsonValue] = json.loads((venv / "pipx_metadata.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(metadata, dict) or not _matches_self_managed_name(venv.name, metadata):
        return {}

    environment: Final[dict[str, str]] = {}
    # a blank value counts as unset, as it does in get_environment_value below
    global_home_raw: Final[str | None] = os.environ.get("PIPX_GLOBAL_HOME")
    global_home: Final[Path] = Path(
        global_home_raw if global_home_raw and global_home_raw.strip() else DEFAULT_PIPX_GLOBAL_HOME
    ).expanduser()
    # a pipx installed with --global serves every user, so only --global may select the global paths
    if (home := venv.parent.parent).resolve() != global_home.resolve():
        environment["PIPX_HOME"] = str(home)
        invoked_executable: Final[Path | None] = _invoked_executable(sys.argv[0])
        # only the exposed link, a link outside the venv that leads into it, names the bin directory; compare real
        # locations, as ".." or a symlinked directory spell the venv's own script as a path outside the venv
        real_venv: Final[Path] = venv.resolve()
        if (
            invoked_executable is not None
            and not invoked_executable.parent.resolve().is_relative_to(real_venv)
            and invoked_executable.resolve().is_relative_to(real_venv)
        ):
            environment["PIPX_BIN_DIR"] = str(invoked_executable.parent)

    source_interpreter: Final[_JsonValue] = metadata.get("source_interpreter")
    if (
        isinstance(source_interpreter, dict)
        and source_interpreter.get("__type__") == "Path"
        and isinstance(source_path := source_interpreter.get("__Path__"), str)
        and (backing := _backing_interpreter(Path(source_path), venv)) is not None
    ):
        environment["PIPX_DEFAULT_PYTHON"] = str(backing)
    return environment


def _matches_self_managed_name(name: str, metadata: dict[str, _JsonValue]) -> bool:
    # Wheel data can include a metadata file, so check the directory name pipx would assign to its own environment.
    main_package = metadata.get("main_package")
    if not isinstance(main_package, dict) or main_package.get("package") != "pipx":
        return False
    if metadata.get("pipx_metadata_version") == "0.1" and "suffix" not in main_package:
        # Version 0.1 stored the suffix only in the directory name.
        return name.startswith("pipx")
    if not isinstance(suffix := main_package.get("suffix", ""), str):
        return False
    expected = f"pipx{suffix}"
    # Older installations used the suffix verbatim, even if the metadata has since been rewritten.
    return name == expected or name == canonicalize_name(expected)


def backs_self_managed_venv(source_interpreter: Path, venv: Path) -> bool:
    """Return whether an interpreter is the one of a virtual environment.

    :param source_interpreter: the interpreter to check.
    :param venv: the directory of the virtual environment.
    :returns: whether the interpreter is the Python of the environment.
    """
    return _backing_interpreter(source_interpreter, venv) is not None


def _backing_interpreter(source_interpreter: Path, venv: Path) -> Path | None:
    # Keep the checked target so discovery does not resolve an alias again when it selects the interpreter.
    try:
        backing: Final[Path] = (venv / "bin" / "python").resolve(strict=True)
        return backing if source_interpreter.resolve(strict=True) == backing else None
    except (OSError, RuntimeError, ValueError):  # Before Python 3.13, a symlink loop raises RuntimeError.
        return None


def _invoked_executable(executable: str) -> Path | None:
    if os.sep in executable or (os.altsep is not None and os.altsep in executable):
        return Path(executable).absolute()
    if found := shutil.which(executable):
        return Path(found)
    return None


_SELF_MANAGED_ENVIRONMENT: Final[dict[str, str]] = discover_self_managed_environment()


def get_environment_value(name: str) -> str | None:
    """Return the value of a variable, from the environment or the self-managed pipx environment.

    :param name: the environment variable to look up, falling back to the self-managed pipx environment.
    :returns: the value, or None when the variable is set nowhere or only to whitespace.
    """
    # a blank value, such as PIPX_HOME=" " from an unset shell variable, counts as unset:
    # Path(" ") would otherwise resolve to a directory named with spaces under the working directory,
    # and a blank PIPX_DEFAULT_PYTHON would be looked up as an interpreter name
    value: Final[str | None] = os.environ.get(name, _SELF_MANAGED_ENVIRONMENT.get(name))
    return value if value and value.strip() else None


__all__ = [
    "DEFAULT_PIPX_GLOBAL_HOME",
    "backs_self_managed_venv",
    "discover_self_managed_environment",
    "get_environment_value",
]
