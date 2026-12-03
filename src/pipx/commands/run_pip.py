from __future__ import annotations

__lazy_modules__ = [
    "contextlib",
    "packaging.utils",
    "pathlib",
    "pipx.backends",
    "pipx.commands.common",
    "pipx.commands.transaction",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.util",
    "pipx.venv",
]

from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Final

from packaging.utils import canonicalize_name

from pipx.backends import PIP
from pipx.commands.common import get_expected_venv_resource_paths, package_name_from_spec, remove_stale_venv_resources
from pipx.commands.transaction import preserve_venv, runs_from_venv
from pipx.options import BackendOptions
from pipx.package_specifier import (
    absolute_path_pip_args,
    extract_index_options,
    install_specs,
    replace_index_options,
    without_editable_pip_args,
)
from pipx.paths import CTX
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from pipx.constants import ExitCode
    from pipx.pipx_metadata_file import PackageInfo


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
    index_args: Final[list[str]] = (
        absolute_path_pip_args(
            extract_index_options(pip_args[1:], split_short_equals=venv.backend_name != PIP), Path.cwd()
        )
        if installs
        else []
    )
    venv.verbose = True
    previous_resource_paths: set[Path] = set()
    if installs:
        # Broken resource metadata must not prevent a direct pip invocation.
        with suppress(AttributeError, TypeError):
            previous_resource_paths = get_expected_venv_resource_paths(
                venv, CTX.bin_dir, CTX.man_dir, include_legacy_app_links=True
            )
    # pip may change the pipx running this, which keeps importing its own version from the copy
    with preserve_venv(venv_dir, enabled=runs_from_venv(venv_dir)):
        exit_code: Final[ExitCode] = venv.run_pip_get_exit_code(pip_args)
    if (
        exit_code == 0
        and installs
        and _sync_main_package_metadata_after_runpip_install(venv, pip_args, index_args)
        and previous_resource_paths
    ):
        remove_stale_venv_resources(
            previous_resource_paths, venv, CTX.bin_dir, CTX.man_dir, include_legacy_app_links=True
        )
    return exit_code


def _sync_main_package_metadata_after_runpip_install(venv: Venv, pip_args: list[str], index_args: list[str]) -> bool:
    main_package: Final[PackageInfo] = venv.pipx_metadata.main_package
    if main_package.package is None:
        return False

    for package_spec, editable in install_specs(pip_args[1:]):
        package_name = package_name_from_spec(
            package_spec,
            str(venv.python_path),
            pip_args=["--editable"] if editable else [],
            verbose=venv.verbose,
            backend=BackendOptions(cli=venv.backend_name),
        )
        if canonicalize_name(package_name) != canonicalize_name(main_package.package):
            continue

        venv.update_package_metadata(
            package_name=main_package.package,
            package_or_url=package_spec,
            pip_args=_updated_main_package_pip_args(main_package.pip_args, index_args, editable=editable),
            exposure=main_package.exposure,
            is_main_package=True,
            pinned=main_package.pinned,
        )
        return True
    return False


def _updated_main_package_pip_args(existing_pip_args: list[str], index_args: list[str], *, editable: bool) -> list[str]:
    pip_args = without_editable_pip_args(existing_pip_args)
    # Upgrade and reinstall must use the same indexes as the latest install.
    if index_args:
        pip_args = replace_index_options(pip_args, index_args)
    if editable:
        pip_args.append("--editable")
    return pip_args


__all__ = [
    "run_pip",
]
