from __future__ import annotations

from pipx.constants import (
    COMPLETION_SECTIONS,
    EXIT_CODE_OK,
    EXIT_CODE_UNINSTALL_ERROR,
    EXIT_CODE_UNINSTALL_VENV_NONEXISTENT,
    MAN_SECTIONS,
)
from pipx.emojis import HAZARD, SLEEP, STARS

__lazy_modules__ = [
    "pipx.commands.common",
    "pipx.commands.transaction",
    "pipx.paths",
    "pipx.pipx_metadata_file",
    "pipx.trash",
    "pipx.venv",
    "pipx.wrap",
    "shutil",
]

import logging
from dataclasses import dataclass
from shutil import which
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from pathlib import Path

    from pipx.pipx_metadata_file import PackageInfo

from pipx.commands.common import (
    drop_links_taken_over,
    get_venv_package_infos,
    get_venv_resource_paths,
    reuse_resource_dir_scans,
    shareable_paths,
)
from pipx.commands.transaction import missing_reinstall_venvs, recover_reinstall
from pipx.paths import CTX
from pipx.pipx_metadata_file import PipxMetadata
from pipx.result import OperationData, OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.trash import rmdir_via_trash, safe_unlink
from pipx.venv import Venv, VenvContainer
from pipx.wrap import escape_control_chars

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def uninstall_all(
    venv_container: VenvContainer,
    local_bin_dir: Path,
    local_man_dir: Path,
    *,
    verbose: bool,
) -> OperationResult[UninstallData]:
    """Uninstall every environment, with the apps and man pages it exposes.

    :param venv_container: the container of the environments.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :param verbose: show the progress of the uninstall.
    :returns: the result listing the uninstalled packages and the errors.
    """
    errors: Final[list[OperationError]] = []
    messages: Final[list[OutputMessage]] = []
    packages: Final[list[_UninstalledPackage]] = []
    # restoring an interrupted reinstall changes the directories the shared scan reads, so restore all before it starts
    venv_dirs: Final[list[Path]] = []
    for venv_dir in [*venv_container.iter_venv_dirs(), *sorted(missing_reinstall_venvs())]:
        with venv_container.venv_lock(venv_dir):
            venv_dirs.append(recover_reinstall(venv_dir))
    with reuse_resource_dir_scans():
        for venv_dir in venv_dirs:
            with venv_container.venv_lock(venv_dir):
                result: Final[OperationResult[UninstallData]] = uninstall(
                    venv_dir, local_bin_dir, local_man_dir, verbose=verbose, warn_shared=False
                )
            errors.extend(result.errors)
            messages.extend(result.messages)
            packages.extend(result.data.packages)

    return OperationResult(
        command=("uninstall-all",),
        data=UninstallData(
            packages=tuple(sorted(packages, key=lambda package: package.environment)),
        ),
        messages=tuple(messages),
        exit_code=EXIT_CODE_UNINSTALL_ERROR if errors else EXIT_CODE_OK,
        errors=tuple(sorted(errors, key=lambda error: error.environment or "")),
        succeeded=bool(packages),
    )


