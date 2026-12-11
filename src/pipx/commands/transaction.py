from __future__ import annotations

__lazy_modules__ = [
    "pathlib",
    "pipx.fanout",
    "pipx.paths",
    "pipx.pipx_metadata_file",
    "pipx.trash",
    "pipx.util",
    "pipx.venv",
    "shutil",
    "tempfile",
    "uuid",
]

import errno
import stat
import sys
from contextlib import contextmanager, suppress
from contextvars import ContextVar, Token
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory, mkdtemp
from time import sleep
from typing import TYPE_CHECKING, Final
from uuid import uuid4

from pipx.fanout import finished_on_interrupt, uninterrupted
from pipx.paths import CTX
from pipx.pipx_metadata_file import LEGACY_UNFINISHED_MARKER, PipxMetadata
from pipx.trash import rmdir
from pipx.util import PipxError, mkdir_managed, owner_only_file_lock
from pipx.venv import RESTORE_STAGE_PREFIX, VenvContainer

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from filelock import BaseFileLock

_UNFINISHED_MARKER: Final[str] = "pipx_unfinished_v2"
_IN_USE_LOCK: Final[str] = "pipx_in_use.lock"
_BACKUP_SUFFIX: Final[str] = "-pipx-backup"
#: Suffix of the backup directory that holds an environment while it is rebuilt.
REINSTALL_BACKUP_SUFFIX: Final[str] = "-pipx-reinstall"
#: Complete backup of a reinstall that has not confirmed its replacement.
REINSTALL_RECOVERY_SUFFIX: Final[str] = "-pipx-recovery"
# filelock releases a lock it garbage collects, so the locks on copies the running pipx imports from live here
_HELD_COPIES: Final[dict[Path, BaseFileLock]] = {}
_ACTIVE_BACKUPS: Final[ContextVar[frozenset[Path]]] = ContextVar("active_backups", default=frozenset())


@contextmanager
def preserve_venv(
    venv_dir: Path, *, enabled: bool, copy_upfront: bool = True, recoverable: bool = False
) -> Generator[VenvBackup]:
    """Back up an environment for the enclosed block so a failed rebuild can restore it.

    Nothing is copied unless the block deletes the environment or pipx runs from it.

    :param venv_dir: the directory of the environment.
    :param enabled: back up the environment; when False the block does nothing extra.
    :param copy_upfront: copy the environment before the block instead of only when it is deleted.
    :param recoverable: retain the original environment for the next command after process termination.
    :yields: the backup while the enclosed block runs.
    """
    backup: Final[VenvBackup] = VenvBackup(venv_dir, enabled=enabled)
    token: Token[frozenset[Path]] | None = None
    if enabled and (recoverable or copy_upfront or runs_from_venv(venv_dir)):
        directory: Final[Path] = backup.copy()
        if recoverable:
            _hold_backup(directory)
            token = _ACTIVE_BACKUPS.set(_ACTIVE_BACKUPS.get() | {directory})
    try:
        yield backup
    except (Exception, KeyboardInterrupt):  # any failure, an interrupt included, rolls the environment back
        backup.restore()
        raise
    else:
        backup.discard()
    finally:
        if token is not None:
            _ACTIVE_BACKUPS.reset(token)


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

    def copy(self) -> Path:
        """Copy the environment into a new backup directory.

        :returns: the complete backup directory.
        :raises PipxError: when the environment cannot be copied.
        """
        backup_dir: Final[Path] = self._new_backup_dir()
        try:
            self._copy_to_backup(backup_dir)
        except OSError as error:
            rmdir(backup_dir)
            msg: Final[str] = f"pipx could not back up environment {self._venv_dir.name}: {error}"
            raise PipxError(msg) from error
        self._backup_dir = backup_dir
        self._holds_imports = runs_from_venv(self._venv_dir) and import_from_copy(backup_dir)
        return backup_dir

    def _new_backup_dir(self) -> Path:
        # the backup lives in the trash, not beside the venv, so a concurrent list or reinstall-all does not enumerate
        # it as a broken environment; when venvs is on another filesystem, moving it there and back copies it
        backup_dir: Final[Path] = Path(
            mkdtemp(prefix=f"{self._venv_dir.name}-", suffix=_BACKUP_SUFFIX, dir=trash_directory())
        )
        backup_dir.rmdir()
        return backup_dir

    def _copy_to_backup(self, backup_dir: Path) -> None:
        if sys.platform == "win32":
            # A private staging directory would give the restored tree restrictive inherited ACLs.
            copytree(self._venv_dir, backup_dir, symlinks=True)
            return
        # The containing directory keeps metadata private while copytree preserves the original permissions.
        with TemporaryDirectory(
            dir=backup_dir.parent,
            prefix=f"{self._venv_dir.name}-",
            suffix=_BACKUP_SUFFIX,
        ) as stage:
            copied: Final[Path] = Path(stage) / "venv"
            copytree(self._venv_dir, copied, symlinks=True)
            mode: Final[int] = stat.S_IMODE(copied.stat().st_mode)
            if mode & stat.S_IWUSR:
                copied.rename(backup_dir)
            else:
                # A cross-directory rename may need write access to update the directory's parent entry.
                copied.chmod(mode | stat.S_IWUSR)
                copied.rename(backup_dir)
                backup_dir.chmod(mode)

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
        if self._backup_dir is not None and not reinstall_publication_path(self._backup_dir).is_file():
            # a signal between the steps would leave the venv deleted and its only copy in the trash
            with uninterrupted():
                restore_backup(self._backup_dir, self._venv_dir, self._venv_dir)

    def commit_publication(self, write_record: Callable[[Path], None]) -> None:
        """Save the resource publication plan before committing an in-place rebuild.

        :param write_record: write the publication record associated with the backup directory.
        """
        if self._backup_dir is not None:
            write_record(self._backup_dir)

    def discard(self) -> None:
        """Delete the backup directory, unless the running pipx still imports from it."""
        # the running pipx keeps importing from its copy, so the trash cleanup of the next pipx run removes it
        if self._backup_dir is not None:
            discard_backup(self._backup_dir, in_use=self._holds_imports)


