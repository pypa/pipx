from __future__ import annotations

__lazy_modules__ = [
    "pathlib",
    "pipx.fanout",
    "pipx.paths",
    "pipx.trash",
    "pipx.util",
    "pipx.venv",
    "shutil",
    "tempfile",
]

import errno
import logging
import sys
from contextlib import contextmanager, suppress
from pathlib import Path
from shutil import copytree
from tempfile import mkdtemp
from time import sleep
from typing import TYPE_CHECKING, Final

from pipx.fanout import finished_on_interrupt, uninterrupted
from pipx.paths import CTX
from pipx.trash import rmdir
from pipx.util import PipxError
from pipx.venv import VenvContainer

if TYPE_CHECKING:
    from collections.abc import Generator

    from filelock import BaseFileLock

_UNFINISHED_MARKER: Final[str] = "pipx_unfinished"
_IN_USE_LOCK: Final[str] = "pipx_in_use.lock"
_BACKUP_SUFFIX: Final[str] = "-pipx-backup"
_UNRESTORED_SUFFIX: Final[str] = "-pipx-unrestored"
#: Suffix of the backup directory that holds an environment while it is rebuilt.
REINSTALL_BACKUP_SUFFIX: Final[str] = "-pipx-reinstall"
# filelock releases a lock it garbage collects, so the locks on copies the running pipx imports from live here
_HELD_COPIES: Final[dict[Path, BaseFileLock]] = {}
_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


@contextmanager
def preserve_venv(venv_dir: Path, *, enabled: bool, copy_upfront: bool = True) -> Generator[VenvBackup]:
    """Back up an environment for the enclosed block so a failed rebuild can restore it.

    Nothing is copied unless the block deletes the environment or pipx runs from it.

    :param venv_dir: the directory of the environment.
    :param enabled: back up the environment; when False the block does nothing extra.
    :param copy_upfront: copy the environment before the block instead of only when it is deleted.
    :yields: nothing, while the enclosed block runs.
    """
    backup: Final[VenvBackup] = VenvBackup(venv_dir, enabled=enabled)
    if enabled and (copy_upfront or runs_from_venv(venv_dir)):
        backup.copy()
    try:
        yield backup
    except (Exception, KeyboardInterrupt):  # any failure, an interrupt included, rolls the environment back
        backup.restore()
        raise
    else:
        backup.discard()


class VenvBackup:
    """Backup of an environment that a rebuild may restore or discard.

    :param venv_dir: the environment to back up.
    :param enabled: whether the backup is made at all.
    """

    def __init__(self, venv_dir: Path, *, enabled: bool) -> None:
        self._venv_dir: Final[Path] = venv_dir
        self._enabled: Final[bool] = enabled
        self._backup_dir: Path | None = None
        self._holds_imports: bool = False

    def copy(self) -> None:
        """Copy the environment into a new backup directory.

        :raises PipxError: when the environment cannot be copied.
        """
        backup_dir: Final[Path] = self._new_backup_dir()
        try:
            copytree(self._venv_dir, backup_dir, symlinks=True)
        except OSError as error:
            rmdir(backup_dir)
            msg: Final[str] = f"pipx could not back up environment {self._venv_dir.name}: {error}"
            raise PipxError(msg) from error
        self._backup_dir = backup_dir
        self._holds_imports = runs_from_venv(self._venv_dir) and import_from_copy(backup_dir)

    def _new_backup_dir(self) -> Path:
        # the backup lives in the trash, not beside the venv, so a concurrent list or reinstall-all does not enumerate
        # it as a broken environment; when venvs is on another filesystem, moving it there and back copies it
        CTX.trash.mkdir(parents=True, exist_ok=True)
        backup_dir: Final[Path] = Path(mkdtemp(prefix=f"{self._venv_dir.name}-", suffix=_BACKUP_SUFFIX, dir=CTX.trash))
        backup_dir.rmdir()
        return backup_dir

    def remove_venv(self) -> None:
        """Remove the environment, moving it to the backup directory when a restore is possible."""
        if self._enabled and self._backup_dir is None:
            # a rename costs the same for any environment size, so rebuilds back up only when they delete
            backup_dir: Final[Path] = self._new_backup_dir()
            # a signal between the rename and recording the backup would leave restore unaware of the moved venv
            with uninterrupted():
                move_dir(self._venv_dir, backup_dir)
                self._backup_dir = backup_dir
        else:
            rmdir(self._venv_dir)

    def restore(self) -> None:
        """Put the backed up environment back in place, replacing the rebuilt one."""
        if self._backup_dir is not None:
            # a signal between the steps would leave the venv deleted and its only copy in the trash
            with uninterrupted():
                restore_backup(self._backup_dir, self._venv_dir, self._venv_dir)
                if self._holds_imports:
                    repoint_imports(self._backup_dir, Path(sys.prefix))

    def discard(self) -> None:
        """Delete the backup directory, unless the running pipx still imports from it."""
        # the running pipx keeps importing from its copy, so the trash cleanup of the next pipx run removes it
        if self._backup_dir is not None and not self._holds_imports:
            rmdir(self._backup_dir)


