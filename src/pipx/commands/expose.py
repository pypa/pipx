from __future__ import annotations

from pipx.constants import COMPLETION_SECTIONS, MAN_SECTIONS, ExitCode

__lazy_modules__ = ["pipx.commands.common", "pipx.paths", "pipx.trash", "pipx.util", "pipx.venv"]

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from pipx.commands.common import (
    drop_links_taken_over,
    expose_package_resources,
    get_venv_resource_paths,
    is_venv_resource_path,
)
from pipx.paths import CTX
from pipx.result import OperationData, OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.trash import safe_unlink
from pipx.util import PipxError
from pipx.venv import Venv

if TYPE_CHECKING:
    from pathlib import Path

    from pipx.pipx_metadata_file import PackageInfo


def expose(venv_dir: Path, local_bin_dir: Path, local_man_dir: Path, *, verbose: bool) -> OperationResult[ExposureData]:
    """Expose the apps and man pages of an environment.

    :param venv_dir: the directory of the environment.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :param verbose: show the progress of the exposure.
    :returns: the result with the exposure of each environment.
    """
    return _set_exposure(venv_dir, local_bin_dir, local_man_dir, verbose=verbose, enabled=True)


def _set_exposure(
    venv_dir: Path,
    local_bin_dir: Path,
    local_man_dir: Path,
    *,
    verbose: bool,
    enabled: bool,
) -> OperationResult[ExposureData]:
    command: Final[tuple[str, ...]] = ("expose",) if enabled else ("unexpose",)
    if not venv_dir.is_dir():
        return _failure(command, venv_dir.name, f"pipx does not manage package {venv_dir.name}")

    venv: Final[Venv] = Venv(venv_dir, verbose=verbose)
    if venv.pipx_metadata.main_package.package is None:
        error = f"pipx cannot read metadata for package {venv.name}"
    elif enabled and (outside := _outside_resource(venv)) is not None:
        error = (
            f"{venv.name}: recorded resource path is outside its environment directory: {str(outside)!r}. "
            "Reinstall the package in this store to refresh its recorded paths."
        )
    else:
        error = None
    if error is not None:
        return _failure(command, venv.name, error)
    if not enabled and not venv.pipx_metadata.exposure_enabled:
        return _success(command, venv.name, _ExposureStatus.UNEXPOSED, f"{venv.name}: already unexposed")

    if enabled:
        return _enable_exposure(venv, local_bin_dir, local_man_dir)
    return _disable_exposure(venv, local_bin_dir, local_man_dir)


