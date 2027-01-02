from __future__ import annotations

from pipx.constants import ExitCode

__lazy_modules__ = [
    "pipx.commands.common",
    "pipx.commands.reinstall",
    "pipx.commands.transaction",
    "pipx.pipx_metadata_file",
    "pipx.subprocess_runner",
    "pipx.util",
    "pipx.venv",
]

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from pipx.commands.common import unavailable_shared_resources
from pipx.commands.reinstall import reinstall
from pipx.commands.transaction import recover_reinstall
from pipx.pipx_metadata_file import PipxMetadata
from pipx.result import OperationData, OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.subprocess_runner import run_subprocess
from pipx.util import PipxError, get_venv_paths
from pipx.venv import require_trusted_venv_python

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path
    from subprocess import CompletedProcess

    from filelock import BaseFileLock

    from pipx.options import ReinstallOptions
    from pipx.venv import VenvContainer


def health(venv_container: VenvContainer, venv_dirs: Iterable[Path]) -> OperationResult[HealthData]:
    """Check the health of the given environments.

    :param venv_container: the container of the environments.
    :param venv_dirs: the directories of the environments to check.
    :returns: the result, which fails when an environment is unhealthy.
    """
    environments: Final[list[_EnvironmentHealth]] = []
    messages: Final[list[OutputMessage]] = []
    for venv_dir in venv_dirs:
        with venv_container.locked_venv_dir(venv_dir, allow_permission_error=True):
            environment: Final[_EnvironmentHealth] = _check_health(venv_dir)
        environments.append(environment)
        if environment.status is _HealthStatus.HEALTHY:
            messages.append(OutputMessage(text=f"{environment.environment}: healthy"))
            continue
        location: Final[str] = f" at {environment.interpreter}" if environment.interpreter else ""
        messages.append(OutputMessage(text=f"{environment.environment}: {environment.error}{location}"))
    if not messages:
        messages.append(OutputMessage(text="pipx manages no packages."))
    errors: Final[tuple[OperationError, ...]] = tuple(
        OperationError(code="environment_unhealthy", message=environment.error, environment=environment.environment)
        for environment in environments
        if environment.error is not None
    )
    return OperationResult(
        command=("health",),
        data=HealthData(environments=tuple(environments)),
        messages=tuple(messages),
        exit_code=ExitCode(1 if errors else 0),
        errors=errors,
        succeeded=any(environment.status is _HealthStatus.HEALTHY for environment in environments),
    )