def import_from_copy(copy_dir: Path) -> bool:
    """Make the running pipx import from a copy of its environment.

    :param copy_dir: the copy of the environment that pipx imports from.
    :returns: whether the imports were moved to the copy.
    """
    if not repoint_imports(Path(sys.prefix), copy_dir):
        return False
    from filelock import FileLock  # ruff:ignore[import-outside-top-level]  # pulls in asyncio, slows startup

    # the running pipx imports from the copy until it exits, long after it releases the venv lock, so it holds a lock
    # of its own that keeps a concurrent trash sweep away; the operating system drops it when the process ends
    (lock := FileLock(copy_dir / _IN_USE_LOCK)).acquire()
    _HELD_COPIES[copy_dir] = lock
    return True


def move_dir(source: Path, target: Path) -> None:
    """Move a directory, copying it when the target is on another filesystem.

    :param source: the directory to move.
    :param target: the new path of the directory.
    :raises OSError: when the directory can be neither renamed nor copied; the source then stays in place.
    """
    try:
        rename_once_released(source, target)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        # venvs may be a mount or a link to another disk than the trash; the source goes only once the copy is whole
        try:
            copytree(source, target, symlinks=True)
        except BaseException:
            rmdir(target)
            raise
        rmdir(source)


def rename_once_released(source: Path, target: Path) -> None:
    """Rename a directory, retrying while Windows keeps it busy.

    :param source: the directory to rename.
    :param target: the new path of the directory.
    :raises OSError: when the rename keeps failing after the retries.
    """
    # Windows refuses to rename a directory while a handle inside it is open, and a concurrent rebuild of another venv
    # briefly opens this one's scripts directory while it matches the launcher copies in the bin directory to venvs
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8):
        try:
            source.rename(target)
        except PermissionError:
            sleep(delay)
        else:
            return
    source.rename(target)


def restore_backup(backup_dir: Path, venv_dir: Path, restore_dir: Path) -> None:
    """Put a backup in place of an environment, copying it when the environment is on another filesystem.

    :param backup_dir: the backup of the environment.
    :param venv_dir: the environment the backup replaces.
    :param restore_dir: the path the backup is restored to.
    :raises OSError: when the backup cannot be copied; it then stays in the trash until the environment is back.
    """
    release_copy(backup_dir)
    rmdir(venv_dir)
    try:
        backup_dir.rename(restore_dir)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    else:
        return
    # venvs may be a mount or a link to another disk than the trash; the trash sweep keeps an unrestored backup for as
    # long as its environment is missing, so a failed copy loses nothing
    unrestored: Final[Path] = Path(mkdtemp(prefix=f"{restore_dir.name}-", suffix=_UNRESTORED_SUFFIX, dir=CTX.trash))
    unrestored.rmdir()
    backup_dir.rename(unrestored)
    try:
        copytree(unrestored, restore_dir, symlinks=True)
    except BaseException:
        rmdir(restore_dir)
        _LOGGER.warning("Could not restore %s; its backup is kept at %s", restore_dir.name, unrestored)
        raise
    rmdir(unrestored)


def release_copy(copy_dir: Path) -> None:
    """Release the lock that keeps a copy in use.

    :param copy_dir: the copy of the environment.
    """
    # the copy goes back in place of the venv, which must not carry the lock file
    if (lock := _HELD_COPIES.pop(copy_dir, None)) is not None:
        lock.release()
        (copy_dir / _IN_USE_LOCK).unlink(missing_ok=True)


