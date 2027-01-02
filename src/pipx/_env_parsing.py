from __future__ import annotations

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


def compute_trusted_uids(raw: str | None) -> tuple[frozenset[int], bool]:
    if raw is None or not (stripped := raw.strip()):
        return frozenset(), False
    max_uid: Final[int] = 2**32 - 1
    uids: Final[set[int]] = set()
    for entry in stripped.split(","):
        value: Final[str] = entry.strip()
        if not (value.isascii() and value.isdecimal()):
            return frozenset(), True
        digits = value.lstrip("0") or "0"
        if len(digits) > len(str(max_uid)) or (uid := int(digits)) > max_uid:
            return frozenset(), True
        uids.add(uid)
    return frozenset(uids), False


__all__ = [
    "compute_cooldown",
    "compute_fetch_python",
    "compute_max_logs",
    "compute_trusted_uids",
]