def import_from_copy(copy_dir: Path) -> bool:
    """Make the running pipx import from a copy of its environment.

    :param copy_dir: the copy of the environment that pipx imports from.
    :returns: whether the imports were moved to the copy.
    """
    if not repoint_imports(Path(sys.prefix), copy_dir):
        return False
    # the running pipx imports from the copy until it exits, long after it releases the venv lock, so it holds a lock
    # of its own that keeps a concurrent trash sweep away; the operating system drops it when the process ends
    (lock := owner_only_file_lock(copy_dir / _IN_USE_LOCK)).acquire()
    _HELD_COPIES[copy_dir] = lock
    return True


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


def trash_directory() -> Path:
    """Return the trash directory, creating it.

    :returns: the directory that holds the backups.
    :raises PipxError: when a file blocks the directory.
    """
    try:
        mkdir_managed(CTX.trash)
    except (FileExistsError, NotADirectoryError) as error:
        msg: Final[str] = f"Cannot create {error.filename}: {error.strerror}; move the file blocking the directory."
        raise PipxError(msg, wrap_message=False) from error
    return CTX.trash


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
        # Park the old tree on its own disk so a failed removal cannot leave half an environment in place.
        with (
            _staging_directory(source.parent, prefix=RESTORE_STAGE_PREFIX) as stage,
            _staging_directory(target.parent, prefix=f"{source.name}-", suffix=_BACKUP_SUFFIX) as backup_stage,
        ):
            published = False
            copied: Final[Path] = backup_stage / "venv"
            try:
                copytree(source, copied, symlinks=True)
                rename_once_released(copied, target)
                published = True
                _hold_backup(target)
                rename_once_released(source, stage / "venv")
            except OSError:
                if published:
                    discard_backup(target)
                raise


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


@contextmanager
def _staging_directory(parent: Path, *, prefix: str, suffix: str = "") -> Generator[Path]:
    if sys.platform == "win32":
        # Files copied for a restore must inherit the enclosing directory's Windows ACL.
        stage = parent / f"{prefix}{uuid4().hex[:8]}{suffix}"
        stage.mkdir()
    else:
        stage = Path(mkdtemp(prefix=prefix, suffix=suffix, dir=parent))
    try:
        yield stage
    finally:
        rmdir(stage, safe_rm=False)