def repoint_imports(source: Path, target: Path) -> bool:
    """Point the module search paths of the running process from one directory to another.

    :param source: the directory the imports come from.
    :param target: the directory the imports move to.
    :returns: whether any import path changed.
    """
    # pipx changing the venv it runs from puts another version in its place; later imports (lazy ones and those inside
    # functions) must load the old code from its copy, or old and new modules mix; sys.path finds top-level modules and
    # each package's __path__ its submodules
    moved: Final[list[str]] = [_moved(entry, source, target) for entry in sys.path]
    changed: Final[bool] = moved != sys.path
    sys.path[:] = moved
    for module in tuple(sys.modules.values()):
        if isinstance(search_path := getattr(module, "__path__", None), list):
            search_path[:] = [_moved(entry, source, target) for entry in search_path]
    return changed


def _moved(entry: str, source: Path, target: Path) -> str:
    return str(target / path.relative_to(source)) if (path := Path(entry)).is_relative_to(source) else entry


def runs_from_venv(venv_dir: Path) -> bool:
    """Return whether pipx runs from the given environment.

    :param venv_dir: the directory of the environment.
    :returns: whether the running interpreter belongs to the environment.
    """
    return Path(sys.prefix).resolve() == venv_dir.resolve()


@contextmanager
def marked_unfinished(venv_dir: Path) -> Generator[None]:
    """Mark an environment as unfinished for the enclosed block.

    The mark stays when the block is interrupted or crashes, so the next upgrade or reinstall rebuilds the environment.
    A PipxError clears it.

    :param venv_dir: the directory of the environment.
    :yields: nothing, while the enclosed block runs.
    """
    # an interrupt, a crash or a kill leaves the mark behind, which tells the next upgrade or reinstall to rebuild the
    # environment; an error pipx reports clears it
    with finished_on_interrupt():
        marker: Final[Path] = venv_dir / _UNFINISHED_MARKER
        marker.touch()
        try:
            yield
        except PipxError:
            marker.unlink()
            raise
        marker.unlink()


def is_unfinished(venv_dir: Path) -> bool:
    """Return whether an environment was left unfinished by an interrupted block.

    :param venv_dir: the directory of the environment.
    :returns: whether the environment is marked unfinished.
    """
    return (venv_dir / _UNFINISHED_MARKER).is_file()


def empty_trash() -> None:
    """Delete the backups in the trash that nothing is using."""
    # rmdir refuses a symlinked trash, so handing one to it never empties the link's target
    if CTX.trash.is_symlink() or not CTX.trash.is_dir():
        rmdir(CTX.trash, safe_rm=False)
        return
    for entry in CTX.trash.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            with suppress(OSError):
                entry.unlink()
        elif not _is_backup_in_use(entry):
            rmdir(entry, safe_rm=False)


def _is_backup_in_use(entry: Path) -> bool:
    # a command keeps its environment's lock for as long as it may restore that environment from its backup, and a
    # pipx that changed its own environment keeps the copy's lock for as long as it imports from it
    suffix: Final[str | None] = next(
        (
            candidate
            for candidate in (_BACKUP_SUFFIX, REINSTALL_BACKUP_SUFFIX, _UNRESTORED_SUFFIX)
            if entry.name.endswith(candidate)
        ),
        None,
    )
    if suffix is None:
        return False
    from filelock import FileLock  # ruff:ignore[import-outside-top-level]  # pulls in asyncio, slows startup

    venv_name: Final[str] = entry.name.removesuffix(suffix).rpartition("-")[0]
    if suffix == _UNRESTORED_SUFFIX and not (CTX.venvs / venv_name).exists():
        return True
    if _is_held(VenvContainer(CTX.venvs).venv_lock(CTX.venvs / venv_name)):
        return True
    # only a copy some pipx imported from has the lock file, and acquiring a missing one would create it
    return (in_use := entry / _IN_USE_LOCK).is_file() and _is_held(FileLock(in_use))


def _is_held(lock: BaseFileLock) -> bool:
    from filelock import Timeout  # ruff:ignore[import-outside-top-level]  # pulls in asyncio, slows startup

    try:
        lock.acquire(timeout=0)
    except (Timeout, OSError):
        return True
    lock.release()
    return False


__all__ = [
    "REINSTALL_BACKUP_SUFFIX",
    "VenvBackup",
    "empty_trash",
    "import_from_copy",
    "is_unfinished",
    "marked_unfinished",
    "move_dir",
    "preserve_venv",
    "release_copy",
    "rename_once_released",
    "repoint_imports",
    "restore_backup",
    "runs_from_venv",
]