def _failure(command: tuple[str, ...], environment: str, error: str) -> OperationResult[ExposureData]:
    return OperationResult(
        command=command,
        data=ExposureData(environments=()),
        messages=(OutputMessage(text=error, stream=OutputStream.STDERR, level=OutputLevel.ERROR),),
        exit_code=ExitCode(1),
        errors=(OperationError(code="environment_expose_failed", message=error, environment=environment),),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ExposureData(OperationData):
    """Result data of the expose and unexpose commands.

    :ivar environments: the exposure status of each environment.
    """

    environments: tuple[_EnvironmentExposure, ...]


def _outside_resource(venv: Venv) -> Path | None:
    completion_dirs = tuple(venv.man_path.parent / section for section in COMPLETION_SECTIONS)
    for package in venv.package_metadata.values():
        for paths, directories in (
            (package.app_paths_to_expose, (venv.bin_path,)),
            (package.man_paths_to_expose, (venv.man_path,)),
            (package.completion_paths_to_expose, completion_dirs),
        ):
            for path in paths:
                if not any(is_venv_resource_path(path, directory, venv.root) for directory in directories):
                    return path
    return None


def _success(
    command: tuple[str, ...], environment: str, status: _ExposureStatus, message: str
) -> OperationResult[ExposureData]:
    return OperationResult(
        command=command,
        data=ExposureData(environments=(_EnvironmentExposure(environment=environment, status=status),)),
        messages=(OutputMessage(text=message),),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _EnvironmentExposure:
    environment: str
    status: _ExposureStatus


class _ExposureStatus(StrEnum):
    EXPOSED = "exposed"
    UNEXPOSED = "unexposed"


def _enable_exposure(venv: Venv, local_bin_dir: Path, local_man_dir: Path) -> OperationResult[ExposureData]:
    was_exposed: Final[bool] = venv.pipx_metadata.exposure_enabled
    linked_before: Final[set[Path] | None] = (
        _exposed_resources(venv, local_bin_dir, local_man_dir) if was_exposed else None
    )
    attempted: Final[int] = sum(
        len(package_metadata.app_paths_to_expose)
        + len(package_metadata.man_paths_to_expose)
        + len(package_metadata.completion_paths_to_expose)
        for package_metadata in venv.package_metadata.values()
    )
    if not was_exposed:
        venv.pipx_metadata.exposure_enabled = True
        venv.pipx_metadata.write(raise_on_error=True)
    try:
        collisions: Final[list[Path]] = [
            collision
            for package_metadata in venv.package_metadata.values()
            for collision in expose_package_resources(package_metadata, local_bin_dir, local_man_dir, force=False)
        ]
    except (OSError, PipxError):
        # links made before the failure stay on PATH, so only a failure that exposed nothing undoes the record
        if not was_exposed and not _exposed_resources(venv, local_bin_dir, local_man_dir):
            venv.pipx_metadata.exposure_enabled = False
            venv.pipx_metadata.write(raise_on_error=False)
        raise
    if collisions:
        # match the exception path above: if nothing was exposed, do not leave the record marked exposed
        rolled_back: Final[bool] = not was_exposed and not _exposed_resources(venv, local_bin_dir, local_man_dir)
        if rolled_back:
            venv.pipx_metadata.exposure_enabled = False
            venv.pipx_metadata.write(raise_on_error=False)
        summary: Final[str] = (
            f"{venv.name}: skipped {len(collisions)} resource(s) already present in the target directory"
        )
        return OperationResult(
            command=("expose",),
            data=ExposureData(
                environments=(
                    _EnvironmentExposure(
                        environment=venv.name,
                        status=_ExposureStatus.UNEXPOSED if rolled_back else _ExposureStatus.EXPOSED,
                    ),
                )
            ),
            messages=(OutputMessage(text=summary, stream=OutputStream.STDERR, level=OutputLevel.ERROR),),
            exit_code=ExitCode(1),
            errors=tuple(
                OperationError(
                    code="environment_expose_conflict",
                    message=f"{path} already exists and does not belong to {venv.name}",
                    environment=venv.name,
                )
                for path in collisions
            ),
            succeeded=len(collisions) < attempted,
        )
    prefix: Final[str] = "already " if _exposed_resources(venv, local_bin_dir, local_man_dir) == linked_before else ""
    return _success(("expose",), venv.name, _ExposureStatus.EXPOSED, f"{venv.name}: {prefix}exposed")


def _exposed_resources(venv: Venv, local_bin_dir: Path, local_man_dir: Path) -> set[Path]:
    package_infos: Final[tuple[PackageInfo, ...]] = tuple(venv.package_metadata.values())
    resource_paths = get_venv_resource_paths("app", venv.bin_path, local_bin_dir, package_infos)
    for man_section in MAN_SECTIONS:
        resource_paths |= get_venv_resource_paths(
            "man",
            venv.man_path / man_section,
            local_man_dir / man_section,
            package_infos,
        )
    for completion_section in COMPLETION_SECTIONS:
        resource_paths |= get_venv_resource_paths(
            "completion",
            venv.man_path.parent / completion_section,
            CTX.completion_dir / completion_section,
            package_infos,
        )
    return resource_paths


def _disable_exposure(venv: Venv, local_bin_dir: Path, local_man_dir: Path) -> OperationResult[ExposureData]:
    venv.pipx_metadata.exposure_enabled = False
    venv.pipx_metadata.write(raise_on_error=True)
    try:
        for resource_path in drop_links_taken_over(_exposed_resources(venv, local_bin_dir, local_man_dir), venv.root):
            safe_unlink(resource_path)
    except OSError:
        venv.pipx_metadata.exposure_enabled = True
        venv.pipx_metadata.write(raise_on_error=False)
        raise
    return _success(("unexpose",), venv.name, _ExposureStatus.UNEXPOSED, f"{venv.name}: unexposed")


def unexpose(
    venv_dir: Path, local_bin_dir: Path, local_man_dir: Path, *, verbose: bool
) -> OperationResult[ExposureData]:
    """Remove the exposed apps and man pages of an environment.

    :param venv_dir: the directory of the environment.
    :param local_bin_dir: the directory the apps are exposed in.
    :param local_man_dir: the directory the man pages are exposed in.
    :param verbose: show the progress of the removal.
    :returns: the result with the exposure of each environment.
    """
    return _set_exposure(venv_dir, local_bin_dir, local_man_dir, verbose=verbose, enabled=False)


__all__ = [
    "ExposureData",
    "expose",
    "unexpose",
]
