from __future__ import annotations

from pipx.constants import MINIMUM_PYTHON_VERSION, FetchPythonOptions

__lazy_modules__ = [
    "packaging.specifiers",
    "packaging.version",
    "pathlib",
    "pipx.interpreter",
    "pipx.subprocess_runner",
]

import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from pipx.interpreter import InterpreterResolutionError, absolute_python_path, find_python_interpreter
from pipx.subprocess_runner import run_subprocess
from pipx.util import PipxError, which_on_path

if TYPE_CHECKING:
    from collections.abc import Iterator
    from subprocess import CompletedProcess

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_REJECTED_CONSTRAINT: Final[re.Pattern[str]] = re.compile(
    r"""
    # a requirement the interpreter does not meet, worded as pip words it
    requires\ a\ different\ Python:\s*\S+\s*not\ in\ '(?P<pip>[^']*)'
    # a single range the interpreter does not meet, worded as uv words it
    | current\s+Python\s+version\s+\(\S+\)\s+does\s+not\s+satisfy\s+Python(?P<uv>\S+?),?(?=\s|$)
    # a list of ranges the interpreter does not meet, one range per line, worded as uv words it
    | current\s+Python\s+version\s+\(\S+\)\s+does\s+not\s+satisfy\s+all\s+of:\n
      (?P<uv_union>(?:[ \t]*Python\S+[ \t]*\n?)+)
    """,
    re.VERBOSE,
)
_UV_CONSTRAINT: Final[re.Pattern[str]] = re.compile(r"Python(\S+)")


class IncompatiblePythonError(PipxError):
    """A package whose Python requirement does not match the interpreter.

    :param constraint: the Python requirement the package declares.
    """

    def __init__(self, constraint: SpecifierSet) -> None:
        self.constraint: Final[SpecifierSet] = constraint
        super().__init__(f"This package needs a Python matching {str(constraint)!r}.")


def rejected_constraint(backend_output: str) -> SpecifierSet | None:
    """Return the Python requirement that an installer rejected, from its output.

    :param backend_output: the output of pip or uv.
    :returns: the rejected requirement, or None when the output names none.
    """
    # pip and uv print these and install nothing; uv only checks lower bounds, so the metadata check covers the rest
    match: Final[re.Match[str] | None] = _REJECTED_CONSTRAINT.search(backend_output)
    if match is None:
        return None
    if match["uv_union"] is None:
        return _parse(match["pip"] or match["uv"])
    # uv splits a constraint with an exclusion, such as >=3.12,!=3.15.*, into ranges any of which will do; a set of
    # specifiers cannot express that union, so pipx takes the range that holds the newest Python it would pick anyway
    ranges: Final[list[SpecifierSet]] = [
        constraint for text in _UV_CONSTRAINT.findall(match["uv_union"]) if (constraint := _parse(text)) is not None
    ]
    return next(
        (constraint for minor in _candidate_versions() for constraint in ranges if _minor_overlaps(constraint, minor)),
        next(iter(ranges), None),
    )


def _parse(requires_python: str) -> SpecifierSet | None:
    try:
        return SpecifierSet(requires_python)
    except InvalidSpecifier:
        _LOGGER.info("Cannot read the Python constraint %r", requires_python)
        return None


def _candidate_versions() -> Iterator[str]:
    # the newest release pipx looks for when a package rules out the default interpreter
    newest_python_minor: int = 15
    return (f"3.{minor}" for minor in range(newest_python_minor, int(MINIMUM_PYTHON_VERSION.split(".")[1]) - 1, -1))


def _minor_overlaps(constraint: SpecifierSet, minor: str) -> bool:
    # no CPython minor has reached 40 patch releases, so the scan misses none
    return any(constraint.contains(f"{minor}.{patch}", prereleases=True) for patch in range(40))


