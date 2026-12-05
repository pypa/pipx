from __future__ import annotations

from pipx.constants import WINDOWS
from pipx.emojis import HAZARD

__lazy_modules__ = ["filecmp", "hashlib", "json", "pathlib", "pipx.paths", "pipx.trash", "pipx.util", "tempfile"]

import json
import logging
import os
import stat
from contextlib import contextmanager
from filecmp import cmp
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import TYPE_CHECKING, Final

from pipx.paths import CTX
from pipx.trash import safe_unlink
from pipx.util import owner_only_file_lock

if TYPE_CHECKING:
    from collections.abc import Generator

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def copy_source(destination: Path) -> Path | None:
    """Return the source recorded when pipx published the current copy.

    :param destination: the exposed path.
    :returns: the source path, or None if the file no longer matches a record.
    """
    if not _receipt_dir().is_dir():
        return None
    return _recorded_source(destination)


def _receipt_dir() -> Path:
    return CTX.home / ".exposed-copies"


def _recorded_source(destination: Path) -> Path | None:
    try:
        if (identity := _file_identity(destination)) is None:
            return None
        if WINDOWS:
            # Use the casing on disk so both Windows path aliases and distinct case-sensitive entries work.
            destination = Path(os.path.realpath(destination, strict=True))
        entries = json.loads(_record_path(destination).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(entries, dict):
        return None
    source = entries.get(identity)
    return path if isinstance(source, str) and (path := Path(source)).is_absolute() else None


def _file_identity(path: Path) -> str | None:
    info: Final[os.stat_result] = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        return None
    # Windows derives executable bits from the name, which changes when the staged copy is renamed.
    mode: Final[int] = info.st_mode & 0o666 if WINDOWS else info.st_mode
    return f"{info.st_dev}:{info.st_ino}:{mode}:{info.st_size}:{info.st_mtime_ns}"


def _record_path(destination: Path) -> Path:
    absolute: Final[Path] = destination.parent.resolve() / destination.name
    key: Final[str] = sha256(os.fsencode(absolute)).hexdigest()
    return _receipt_dir() / f"{key}.json"


def publish_copy(source: Path, real_source: Path, destination: Path, *, replace: bool) -> bool:
    """Publish a copy and record where it came from.

    :param source: the file in the environment, before resolving its final component.
    :param real_source: the file to copy.
    :param destination: the path to expose.
    :param replace: whether to replace a file whose source differs.
    :returns: whether the copy was published.
    """
    source = source.parent.resolve() / source.name
    record: Final[Path] = _record_path(destination)
    record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with owner_only_file_lock(record.parent / "publish.lock"):
        previous: Final[Path | None] = _recorded_source(destination)
        occupied: Final[bool] = destination.exists() or destination.is_symlink()
        if occupied:
            if previous is not None and str(previous) == str(source):
                if cmp(destination, real_source, shallow=False):
                    return True
            elif previous is None or not _same_windows_source(previous, source):
                if not replace or (destination.is_dir() and not destination.is_symlink()):
                    return False
                _LOGGER.warning("%s  Overwriting file %s with %s", HAZARD, destination, source)
        with _staged_copy(real_source, destination) as staged:
            _save_record(record, staged, source, destination, previous)
            if WINDOWS and occupied:
                safe_unlink(destination)
            staged.replace(destination)
    return True


def _same_windows_source(previous: Path, source: Path) -> bool:
    if not WINDOWS:
        return False
    try:
        return (
            not previous.is_symlink()
            and not source.is_symlink()
            and os.path.realpath(previous, strict=True) == os.path.realpath(source, strict=True)
        )
    except OSError:
        return False


@contextmanager
def _staged_copy(source: Path, destination: Path) -> Generator[Path]:
    from shutil import copy  # ruff:ignore[import-outside-top-level]  # copy exposure only

    if WINDOWS:
        # A private staging directory would give the exposed file its inherited ACL.
        with NamedTemporaryFile(dir=destination.parent, prefix=".pipx-expose-", delete=False) as temporary:
            staged: Final[Path] = Path(temporary.name)
        try:
            copy(source, staged)
            yield staged
        finally:
            safe_unlink(staged)
    else:
        with TemporaryDirectory(dir=destination.parent, prefix=".pipx-expose-") as directory:
            copied: Final[Path] = Path(directory) / destination.name
            copy(source, copied)
            # A copy made by root must not inherit a package file's set-user-ID or set-group-ID mode.
            copied.chmod(copied.stat().st_mode & 0o777)
            yield copied


def _save_record(record: Path, staged: Path, source: Path, destination: Path, previous: Path | None) -> None:
    # Keep the previous receipt until the rename so interruption leaves either copy recognisable.
    entries: Final[dict[str, str]] = {}
    if previous is not None and (old := _file_identity(destination)) is not None:
        entries[old] = str(previous)
    if (new := _file_identity(staged)) is None:
        raise FileNotFoundError(staged)
    entries[new] = str(source)
    with TemporaryDirectory(dir=record.parent) as directory:
        receipt: Final[Path] = Path(directory) / record.name
        receipt.write_text(json.dumps(entries), encoding="utf-8")
        receipt.chmod(0o600)
        receipt.replace(record)


__all__ = [
    "copy_source",
    "publish_copy",
]
