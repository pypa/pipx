from __future__ import annotations

from pipx.constants import WINDOWS

__lazy_modules__ = [
    "itertools",
    "pathlib",
    "pipx.commands.common",
    "pipx.subprocess_runner",
    "pipx.util",
    "pipx.venv",
    "typing",
]

import os
from itertools import chain
from pathlib import Path
from typing import Final, NoReturn

from pipx.commands.common import exposed_app_names, is_venv_resource_path
from pipx.subprocess_runner import exec_app
from pipx.util import PipxError
from pipx.venv import Venv


def execute(package: str, venv_dir: Path, app: str, app_args: list[str]) -> NoReturn:
    """Run an app of a managed environment, replacing the current process.

    :param package: the name of the package, as shown to the user.
    :param venv_dir: the directory of the environment.
    :param app: the name of the app to run.
    :param app_args: the arguments to pass to the app.
    :raises PipxError: when the environment or the app does not exist, or the app path is outside the environment.
    """
    if not venv_dir.is_dir():
        msg = f"pipx does not manage environment {package!r}."
        raise PipxError(msg)

    venv: Final[Venv] = Venv(venv_dir)
    app_paths: Final[dict[str, Path]] = {}
    for managed_package in (venv.pipx_metadata.main_package, *venv.pipx_metadata.injected_packages.values()):
        for path in chain(
            managed_package.resources.app_paths,
            *managed_package.resources.app_paths_of_dependencies.values(),
        ):
            # an app installed with a suffix is on PATH under the suffixed name, which is the one users type
            for name in {path.name, *exposed_app_names(path.name, managed_package.exposure.suffix)}:
                app_paths[Path(name).stem if WINDOWS and Path(name).suffix.lower() == ".exe" else name] = path
    if (app_path := app_paths.get(app)) is None:
        available: Final[str] = ", ".join(sorted(app_paths)) or "none"
        msg = f"Application {app!r} was not found in environment {package!r}.\nAvailable applications: {available}"
        raise PipxError(msg, wrap_message=False)
    if not is_venv_resource_path(app_path, venv.bin_path, venv.root):
        msg = (
            f"Application {app!r} has a recorded path outside {venv.bin_path}: {str(app_path)!r}.\n"
            "Reinstall the package in this store to refresh its recorded paths."
        )
        raise PipxError(msg, wrap_message=False)
    if not app_path.is_file():
        msg = (
            f"Application {app!r} is missing from environment {package!r} at {app_path}.\n"
            f"Reinstall it with `pipx reinstall {package}`."
        )
        raise PipxError(msg, wrap_message=False)

    environment: Final[dict[str, str]] = dict(os.environ)
    environment["VIRTUAL_ENV"] = str(venv_dir)
    environment["PATH"] = (
        os.pathsep.join((str(venv.bin_path), path)) if (path := environment.get("PATH")) else str(venv.bin_path)
    )
    exec_app([app_path, *app_args], env=environment)


__all__ = [
    "execute",
]
