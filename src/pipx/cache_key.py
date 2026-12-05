from __future__ import annotations

__lazy_modules__ = ["pathlib", "pipx.util", "secrets", "tempfile", "typing"]

import errno
import logging
import os
import secrets
import stat
import sys
import tempfile
from pathlib import Path
from typing import Final

from pipx.util import owner_only_file_lock

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_KEY_BYTES: Final[int] = 32


def read_or_create_secret(secret_path: Path) -> bytes:
    """Read an owner-only key, creating it atomically on first use.

    :param secret_path: where to keep the key.
    :returns: the stored key.
    """
    if (existing := _read_cache_secret(secret_path)) is not None:
        return existing
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    with owner_only_file_lock(secret_path.with_name(f"{secret_path.name}.lock")):
        # Concurrent first installs and repairs must all return the key that remains on disk.
        if (existing := _read_cache_secret(secret_path)) is not None:
            return existing
        secret: Final[bytes] = secrets.token_bytes(_KEY_BYTES)
        descriptor, staged = tempfile.mkstemp(dir=secret_path.parent, prefix=f"{secret_path.name}-")
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(secret)
            Path(staged).replace(secret_path)
        finally:
            Path(staged).unlink(missing_ok=True)
        return secret


def _read_cache_secret(secret_path: Path) -> bytes | None:
    flags: Final[int] = (
        os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor: Final[int] = os.open(secret_path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            return None
        raise
    try:
        status: Final[os.stat_result] = os.fstat(descriptor)
        # Windows uses profile ACLs and reports neither the owner nor POSIX mode bits.
        if not stat.S_ISREG(status.st_mode) or (
            sys.platform != "win32" and (status.st_uid != os.geteuid() or status.st_mode & 0o077)
        ):
            _LOGGER.debug("Replacing unusable key %s", secret_path)
            return None
        secret: Final[bytes] = os.read(descriptor, _KEY_BYTES + 1)
    finally:
        os.close(descriptor)
    return secret if len(secret) == _KEY_BYTES else None


__all__ = [
    "read_or_create_secret",
]
