from __future__ import annotations

from pipx.constants import ExitCode

__lazy_modules__ = [
    "concurrent.futures",
    "contextvars",
    "functools",
    "packaging.utils",
    "pathlib",
    "pipx",
    "pipx.commands.transaction",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.util",
    "pipx.venv",
    "pipx.wrap",
]

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final

from packaging.utils import canonicalize_name

from pipx import shared_libs
from pipx.commands.transaction import find_reinstall_backup
from pipx.options import OutdatedOptions
from pipx.package_specifier import (
    absolute_path_pip_args,
    changeable_recorded_source,
    extract_index_connection_options,
    installs_editable,
    kept_recorded_pip_args,
    reject_empty_path_options,
    valid_pypi_name,
)
from pipx.result import (
    JsonValue,
    OperationData,
    OperationError,
    OperationResult,
    OutputLevel,
    OutputMessage,
    OutputStream,
)
from pipx.util import PipxError
from pipx.venv import Venv, VenvContainer
from pipx.wrap import escape_control_chars

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from pipx.backends import OutdatedPackage
    from pipx.pipx_metadata_file import PackageInfo


def list_outdated(
    venv_container: VenvContainer,
    venv_dirs: Collection[Path],
    *,
    include_injected: bool,
) -> OperationResult[OutdatedData]:
    """List the packages of the given environments that have a newer version.

    :param venv_container: the container of the environments.
    :param venv_dirs: the directories of the environments to check.
    :param include_injected: whether to check the injected packages too.
    :returns: the result listing the outdated packages.
    """
    data: Final[OutdatedData] = inspect_outdated(
        venv_container, OutdatedOptions(include_injected=include_injected), venv_dirs=venv_dirs
    )
    messages: Final[list[OutputMessage]] = [
        OutputMessage(
            text=failure.display_message(),
            stream=OutputStream.STDERR,
            level=OutputLevel.ERROR,
        )
        for failure in data.failures
    ]
    messages.extend(_package_message(package) for package in data.packages)
    if not data.packages and not data.failures:
        messages.append(
            OutputMessage(
                text="pipx found no available upgrades."
                if data.packages_checked
                else "pipx found no index packages to check."
            )
        )
    return OperationResult(
        command=("list",),
        data=data,
        messages=tuple(messages),
        exit_code=ExitCode(1 if data.failures else 0),
        errors=tuple(
            OperationError(
                code="environment_outdated_check_failed", message=failure.error, environment=failure.environment
            )
            for failure in data.failures
        ),
        succeeded=bool(data.packages),
    )


def inspect_outdated(
    venv_container: VenvContainer, options: OutdatedOptions, *, venv_dirs: Collection[Path] | None = None
) -> OutdatedData:
    """Find the environments and packages that have a newer version.

    :param venv_container: the container of the environments.
    :param options: the options of the check.
    :param venv_dirs: the directories of the environments to check, all of them when None.
    :returns: the outdated packages, the skipped packages and the environments that failed the check.
    """
    selected_venv_dirs: Final[tuple[Path, ...]] = tuple(
        sorted(
            venv_dir
            for venv_dir in (venv_container.iter_venv_dirs() if venv_dirs is None else venv_dirs)
            if venv_dir.name not in options.skip
        )
    )
    checks = list(_list_environments_outdated(venv_container, selected_venv_dirs, options))
    # A later index or another app may have supplied the wheel that repaired shared pip.
    retry = [index for index, check in enumerate(checks) if any(error.repair_failed for error in check.failures)]
    if retry and not shared_libs.SHARED_LIBS.pip_below_floor():
        for index in retry:
            checks[index] = _list_environment_outdated(venv_container, selected_venv_dirs[index], options)
    packages: Final[tuple[_OutdatedPackage, ...]] = tuple(
        sorted(
            (package for check in checks for package in check.packages),
            key=lambda package: (package.environment, package.package),
        )
    )
    failures: Final[tuple[_FailedEnvironment, ...]] = tuple(
        sorted(
            (failure for check in checks for failure in check.failures),
            key=lambda failure: (failure.environment, failure.error),
        )
    )
    skipped: Final[tuple[_SkippedPackage, ...]] = tuple(
        sorted(
            (package for check in checks for package in check.skipped),
            key=lambda package: (package.environment, package.package),
        )
    )
    return OutdatedData(
        packages_checked=sum(check.packages_checked for check in checks),
        packages=packages,
        skipped=skipped,
        failures=failures,
    )


