from __future__ import annotations

__lazy_modules__ = ["pathlib", "pipx.paths", "random", "shutil", "string"]

import logging
import random
import shutil
import string
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final

from pipx.paths import CTX

if TYPE_CHECKING:
    from collections.abc import Generator

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def rmdir_via_trash(path: Path) -> None:
    """Remove a directory by moving it to the trash; when the move is not possible, leave it whole.

    :param path: the directory to remove.
    """
    # a removal killed halfway leaves the directory whole or gone from its parent, never partly deleted in place
    try:
        path.rename(trash := _get_trash_file(path))
    except PermissionError as error:
        # Windows holds a handle on a running file, which blocks both the move and a complete deletion, so
        # deleting in place would leave the environment torn down halfway; leave it whole for the caller to report
        _LOGGER.warning("Failed to move %s to the trash; remove it by hand (%s).", path, error)
    except OSError:
        # the move failed for another reason, such as a cross-device link, where deleting in place is safe
        rmdir(path)
    else:
        rmdir(trash)


def _get_trash_file(path: Path) -> Path:
    CTX.trash.mkdir(mode=0o755, exist_ok=True)
    prefix: Final[str] = "".join(random.choices(string.ascii_lowercase, k=8))  # ruff:ignore[suspicious-non-cryptographic-random-usage]  # temp filename, not security-sensitive
    return CTX.trash / f"{prefix}.{path.name}"


def rmdir(path: Path, *, safe_rm: bool = True) -> None:
    """Remove a directory and its contents.

    :param path: the directory to remove, nothing happens when it is not a directory.
    :param safe_rm: move the directory to the trash when it cannot be deleted, instead of only warning.
    """
    if not path.is_dir():
        return

    _LOGGER.info("removing directory %s", path)
    # Windows refuses to delete a running file but lets it be renamed, so pipx moves a directory that survives to the
    # trash for a later run to delete; ignoring errors keeps a locked file from making cleanup fatal
    shutil.rmtree(path, ignore_errors=True)

    if path.is_dir():
        if safe_rm:
            _LOGGER.warning("Failed to delete %s. Will move it to a temp folder to delete later.", path)

            try:
                path.rename(_get_trash_file(path))
            except OSError as error:
                _LOGGER.warning("Failed to move %s to the trash; remove it by hand (%s).", path, error)
        else:
            _LOGGER.warning("Failed to delete %s. You may need to delete it manually.", path)


def safe_unlink(file: Path) -> None:
    """Remove a file or a link, moving it to the trash when Windows keeps it open.

    :param file: the file or link to remove, nothing happens when it does not exist.
    """
    if not file.is_symlink() and not file.is_file():
        return
    try:
        file.unlink()
    except PermissionError:
        # Windows lets a running file be renamed but not deleted
        file.rename(_get_trash_file(file))


@contextmanager
def running_launcher_moved_aside(scripts_dir: Path) -> Generator[None]:
    """Move a running launcher out of the way for the enclosed block, and restore it after.

    :param scripts_dir: the directory of the scripts that the block rewrites.
    :yields: nothing, while the enclosed block runs.
    """
    # Windows lets a running file be renamed but not deleted, so the launcher this pipx started from waits in the trash
    # while an installer that deletes files in place rewrites the scripts directory
    # the Windows launcher passes its own path, without the .exe suffix, to Python as the script name
    launcher: Final[Path | None] = next(
        (
            candidate.resolve()
            for candidate in (Path(sys.argv[0]), Path(f"{sys.argv[0]}.exe"))
            if candidate.is_file() and candidate.resolve().parent == scripts_dir.resolve()
        ),
        None,
    )
    if launcher is None:
        yield
        return
    aside: Final[Path] = _get_trash_file(launcher)
    try:
        launcher.rename(aside)
    except OSError as error:
        _LOGGER.debug("could not move the running launcher %s aside: %s", launcher, error)
        yield
        return
    try:
        yield
    finally:
        # the installer had nothing to replace, or failed before writing the new launcher
        if not launcher.exists():
            aside.rename(launcher)


__all__ = [
    "rmdir",
    "rmdir_via_trash",
    "running_launcher_moved_aside",
    "safe_unlink",
]