def reinstall_publication_path(backup_dir: Path) -> Path:
    """Return the record for finishing resource publication after a rebuild commits.

    :param backup_dir: the complete backup for the reinstall.
    :returns: the publication record for the backup.
    """
    if backup_dir.name.endswith(_BACKUP_SUFFIX):
        return backup_dir.with_name(f"{backup_dir.name.removesuffix(_BACKUP_SUFFIX)}.pipx-publish")
    return backup_dir / ".pipx-reinstall-publication.json"


def restore_backup(backup_dir: Path, venv_dir: Path, restore_dir: Path) -> None:
    """Put a backup in place of an environment, copying it when the environment is on another filesystem.

    :param backup_dir: the backup of the environment.
    :param venv_dir: the environment the backup replaces.
    :param restore_dir: the path the backup is restored to.
    :raises PipxError: when restoration fails and the backup needs manual recovery.
    """
    try:
        # Protect the complete backup before removing any part of the failed rebuild.
        _hold_backup(backup_dir)
        release_copy(backup_dir)
        PipxMetadata(venv_dir, read=False).recover(discard=True)
        rmdir(venv_dir)
        _publish_backup(backup_dir, restore_dir)
    except OSError as error:
        msg: Final[str] = f"Could not restore {restore_dir.name}. Its backup is at {backup_dir}: {error}"
        raise PipxError(msg, wrap_message=False) from error
    repoint_imports(backup_dir, restore_dir)
    discard_backup(backup_dir)


def release_copy(copy_dir: Path) -> None:
    """Release the lock that keeps a copy in use.

    :param copy_dir: the copy of the environment.
    """
    # the copy goes back in place of the venv, which must not carry the lock file
    if (lock := _HELD_COPIES.pop(copy_dir, None)) is not None:
        lock.release()
        (copy_dir / _IN_USE_LOCK).unlink(missing_ok=True)


def _publish_backup(backup_dir: Path, restore_dir: Path) -> None:
    try:
        rename_once_released(backup_dir, restore_dir)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        # Publish the environment only after its entire copy is on the destination filesystem.
        with _staging_directory(restore_dir.parent, prefix=RESTORE_STAGE_PREFIX) as stage:
            copied: Final[Path] = stage / "venv"
            copytree(backup_dir, copied, symlinks=True)
            rename_once_released(copied, restore_dir)


def discard_backup(backup_dir: Path, *, in_use: bool = False) -> None:
    """Let the trash sweep remove a completed backup.

    :param backup_dir: the backup directory.
    :param in_use: whether pipx is still importing from the backup and must postpone removal until it exits.
    """
    if backup_dir.name.endswith(REINSTALL_RECOVERY_SUFFIX) and backup_dir.is_dir():
        # A kill during recursive deletion must not make a partial backup eligible for recovery.
        with suppress(FileExistsError):
            _completed_reinstall_marker(backup_dir).touch(exist_ok=False)
    if backup_dir.name.endswith(_BACKUP_SUFFIX):
        # Once publication commits, interruption during cleanup must never revive the rollback marker.
        _restore_marker(backup_dir).unlink(missing_ok=True)
        reinstall_publication_path(backup_dir).unlink(missing_ok=True)
    else:
        with suppress(OSError):
            _restore_marker(backup_dir).unlink(missing_ok=True)
    if not in_use:
        rmdir(backup_dir, safe_rm=not backup_dir.name.endswith(REINSTALL_RECOVERY_SUFFIX))
        if backup_dir.name.endswith(REINSTALL_RECOVERY_SUFFIX) and not backup_dir.is_dir():
            _completed_reinstall_marker(backup_dir).unlink(missing_ok=True)


def _completed_reinstall_marker(backup_dir: Path) -> Path:
    return backup_dir.with_name(f"{backup_dir.name.removesuffix(REINSTALL_RECOVERY_SUFFIX)}.pipx-complete")


def _restore_marker(backup_dir: Path) -> Path:
    # Use the same number of bytes as the existing name so long environment names still work.
    name, _, kind = backup_dir.name.rpartition("-pipx-")
    return backup_dir.with_name(f"{name}.pipx-{kind}")


def runs_from_venv(venv_dir: Path) -> bool:
    """Return whether pipx runs from the given environment.

    :param venv_dir: the directory of the environment.
    :returns: whether the running interpreter belongs to the environment.
    """
    return Path(sys.prefix).resolve() == venv_dir.resolve()


