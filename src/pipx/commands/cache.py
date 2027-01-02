from __future__ import annotations

from pipx.constants import EXIT_CODE_OK, ExitCode

__lazy_modules__ = ["pipx.trash", "pipx.util"]

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from pipx.result import OperationData, OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.trash import rmdir
from pipx.util import owner_only_file_lock

if TYPE_CHECKING:
    from pathlib import Path

    from pipx.venv import VenvContainer


def print_cache_dir(venv_container: VenvContainer) -> OperationResult[CacheData]:
    """Report the directory that holds the cached environments.

    :param venv_container: the container of the cached environments.
    :returns: the result with the directory as its only message.
    """
    directory: Final[str] = str(venv_container)
    return OperationResult(
        command=("cache", "dir"),
        data=CacheData(directory=directory, removed=()),
        messages=(OutputMessage(text=directory),),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class CacheData(OperationData):
    """Result data of the cache commands.

    :ivar directory: the directory of the cache.
    :ivar removed: the names of the cached environments that were removed.
    """

    directory: str
    removed: tuple[str, ...]


def purge_cache(venv_container: VenvContainer) -> OperationResult[CacheData]:
    """Remove idle cached environments, each while holding its lock.

    :param venv_container: the container of the cached environments.
    :returns: the result listing the removed environments and the failures.
    """
    removed: Final[list[str]] = []
    errors: Final[list[OperationError]] = []
    for venv_dir in venv_container.iter_locked_venv_dirs(tuple(venv_container.iter_venv_dirs())):
        if run_cache_in_use(venv_dir):
            message = f"Cannot remove cached environment {venv_dir}: a script is still using it."
        else:
            rmdir(venv_dir)
            if not venv_dir.is_dir():
                removed.append(venv_dir.name)
                continue
            message = f"Failed to remove cached environment {venv_dir}."
        errors.append(OperationError(code="cache_purge_failed", message=message, environment=venv_dir.name))
    noun: Final[str] = "environment" if len(removed) == 1 else "environments"
    return OperationResult(
        command=("cache", "purge"),
        data=CacheData(directory=str(venv_container), removed=tuple(removed)),
        messages=(
            OutputMessage(text=f"Removed {len(removed)} cached {noun}."),
            *(
                OutputMessage(text=error.message, stream=OutputStream.STDERR, level=OutputLevel.ERROR)
                for error in errors
            ),
        ),
        exit_code=ExitCode(1) if errors else EXIT_CODE_OK,
        errors=tuple(errors),
        succeeded=bool(removed),
    )


def run_cache_in_use(venv_dir: Path) -> bool:
    """Check whether a script still runs in a cached environment, removing the lock files of runs that ended.

    :param venv_dir: the directory of the cached environment.
    :returns: whether any run still holds its lock on the environment.
    """
    from filelock import Timeout  # ruff:ignore[import-outside-top-level]  # pulls in asyncio, slows startup

    in_use = False
    for lock_file in venv_dir.parent.glob(f".{venv_dir.name}.run-*.lock"):
        lock = owner_only_file_lock(lock_file)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            in_use = True
            continue
        # The run ended or, on POSIX, replaced its process with the script or uv.
        lock.release()
        lock_file.unlink(missing_ok=True)
    return in_use


__all__ = [
    "CacheData",
    "print_cache_dir",
    "purge_cache",
    "run_cache_in_use",
]
