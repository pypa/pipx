from __future__ import annotations

from pipx.constants import COMPLETION_SECTIONS, EXIT_CODE_OK, MAN_SECTIONS, ExitCode

__lazy_modules__ = [
    "contextlib",
    "pipx.commands.common",
    "pipx.commands.transaction",
    "pipx.commands.uninstall",
    "pipx.paths",
    "pipx.trash",
    "pipx.venv",
]

import stat
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from pipx.commands.common import drop_links_taken_over, get_venv_package_infos, get_venv_resource_paths
from pipx.commands.transaction import missing_reinstall_venvs, reinstall_metadata
from pipx.commands.uninstall import UninstallData, uninstall_all
from pipx.paths import CTX
from pipx.result import OperationData, OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.trash import rmdir
from pipx.venv import Venv

if TYPE_CHECKING:
    from pathlib import Path

    from pipx.pipx_metadata_file import PipxMetadata
    from pipx.venv import VenvContainer


def reset(
    venv_container: VenvContainer,
    local_bin_dir: Path,
    local_man_dir: Path,
    *,
    verbose: bool,
    dry_run: bool,
) -> OperationResult[ResetData]:
    """Remove every environment, exposed resource and cached file that pipx manages.

    :param venv_container: the container of the environments.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :param verbose: show the progress of the reset.
    :param dry_run: list what would be removed without removing it.
    :returns: the result listing the packages and the paths removed.
    """
    targets = (CTX.venvs, CTX.shared_libs, CTX.venv_cache, CTX.standalone_python_cachedir, CTX.logs, CTX.trash)
    if dry_run:
        # the exposed apps, manual pages, and completions live outside the pipx home, so list them too or the dry run
        # understates what a real reset unlinks
        environments: Final[tuple[PipxMetadata, ...]] = tuple(
            reinstall_metadata(venv_dir)
            for venv_dir in sorted({*venv_container.iter_venv_dirs(), *missing_reinstall_venvs()})
        )
        would_remove: Final[tuple[Path, ...]] = (
            *_exposed_resource_paths(environments, local_bin_dir, local_man_dir),
            *(target for target in targets if target.is_dir()),
        )
        return OperationResult(
            command=("reset",),
            data=ResetData(
                packages=tuple(sorted({environment.venv_dir.name for environment in environments})),
                removed=tuple(str(path) for path in would_remove),
            ),
            messages=tuple(
                OutputMessage(text=f"Would remove {path}", stream=OutputStream.STDOUT) for path in would_remove
            ),
        )

    # uninstalling unlinks the apps and the man pages, which live outside the pipx home
    uninstalled: Final[OperationResult[UninstallData]] = uninstall_all(
        venv_container, local_bin_dir, local_man_dir, verbose=verbose
    )
    removed: Final[list[str]] = []
    errors = list(uninstalled.errors)
    messages = list(uninstalled.messages)
    # Uninstalling can create the trash, so check which directories exist after it finishes.
    for target in targets:
        try:
            if not _is_directory(target):
                continue
            cleared = _remove(target)
        except OSError:
            cleared = False
        if cleared:
            removed.append(str(target))
        else:
            error = OperationError(code="reset_removal_failed", message=f"Failed to remove {target}.")
            errors.append(error)
            messages.append(OutputMessage(text=error.message, stream=OutputStream.STDERR, level=OutputLevel.ERROR))
    if not errors:
        messages.append(OutputMessage(text=f"pipx is back to a fresh install under {CTX.home}."))
    return OperationResult(
        command=("reset",),
        data=ResetData(
            packages=tuple(package.environment for package in uninstalled.data.packages),
            removed=tuple(removed),
        ),
        messages=tuple(messages),
        exit_code=ExitCode(1) if errors else EXIT_CODE_OK,
        errors=tuple(errors),
        succeeded=bool(removed) or uninstalled.succeeded,
    )


def _exposed_resource_paths(
    environments: tuple[PipxMetadata, ...], local_bin_dir: Path, local_man_dir: Path
) -> tuple[Path, ...]:
    exposed: set[Path] = set()
    for environment in environments:
        venv = Venv(environment.venv_dir)
        # the metadata of an interrupted reinstall comes from its backup, as the environment may have lost it
        package_infos = (
            (environment.main_package, *environment.injected_packages.values())
            if environment.main_package.package is not None
            else get_venv_package_infos(venv)
        )
        owned = get_venv_resource_paths("app", venv.bin_path, local_bin_dir, package_infos)
        for man_section in MAN_SECTIONS:
            owned |= get_venv_resource_paths(
                "man", venv.man_path / man_section, local_man_dir / man_section, package_infos
            )
        for completion_section in COMPLETION_SECTIONS:
            owned |= get_venv_resource_paths(
                "completion",
                venv.man_path.parent / completion_section,
                CTX.completion_dir / completion_section,
                package_infos,
            )
        exposed |= drop_links_taken_over(owned, environment.venv_dir)
    return tuple(sorted(exposed))


@dataclass(frozen=True, slots=True, kw_only=True)
class ResetData(OperationData):
    """Result data of the reset command.

    :ivar packages: the names of the packages whose environments were reset.
    :ivar removed: the names of the directories that were removed.
    """

    packages: tuple[str, ...]
    removed: tuple[str, ...]


def _is_directory(target: Path) -> bool:
    # On Python 3.14 and later, is_dir() also returns False for permission errors.
    try:
        return stat.S_ISDIR(target.stat().st_mode)
    except FileNotFoundError:
        return False


def _remove(target: Path) -> bool:
    if target != CTX.logs:
        rmdir(target, safe_rm=False)
        return not _is_directory(target)

    # Windows refuses to unlink the log this command holds open.
    for entry in target.iterdir():
        if entry == CTX.log_file:
            continue
        if entry.is_dir():
            rmdir(entry, safe_rm=False)
        else:
            with suppress(OSError):
                entry.unlink()
    return all(entry == CTX.log_file for entry in target.iterdir())


__all__ = [
    "ResetData",
    "reset",
]