def _hold_backup(backup_dir: Path) -> None:
    with suppress(FileExistsError):
        _restore_marker(backup_dir).touch(exist_ok=False)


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
        existing: Final[bool] = marker.exists()
        marker.touch()
        try:
            yield
        except PipxError:
            if not existing:
                marker.unlink(missing_ok=True)
            raise
        marker.unlink(missing_ok=True)


def is_unfinished(venv_dir: Path) -> bool:
    """Return whether an environment was left unfinished by an interrupted block.

    :param venv_dir: the directory of the environment.
    :returns: whether the environment is marked unfinished.
    """
    return (
        (venv_dir / _UNFINISHED_MARKER).is_file()
        or (venv_dir / LEGACY_UNFINISHED_MARKER).is_file()
        or find_reinstall_backup(venv_dir) is not None
    )


def find_reinstall_backup(venv_dir: Path) -> tuple[Path, Path] | None:
    """Find a complete backup of an interrupted reinstall.

    :param venv_dir: the path of the environment.
    :returns: the original environment path and its backup, or None.
    :raises PipxError: when more than one pending backup matches the environment.
    """
    from packaging.utils import canonicalize_name  # ruff:ignore[import-outside-top-level]  # keep startup lazy

    expected: Final[str] = canonicalize_name(venv_dir.name)
    matches: Final[list[tuple[Path, Path]]] = [
        (original, backup)
        for original, backup in _pending_reinstall_backups()
        if canonicalize_name(original.name) == expected
    ]
    if len(matches) > 1:
        msg: Final[str] = f"Found multiple reinstall backups for {venv_dir.name} in {CTX.trash}."
        raise PipxError(msg)
    return next(iter(matches), None)


def _pending_reinstall_backups() -> Generator[tuple[Path, Path]]:
    if CTX.trash.is_symlink() or not CTX.trash.is_dir():
        return
    for entry in CTX.trash.iterdir():
        if (
            entry in _ACTIVE_BACKUPS.get()
            or not entry.name.endswith((REINSTALL_RECOVERY_SUFFIX, _BACKUP_SUFFIX))
            or entry.is_symlink()
            or not entry.is_dir()
        ):
            continue
        if entry.name.endswith(REINSTALL_RECOVERY_SUFFIX) and not _completed_reinstall_marker(entry).is_file():
            stem = entry.name.removesuffix(REINSTALL_RECOVERY_SUFFIX)
        elif entry.name.endswith(_BACKUP_SUFFIX) and (
            _restore_marker(entry).is_file() or reinstall_publication_path(entry).is_file()
        ):
            stem = entry.name.removesuffix(_BACKUP_SUFFIX)
        else:
            continue
        original: Final[str] = stem.rpartition("-")[0]
        if original not in {"", ".", ".."}:
            yield CTX.venvs / original, entry


def missing_reinstall_venvs() -> set[Path]:
    """Find reinstall backups whose replacement never reached venv creation.

    :returns: the paths of the missing environments.
    """
    from packaging.utils import canonicalize_name  # ruff:ignore[import-outside-top-level]  # keep startup lazy

    return {
        original
        for original, _ in _pending_reinstall_backups()
        if not original.exists() and not original.with_name(canonicalize_name(original.name)).exists()
    }


def recover_reinstall(venv_dir: Path, *, enabled: bool = True) -> Path:
    """Restore an interrupted reinstall while the caller holds the environment lock.

    :param venv_dir: the requested environment directory.
    :param enabled: allow recovery; an install already inside a reinstall must leave that transaction alone.
    :returns: the original environment path when a backup was restored, otherwise the requested path.
    :raises PipxError: when the backup cannot be selected or restored safely.
    """
    if not enabled:
        return venv_dir
    if (pending := find_reinstall_backup(venv_dir)) is None:
        PipxMetadata(venv_dir, read=False).recover()
        return venv_dir
    from packaging.utils import canonicalize_name  # ruff:ignore[import-outside-top-level]  # keep startup lazy

    from pipx.package_specifier import (  # ruff:ignore[import-outside-top-level]  # only on recovery
        changeable_advice,
        changeable_by_others,
    )

    original, backup = pending
    if (location := changeable_by_others(backup)) is not None:
        msg: Final[str] = f"Could not restore {original.name}. {changeable_advice(location)}"
        raise PipxError(msg, wrap_message=False)
    if reinstall_publication_path(backup).is_file():
        from pipx.commands.reinstall import resume_reinstall_publication  # ruff:ignore[import-outside-top-level]  # reinstall imports this module

        published: Final[Path] = _published_rebuild_path(original, backup)
        with uninterrupted():
            resume_reinstall_publication(backup, original, published)
            (published / _UNFINISHED_MARKER).unlink(missing_ok=True)
            discard_backup(backup, in_use=_copy_is_held(backup))
        return published
    rebuilt: Final[Path] = original if original.exists() else original.with_name(canonicalize_name(original.name))
    with uninterrupted():
        restore_backup(backup, rebuilt, original)
    return original