def unsatisfied_by_interpreter(requires_python: str | None, interpreter: str) -> SpecifierSet | None:
    """Return the Python requirement that an interpreter does not satisfy.

    :param requires_python: the requirement of the package, or None when it declares none.
    :param interpreter: the interpreter to check.
    :returns: the unmet requirement, or None when the interpreter satisfies it or its version is unknown.
    """
    # an interpreter whose version pipx cannot read passes
    if (version := _interpreter_version(interpreter)) is None:
        return None
    return unsatisfied_constraint(requires_python, version)


def _interpreter_version(interpreter: str) -> str | None:
    if Path(interpreter).name == interpreter:
        if (executable := which_on_path(interpreter)) is None:
            return None
        interpreter = executable
    # Python flags cannot isolate a version manager's launcher from project configuration.
    try:
        process: Final[CompletedProcess[str]] = run_subprocess(
            [
                absolute_python_path(interpreter),
                "-I",
                "-S",
                "-c",
                "import sys; print('.'.join(str(part) for part in sys.version_info[:3]))",
            ],
            capture_stderr=False,
            log_stdout=False,
            run_dir=Path(sys.executable).anchor,
        )
    except OSError:
        # An explicit path that is missing or not executable is not a version pipx can read.
        return None
    if process.returncode != 0:
        return None
    version = process.stdout.strip()
    try:
        Version(version)
    except InvalidVersion:
        # A launcher or shim may print warnings alongside the version.
        return None
    return version


def unsatisfied_constraint(requires_python: str | None, python_version: str) -> SpecifierSet | None:
    """Return the Python requirement that a version does not satisfy.

    :param requires_python: the requirement of the package, or None when it declares none.
    :param python_version: the version to check.
    :returns: the unmet requirement, or None when the version satisfies it.
    """
    if not requires_python or (constraint := _parse(requires_python)) is None:
        return None
    try:
        Version(python_version)
    except InvalidVersion:
        return None
    return None if constraint.contains(python_version, prereleases=True) else constraint


def interpreter_for(constraint: SpecifierSet, fetch_python: FetchPythonOptions) -> str:
    """Return the path of an interpreter that satisfies a Python requirement, installing one when allowed.

    :param constraint: the Python requirement to satisfy.
    :param fetch_python: when to download a standalone Python that satisfies it.
    :returns: the path of the interpreter.
    :raises PipxError: when no supported Python satisfies the requirement, or none is installed and downloads are off.
    """
    overlapping: Final[list[str]] = [minor for minor in _candidate_versions() if _minor_overlaps(constraint, minor)]
    if not overlapping:
        msg = f"No Python that pipx supports satisfies {str(constraint)!r}."
        raise PipxError(msg)

    for minor in overlapping:
        if (interpreter := _matching_interpreter(minor, constraint, FetchPythonOptions.NEVER)) is not None:
            return interpreter

    if fetch_python is FetchPythonOptions.NEVER:
        msg = (
            f"This package needs a Python matching {str(constraint)!r} and none of the interpreters on this "
            f"system does. Install one of {', '.join(overlapping)}, name it with --python, or pass "
            f"--fetch-python=missing to let pipx download it."
        )
        raise PipxError(msg)
    for minor in overlapping:
        if (interpreter := _matching_interpreter(minor, constraint, FetchPythonOptions.MISSING)) is not None:
            return interpreter
    msg = f"pipx could not obtain a Python matching {str(constraint)!r}."
    raise PipxError(msg)


def _matching_interpreter(minor: str, constraint: SpecifierSet, fetch_python: FetchPythonOptions) -> str | None:
    try:
        interpreter: Final[str] = absolute_python_path(find_python_interpreter(minor, fetch_python))
    except (InterpreterResolutionError, PipxError):
        return None
    # the resolved interpreter is some patch release of the minor, so pipx checks the constraint against its own version
    if (version := _interpreter_version(interpreter)) is not None and constraint.contains(version, prereleases=True):
        _LOGGER.info("Python %s satisfies %s", version, constraint)
        return interpreter
    return None


__all__ = [
    "IncompatiblePythonError",
    "interpreter_for",
    "rejected_constraint",
    "unsatisfied_by_interpreter",
    "unsatisfied_constraint",
]
