from __future__ import annotations

import os

from pipx.constants import FetchPythonOptions

__lazy_modules__ = ["typing"]

from typing import Final


def compute_fetch_python(missing_raw: str | None, python_raw: str | None) -> tuple[FetchPythonOptions, bool]:
    fetch_missing: Final[bool] = (missing_raw or "").strip().lower() not in {"", "0", "false", "f", "no", "n", "off"}
    raw: Final[str] = (python_raw or "").strip() or (
        FetchPythonOptions.MISSING.value if fetch_missing else FetchPythonOptions.NEVER.value
    )
    try:
        return FetchPythonOptions(raw), False
    except ValueError:
        return FetchPythonOptions.NEVER, True


def compute_cooldown(raw: str | None) -> tuple[int | None, bool]:
    if raw is None or not (stripped := raw.strip()):
        return None, False
    try:
        days: Final[int] = int(stripped)
    except ValueError:
        return None, True
    return (days, False) if days >= 0 else (None, True)


def compute_max_logs(raw: str | None) -> tuple[int, bool]:
    if raw is None or not (stripped := raw.strip()):
        return 10, False
    try:
        logs: Final[int] = int(stripped)
    except ValueError:
        return 10, True
    return (logs, False) if logs >= 0 else (10, True)


def trusted_interpreter_uids() -> frozenset[int]:
    # Return the user IDs from ``PIPX_TRUSTED_UIDS`` whose Python interpreters pipx accepts
    return compute_trusted_uids(os.environ.get("PIPX_TRUSTED_UIDS"))[0]


def compute_trusted_uids(raw: str | None) -> tuple[frozenset[int], bool]:
    # Parse ``PIPX_TRUSTED_UIDS``, a comma-separated list of user IDs whose Python interpreters are trusted
    max_uid: int = 2**32 - 1  # the largest value a POSIX user ID can hold
    if raw is None or not (stripped := raw.strip()):
        return frozenset(), False
    uids: Final[set[int]] = set()
    for entry in stripped.split(","):
        value: Final[str] = entry.strip()
        if not (value.isascii() and value.isdecimal()) or int(value) > max_uid:
            return frozenset(), True
        uids.add(int(value))
    return frozenset(uids), False


__all__ = [
    "compute_cooldown",
    "compute_fetch_python",
    "compute_max_logs",
    "compute_trusted_uids",
    "trusted_interpreter_uids",
]
