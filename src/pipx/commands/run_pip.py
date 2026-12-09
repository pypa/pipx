from __future__ import annotations

__lazy_modules__ = ["contextlib", "pipx.commands.common", "pipx.commands.transaction", "pipx.util", "pipx.venv"]

from contextlib import suppress
from typing import TYPE_CHECKING, Final

from pipx.commands.common import exposed_app_launchers, remove_dropped_app_launchers
from pipx.commands.transaction import preserve_venv, runs_from_venv
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from pathlib import Path

    from pipx.commands.common import AppLauncher
    from pipx.constants import ExitCode


def run_pip(package: str, venv_dir: Path, pip_args: list[str], *, verbose: bool) -> ExitCode:
    """Run pip inside the environment of a package.

    :param package: the name of the package, for the error message.
    :param venv_dir: the directory of the environment.
    :param pip_args: the arguments to pass to pip.
    :param verbose: show the output of pip.
    :returns: the exit code of pip.
    :raises PipxError: when the environment has no interpreter or an index path is empty.
    """
    venv: Final[Venv] = Venv(venv_dir, verbose=verbose)
    if not venv.python_path.exists():
        msg = f"pipx has no venv for {package!r}; run 'pipx list' to see the installed packages"
        raise PipxError(msg)
    installs: Final[bool] = pip_args[:1] == ["install"]
    venv.verbose = True
    launchers: dict[Path, AppLauncher] = {}
    if installs:
        # Broken resource metadata must not prevent a direct pip invocation.
        with suppress(AttributeError, OSError, RuntimeError, TypeError, ValueError):
            launchers = exposed_app_launchers(venv)
    previous = venv.package_metadata if launchers else {}
    # pip may change the pipx running this, which keeps importing its own version from the copy
    with preserve_venv(venv_dir, enabled=runs_from_venv(venv_dir)):
        exit_code: Final[ExitCode] = venv.run_pip_get_exit_code(pip_args)
    if exit_code == 0 and launchers and previous != venv.package_metadata:
        remove_dropped_app_launchers(venv, launchers)
    return exit_code


__all__ = [
    "run_pip",
]