def _list_environments_outdated(
    venv_container: VenvContainer, venv_dirs: tuple[Path, ...], options: OutdatedOptions
) -> tuple[_EnvironmentOutdated, ...]:
    if not venv_dirs:
        return ()
    check: Final[Callable[[Path], _EnvironmentOutdated]] = partial(
        _list_environment_outdated, venv_container, options=options
    )
    if len(venv_dirs) == 1:
        return (check(venv_dirs[0]),)
    with ThreadPoolExecutor(max_workers=min(8, len(venv_dirs))) as executor:
        contexts = (copy_context() for _ in venv_dirs)
        return tuple(executor.map(lambda context, path: context.run(check, path), contexts, venv_dirs))


def _list_environment_outdated(
    venv_container: VenvContainer, venv_dir: Path, options: OutdatedOptions
) -> _EnvironmentOutdated:
    with venv_container.locked_venv_dir(venv_dir, allow_permission_error=not options.upgradable_only):
        if (pending := find_reinstall_backup(venv_dir)) is not None:
            name: Final[str] = pending[0].name
            message: Final[str] = f"Reinstall was interrupted. Run `pipx reinstall {name}` to recover the environment."
            return _EnvironmentOutdated(failures=(_FailedEnvironment(environment=name, error=message),))
        if not venv_dir.is_dir():
            return _EnvironmentOutdated()
        return _list_venv_outdated(
            Venv(venv_dir, backend=options.backend),
            include_injected=options.include_injected,
            upgradable_only=options.upgradable_only,
            pip_args=options.pip_args,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class _EnvironmentOutdated:
    packages_checked: int = 0
    packages: tuple[_OutdatedPackage, ...] = ()
    skipped: tuple[_SkippedPackage, ...] = ()
    failures: tuple[_FailedEnvironment, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class _FailedEnvironment:
    environment: str
    error: str
    backend_error: bool = False
    repair_failed: bool = False
    backend_output: str = ""

    def display_message(self) -> str:
        error = (
            "\n".join(map(escape_control_chars, self.error.split("\n")))
            if self.backend_error
            else escape_control_chars(self.error)
        )
        return f"{escape_control_chars(self.environment)}: {error}"


def _list_venv_outdated(
    venv: Venv,
    *,
    include_injected: bool,
    upgradable_only: bool,
    pip_args: Sequence[str],
) -> _EnvironmentOutdated:
    if not venv.python_path.is_file():
        message: Final[str] = f"Invalid python interpreter {venv.python_path}. To fix, execute: pipx reinstall-all"
        return _EnvironmentOutdated(failures=(_FailedEnvironment(environment=venv.name, error=message),))
    if not venv.package_metadata:
        return _EnvironmentOutdated(
            failures=(_FailedEnvironment(environment=venv.name, error="Missing internal pipx metadata."),)
        )
    if upgradable_only and venv.pipx_metadata.main_package.lock_file is not None:
        return _EnvironmentOutdated()

    given: Final[list[str]] = list(pip_args)
    connection: Final[list[str]] = extract_index_connection_options(given)
    given_index_args: Final[list[str]] = absolute_path_pip_args(connection, Path.cwd()) if connection else []
    failures: Final[list[_FailedEnvironment]] = []
    packages: Final[list[_OutdatedPackage]] = []
    packages_by_index: Final[dict[tuple[str, ...], dict[str, PackageInfo]]] = {}
    skipped: Final[list[_SkippedPackage]] = []
    for package_name, package_info in venv.package_metadata.items():
        if package_name != venv.main_package_name and not include_injected:
            continue
        display_name: Final[str] = f"{package_name}{package_info.exposure.suffix}"
        if package_info.package_or_url is None:
            failures.append(
                _FailedEnvironment(environment=venv.name, error=f"Package {display_name} has corrupt pipx metadata.")
            )
        elif upgradable_only and package_info.pinned:
            continue
        elif installs_editable(package_info.pip_args, package_name):
            skipped.append(_SkippedPackage(environment=venv.name, package=display_name, reason="editable"))
        elif valid_pypi_name(package_info.package_or_url) is None:
            skipped.append(_SkippedPackage(environment=venv.name, package=display_name, reason="non-index"))
        else:
            try:
                index_key: Final[tuple[str, ...]] = _outdated_index_key(
                    venv, package_info, given, given_index_args, display_name
                )
                packages_by_index.setdefault(index_key, {})[canonicalize_name(package_name)] = package_info
            except PipxError as error:
                failures.append(_FailedEnvironment(environment=venv.name, error=str(error)))

    for index_args, package_infos in packages_by_index.items():
        index_packages, index_failures = _collect_outdated(venv, index_args, package_infos, upgrading=upgradable_only)
        packages.extend(index_packages)
        failures.extend(index_failures)
    return _EnvironmentOutdated(
        packages_checked=sum(len(package_infos) for package_infos in packages_by_index.values()),
        packages=tuple(packages),
        skipped=tuple(skipped),
        failures=tuple(failures),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _SkippedPackage:
    environment: str
    package: str
    reason: str


def _outdated_index_key(
    venv: Venv, package: PackageInfo, given: list[str], given_index_args: list[str], display_name: str
) -> tuple[str, ...]:
    kept: Final[list[str]] = kept_recorded_pip_args(given, package.pip_args, venv.backend_name, venv.backend_name)
    if (source := changeable_recorded_source(kept, venv.root)) is not None:
        msg = (
            f"refusing to check {display_name} for updates through {source}, and with it the versions "
            "reported. Move the file or directory to a place only you and root can change."
        )
        raise PipxError(msg, wrap_message=False)
    return (*extract_index_connection_options(kept), *given_index_args)


def _collect_outdated(
    venv: Venv,
    index_args: tuple[str, ...],
    package_infos: dict[str, PackageInfo],
    *,
    upgrading: bool,
) -> tuple[list[_OutdatedPackage], list[_FailedEnvironment]]:
    arguments = list(index_args)
    try:
        reject_empty_path_options(arguments)
    except PipxError as error:
        return [], [_FailedEnvironment(environment=venv.name, error=str(error), backend_error=True)]
    if upgrading and venv.uses_shared_libs:
        try:
            shared_libs.SHARED_LIBS.repair_for_upgrade(arguments)
        except PipxError as error:
            return [], [
                _FailedEnvironment(
                    environment=venv.name, error=str(error), repair_failed=True, backend_output=error.backend_output
                )
            ]
    try:
        outdated: Final[list[OutdatedPackage]] = list(venv.list_outdated_packages(arguments, package_infos))
    except PipxError as error:
        return [], [_FailedEnvironment(environment=venv.name, error=str(error), backend_error=True)]
    return [
        _OutdatedPackage(
            environment=venv.name,
            package=f"{managed_package.package}{managed_package.exposure.suffix}",
            version=package.version,
            latest_version=package.latest_version,
            injected=managed_package.package != venv.main_package_name,
            pinned=managed_package.pinned,
        )
        for package in outdated
        if (managed_package := package_infos.get(canonicalize_name(package.name))) is not None
    ], []


@dataclass(frozen=True, slots=True, kw_only=True)
class _OutdatedPackage:
    environment: str
    package: str
    version: str
    latest_version: str
    injected: bool
    pinned: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class OutdatedData(OperationData):
    """Result data of the outdated command.

    :ivar packages_checked: the number of packages that were checked.
    :ivar packages: the packages that are outdated.
    :ivar skipped: the packages that were skipped, with the reason.
    :ivar failures: the environments that could not be checked.
    """

    packages_checked: int
    packages: tuple[_OutdatedPackage, ...]
    skipped: tuple[_SkippedPackage, ...]
    failures: tuple[_FailedEnvironment, ...]

    def to_dict(self) -> dict[str, JsonValue]:
        """Return the result data without the failures, which the JSON output omits.

        :returns: the result data as a dictionary.
        """
        # the envelope reports failures as top-level errors, and upgrade still reads the field; the base is named
        # because a slots dataclass breaks zero-argument super() before Python 3.14
        data: Final[dict[str, JsonValue]] = OperationData.to_dict(self)
        del data["failures"]
        return data


def _package_message(package: _OutdatedPackage) -> OutputMessage:
    subject: Final[str] = (
        f"{package.package} (injected in {package.environment})" if package.injected else package.package
    )
    return OutputMessage(
        text=(
            f"{escape_control_chars(subject)}{' [pinned]' if package.pinned else ''}: "
            f"{escape_control_chars(package.version)} -> {escape_control_chars(package.latest_version)}"
        )
    )


__all__ = [
    "OutdatedData",
    "inspect_outdated",
    "list_outdated",
]