def _published_rebuild_path(original: Path, backup: Path) -> Path:
    from packaging.utils import canonicalize_name  # ruff:ignore[import-outside-top-level]  # keep startup lazy

    return original if backup.name.endswith(_BACKUP_SUFFIX) else original.with_name(canonicalize_name(original.name))


def _copy_is_held(entry: Path) -> bool:
    # only a copy some pipx imported from has the lock file, and acquiring a missing one would create it
    return (in_use := entry / _IN_USE_LOCK).is_file() and _is_held(owner_only_file_lock(in_use))


def _is_held(lock: BaseFileLock) -> bool:
    from filelock import Timeout  # ruff:ignore[import-outside-top-level]  # pulls in asyncio, slows startup

    try:
        lock.acquire(timeout=0)
    except (Timeout, OSError):
        return True
    lock.release()
    return False


def reinstall_metadata(venv_dir: Path) -> PipxMetadata:
    """Find the complete metadata used to plan shared resources before recovery.

    :param venv_dir: the requested environment directory.
    :returns: the environment's last complete metadata.
    """
    pending: Final[tuple[Path, Path] | None] = find_reinstall_backup(venv_dir)
    if pending is None:
        return PipxMetadata(venv_dir)
    original, backup = pending
    if reinstall_publication_path(backup).is_file():
        return PipxMetadata(_published_rebuild_path(original, backup))
    metadata: Final[PipxMetadata] = PipxMetadata(original, read=False)
    metadata.read(source_dir=backup)
    return metadata


def empty_trash() -> None:
    """Delete the backups in the trash that nothing is using."""
    # rmdir refuses a symlinked trash, so handing one to it never empties the link's target
    if CTX.trash.is_symlink() or not CTX.trash.is_dir():
        rmdir(CTX.trash, safe_rm=False)
        return
    for entry in CTX.trash.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            name, separator, kind = entry.name.rpartition(".pipx-")
            kind = {"complete": "recovery", "publish": "backup"}.get(kind, kind)
            if separator and entry.with_name(f"{name}-pipx-{kind}").is_dir():
                continue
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
            for candidate in (_BACKUP_SUFFIX, REINSTALL_BACKUP_SUFFIX, REINSTALL_RECOVERY_SUFFIX)
            if entry.name.endswith(candidate)
        ),
        None,
    )
    if suffix is None:
        return False
    if suffix == REINSTALL_RECOVERY_SUFFIX and not _completed_reinstall_marker(entry).is_file():
        return True
    if suffix == _BACKUP_SUFFIX and reinstall_publication_path(entry).is_file():
        return True
    if _restore_marker(entry).is_file():
        return True
    venv_name: Final[str] = entry.name.removesuffix(suffix).rpartition("-")[0]
    if _is_held(VenvContainer(CTX.venvs).venv_lock(CTX.venvs / venv_name)):
        return True
    return _copy_is_held(entry)


__all__ = [
    "REINSTALL_BACKUP_SUFFIX",
    "REINSTALL_RECOVERY_SUFFIX",
    "VenvBackup",
    "discard_backup",
    "empty_trash",
    "find_reinstall_backup",
    "import_from_copy",
    "is_unfinished",
    "marked_unfinished",
    "missing_reinstall_venvs",
    "move_dir",
    "preserve_venv",
    "recover_reinstall",
    "reinstall_metadata",
    "reinstall_publication_path",
    "release_copy",
    "rename_once_released",
    "repoint_imports",
    "restore_backup",
    "runs_from_venv",
    "trash_directory",
]