def uninstall(
    venv_dir: Path,
    local_bin_dir: Path,
    local_man_dir: Path,
    *,
    verbose: bool,
    warn_shared: bool = True,
) -> OperationResult[UninstallData]:
    """Uninstall an environment, with the apps and man pages it exposes.

    :param venv_dir: the directory of the environment.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :param verbose: show the progress of the uninstall.
    :param warn_shared: warn when another environment expects a removed manual page or completion.
    :returns: the result of the uninstall.
    """
    venv_dir = recover_reinstall(venv_dir)
    if not venv_dir.is_dir():
        messages: Final[list[OutputMessage]] = [OutputMessage(text=f"Nothing to uninstall for {venv_dir.name} {SLEEP}")]
        if app := which(venv_dir.name):
            messages.append(
                OutputMessage(text=f"{HAZARD}  Note: '{app}' still exists on your system and is on your PATH")
            )
        return OperationResult(
            command=("uninstall",),
            data=UninstallData(packages=()),
            messages=tuple(messages),
            exit_code=EXIT_CODE_UNINSTALL_VENV_NONEXISTENT,
            errors=(
                OperationError(
                    code="environment_uninstall_failed",
                    message=f"Nothing to uninstall for {venv_dir.name}.",
                    environment=venv_dir.name,
                ),
            ),
        )

    venv: Final[Venv] = Venv(venv_dir, verbose=verbose)
    package_infos: Final[tuple[PackageInfo, ...] | None] = get_venv_package_infos(venv)
    resource_paths: set[Path] = set()
    for man_section in MAN_SECTIONS:
        resource_paths |= get_venv_resource_paths(
            "man", venv.man_path / man_section, local_man_dir / man_section, package_infos
        )
    for completion_section in COMPLETION_SECTIONS:
        resource_paths |= get_venv_resource_paths(
            "completion",
            venv.man_path.parent / completion_section,
            CTX.completion_dir / completion_section,
            package_infos,
        )

    app_paths = get_venv_resource_paths("app", venv.bin_path, local_bin_dir, package_infos)
    removed = drop_links_taken_over(resource_paths | app_paths, venv_dir)
    for path in removed:
        _remove_resource(path)

    package_info: Final[PackageInfo | None] = next(
        (package_info for package_info in package_infos or () if package_info.package == venv.main_package_name),
        None,
    )
    # a removal killed halfway could drop the record but keep the package, which reinstall reads as a venv from pipx
    # before 0.15
    rmdir_via_trash(venv_dir)
    if venv_dir.is_dir():
        error: Final[OperationError] = OperationError(
            code="environment_uninstall_failed",
            message=f"Failed to remove environment {venv_dir}.",
            environment=venv.name,
        )
        return OperationResult(
            command=("uninstall",),
            data=UninstallData(packages=()),
            messages=(OutputMessage(text=error.message, stream=OutputStream.STDERR, level=OutputLevel.ERROR),),
            exit_code=EXIT_CODE_UNINSTALL_ERROR,
            errors=(error,),
        )
    warnings = _shared_resource_warnings(venv_dir, local_man_dir, removed & resource_paths) if warn_shared else []
    return OperationResult(
        command=("uninstall",),
        data=UninstallData(
            packages=(
                _UninstalledPackage(
                    environment=venv.name,
                    package=str(package_info.package) if package_info is not None else venv.name,
                    version=None if package_info is None else package_info.package_version or None,
                    location=str(venv.root),
                ),
            )
        ),
        messages=(*warnings, OutputMessage(text=f"uninstalled {venv.name}! {STARS}")),
    )


def _remove_resource(path: Path) -> None:
    try:
        safe_unlink(path)
    except FileNotFoundError:
        _LOGGER.info("pipx did not find resource %s", path)
    else:
        _LOGGER.info("pipx removed resource %s", path)


def _shared_resource_warnings(venv_dir: Path, local_man_dir: Path, removed: set[Path]) -> list[OutputMessage]:
    warnings: Final[list[OutputMessage]] = []
    if not removed:
        return warnings
    for other in sorted(VenvContainer(venv_dir.parent).iter_venv_dirs()):
        if shared := removed & shareable_paths(PipxMetadata(other), CTX.bin_dir, local_man_dir):
            names = ", ".join(sorted(path.name for path in shared))
            scope = "--global " if CTX.is_global else ""
            text = f"{other.name} also provides {names}. To restore access, run `pipx repair {scope}{other.name}`."
            warnings.append(OutputMessage(text=escape_control_chars(text), stream=OutputStream.STDERR))
    return warnings


@dataclass(frozen=True, slots=True, kw_only=True)
class _UninstalledPackage:
    environment: str
    package: str
    version: str | None
    location: str


@dataclass(frozen=True, slots=True, kw_only=True)
class UninstallData(OperationData):
    """Result data of the uninstall commands.

    :ivar packages: the uninstalled packages.
    """

    packages: tuple[_UninstalledPackage, ...]


__all__ = [
    "UninstallData",
    "uninstall",
    "uninstall_all",
]