def _check_health(venv_dir: Path) -> _EnvironmentHealth:
    if not venv_dir.is_dir():
        return _EnvironmentHealth(
            environment=venv_dir.name,
            interpreter="",
            status=_HealthStatus.MISSING,
            error="pipx does not manage this environment",
        )

    _, interpreter, _ = get_venv_paths(venv_dir)
    if not interpreter.is_file():
        return _EnvironmentHealth(
            environment=venv_dir.name,
            interpreter=str(interpreter),
            status=_HealthStatus.BROKEN,
            error="interpreter is missing",
        )
    try:
        require_trusted_venv_python(interpreter, venv_dir.name)
        process: Final[CompletedProcess[str]] = run_subprocess(
            [interpreter, "--version"], log_stdout=False, log_stderr=False
        )
    except PipxError as error:
        return _EnvironmentHealth(
            environment=venv_dir.name,
            interpreter=str(interpreter),
            status=_HealthStatus.BROKEN,
            error=str(error),
        )
    except OSError as error:
        return _EnvironmentHealth(
            environment=venv_dir.name,
            interpreter=str(interpreter),
            status=_HealthStatus.BROKEN,
            error=f"interpreter could not start: {error.strerror or error}",
        )
    if process.returncode:
        return _EnvironmentHealth(
            environment=venv_dir.name,
            interpreter=str(interpreter),
            status=_HealthStatus.BROKEN,
            error=f"interpreter exited with status {process.returncode}",
        )
    return _EnvironmentHealth(
        environment=venv_dir.name, interpreter=str(interpreter), status=_HealthStatus.HEALTHY, error=None
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _EnvironmentHealth:
    environment: str
    interpreter: str
    status: _HealthStatus
    error: str | None


class _HealthStatus(StrEnum):
    HEALTHY = "healthy"
    BROKEN = "broken"
    MISSING = "missing"


@dataclass(frozen=True, slots=True, kw_only=True)
class HealthData(OperationData):
    """Result data of the health command.

    :ivar environments: the health of each environment.
    """

    environments: tuple[_EnvironmentHealth, ...]


def repair(
    venv_container: VenvContainer, venv_dirs: Iterable[Path], options: ReinstallOptions
) -> OperationResult[RepairData]:
    """Reinstall the environments that are unhealthy or lost their metadata.

    :param venv_container: the container of the environments.
    :param venv_dirs: the directories of the environments to repair.
    :param options: the options of the reinstall.
    :returns: the result listing the repaired and skipped environments and the failures.
    """
    failures: Final[list[_FailedRepair]] = []
    messages: Final[list[OutputMessage]] = []
    repaired: Final[list[_RepairedEnvironment]] = []
    skipped: Final[list[_SkippedRepair]] = []
    for requested in venv_dirs:
        with venv_container.venv_lock(requested) as venv_lock:
            venv_dir = requested
            try:
                venv_dir = recover_reinstall(requested)
                outcome = _repair_environment(venv_dir, venv_lock, options)
            except PipxError as error:
                failures.append(
                    _FailedRepair(
                        environment=venv_dir.name, error=error.raw_message, backend_output=error.backend_output
                    )
                )
                messages.append(
                    OutputMessage(text=f"{venv_dir.name}: {error}", stream=OutputStream.STDERR, level=OutputLevel.ERROR)
                )
            else:
                if isinstance(outcome, _SkippedRepair):
                    skipped.append(outcome)
                    messages.append(OutputMessage(text=f"{venv_dir.name}: healthy"))
                else:
                    repaired.append(outcome)
                    messages.append(OutputMessage(text=f"{venv_dir.name}: repaired"))

    if not messages:
        messages.append(OutputMessage(text="pipx found no environments to repair."))
    return OperationResult(
        command=("repair",),
        data=RepairData(repaired=tuple(repaired), skipped=tuple(skipped)),
        messages=tuple(messages),
        exit_code=ExitCode(1 if failures else 0),
        errors=tuple(
            OperationError(
                code="environment_repair_failed",
                message=failure.error,
                environment=failure.environment,
                backend_output=failure.backend_output,
            )
            for failure in failures
        ),
        succeeded=bool(repaired),
    )


def _repair_environment(
    venv_dir: Path, venv_lock: BaseFileLock, options: ReinstallOptions
) -> _SkippedRepair | _RepairedEnvironment:
    environment = _check_health(venv_dir)
    if (
        environment.status is _HealthStatus.HEALTHY
        and (metadata := PipxMetadata(venv_dir)).read_metadata_version is not None
    ):
        if not (missing := unavailable_shared_resources(metadata, options.local_man_dir)):
            return _SkippedRepair(environment=venv_dir.name, reason="healthy")
        if all(path.exists() for path in missing):
            msg = f"{min(missing)} already exists and does not belong to {venv_dir.name}"
            raise PipxError(msg)
    if environment.status is _HealthStatus.MISSING:
        msg = environment.error or "environment is missing"
        raise PipxError(msg)
    reinstall(venv_dir, options, venv_lock=venv_lock)
    environment = _check_health(venv_dir)
    if environment.status is not _HealthStatus.HEALTHY:
        msg = environment.error or "interpreter remains broken"
        raise PipxError(msg)
    if unavailable := unavailable_shared_resources(PipxMetadata(venv_dir), options.local_man_dir):
        msg = f"Could not expose {min(unavailable)}"
        raise PipxError(msg)
    return _RepairedEnvironment(environment=venv_dir.name, interpreter=environment.interpreter)


@dataclass(frozen=True, slots=True, kw_only=True)
class _RepairedEnvironment:
    environment: str
    interpreter: str


@dataclass(frozen=True, slots=True, kw_only=True)
class _FailedRepair:
    environment: str
    error: str
    backend_output: str


@dataclass(frozen=True, slots=True, kw_only=True)
class _SkippedRepair:
    environment: str
    reason: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RepairData(OperationData):
    """Result data of the repair command.

    :ivar repaired: the environments that were reinstalled.
    :ivar skipped: the environments that were skipped, with the reason.
    """

    repaired: tuple[_RepairedEnvironment, ...]
    skipped: tuple[_SkippedRepair, ...]


__all__ = [
    "HealthData",
    "RepairData",
    "health",
    "repair",
]
