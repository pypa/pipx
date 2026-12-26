from __future__ import annotations

from pipx.animate import animate
from pipx.colors import BOLD, RED
from pipx.constants import ExitCode, FetchPythonOptions
from pipx.emojis import SLEEP

__lazy_modules__ = [
    "contextlib",
    "functools",
    "packaging.requirements",
    "packaging.utils",
    "pathlib",
    "pipx.commands.common",
    "pipx.commands.install",
    "pipx.commands.outdated",
    "pipx.commands.reinstall",
    "pipx.commands.transaction",
    "pipx.fanout",
    "pipx.interpreter",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.redact",
    "pipx.replay_constraints",
    "pipx.script",
    "pipx.shared_libs",
    "pipx.subprocess_runner",
    "pipx.util",
    "pipx.venv",
    "pipx.wrap",
    "tempfile",
]

import logging
from contextlib import ExitStack
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from pipx.commands.common import (
    defer_post_install_actions,
    expose_package_resources,
    expose_shared_resources_in_order,
    get_expected_venv_resource_paths,
    locked_package_message,
    remove_stale_venv_resources,
    validate_expected_apps,
    validate_suffix,
)
from pipx.commands.install import install as install_package
from pipx.commands.outdated import inspect_outdated
from pipx.commands.reinstall import RebuildPublication, reinstall
from pipx.commands.transaction import (
    find_reinstall_backup,
    is_unfinished,
    marked_unfinished,
    missing_reinstall_venvs,
    preserve_venv,
    recover_reinstall,
    reinstall_metadata,
    runs_from_venv,
)
from pipx.fanout import fan_out, locked_in_order
from pipx.interpreter import get_default_python
from pipx.options import (
    CooldownOptions,
    EnvironmentOptions,
    ExistingOptions,
    InstallOptions,
    OutdatedOptions,
    ReinstallOptions,
    ReinstallOverrideOptions,
)
from pipx.package_specifier import (
    installs_editable,
    parse_specifier_for_upgrade,
    valid_pypi_name,
    validate_recorded_source,
    with_recorded_index,
)
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.replay_constraints import add_replay_constraints, preserve_injection_sources, verify_injection_dependencies
from pipx.result import OperationData, OperationError, OperationResult, OutputLevel, OutputMessage, OutputStream
from pipx.script import is_script_spec
from pipx.shared_libs import SHARED_LIBS
from pipx.subprocess_runner import run_subprocess
from pipx.util import PipxError
from pipx.venv import Venv, VenvContainer
from pipx.wrap import unwrapped

if TYPE_CHECKING:
    from collections.abc import Collection

    from filelock import BaseFileLock
    from packaging.specifiers import SpecifierSet

    from pipx.commands.install import InstallData
    from pipx.commands.outdated import OutdatedData
    from pipx.options import UpgradeOptions
    from pipx.pipx_metadata_file import PackageInfo

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def upgrade(venv_dirs: dict[str, Path], options: UpgradeOptions) -> OperationResult[UpgradeData]:
    """Upgrade the packages of the given environments, each under its lock.

    A package that fails does not stop the ones after it.

    :param venv_dirs: the environment directories, keyed by the package spec each was installed from.
    :param options: the options of the upgrade.
    :returns: the result listing the upgraded packages and the failures.
    """
    results: Final[list[_PackageUpgradeResult]] = []
    failures: Final[list[_FailedUpgrade]] = []
    install_messages: Final[list[OutputMessage]] = []
    upgrade_messages: Final[list[OutputMessage]] = []

    for package_spec, venv_dir in venv_dirs.items():
        try:
            specifier = Requirement(package_spec).specifier or None
        except InvalidRequirement:
            specifier = None
        try:
            with VenvContainer(venv_dir.parent).venv_lock(venv_dir) as venv_lock:
                upgraded: Final[tuple[_PackageUpgradeResult, ...]] = _upgrade_venv(
                    venv_dir,
                    options,
                    request=_UpgradeRequest(spec=package_spec, specifier=specifier),
                    venv_lock=venv_lock,
                    messages=install_messages,
                )
        except PipxError as error:
            failures.append(
                _FailedUpgrade(environment=venv_dir.name, error=error.raw_message, backend_output=error.backend_output)
            )
            upgrade_messages.append(OutputMessage(text=str(error), stream=OutputStream.STDERR, level=OutputLevel.ERROR))
            continue
        results.extend(upgraded)
        upgrade_messages.extend(
            message
            for result in upgraded
            for message in _package_messages(result, upgrading_all=False, main_specifier=specifier)
        )

    return OperationResult(
        command=("upgrade",),
        data=UpgradeData(packages=tuple(results), skipped=()),
        messages=(*install_messages, *upgrade_messages),
        exit_code=ExitCode(1 if failures else 0),
        errors=_operation_errors(failures),
        # a package --install added has no upgrade result, so count the failures instead
        succeeded=len(failures) < len(venv_dirs),
    )


def _upgrade_venv(
    venv_dir: Path,
    options: UpgradeOptions,
    *,
    request: _UpgradeRequest,
    venv_lock: BaseFileLock,
    messages: list[OutputMessage],
) -> tuple[_PackageUpgradeResult, ...]:
    if not venv_dir.is_dir() and not is_unfinished(venv_dir):
        if options.install:
            installed: Final[OperationResult[InstallData]] = install_package(
                None,
                None,
                # the venv directory only carries the package name; the original argument keeps any version specifier
                # or extras the user asked to install
                [request.spec or venv_dir.name],
                InstallOptions(
                    local_bin_dir=CTX.bin_dir,
                    local_man_dir=CTX.man_dir,
                    environment=EnvironmentOptions(
                        python=options.python,
                        venv_args=options.venv_args,
                        python_flag_passed=options.python_flag_passed,
                        fetch_python=options.fetch_python,
                    ),
                    existing=ExistingOptions(force=options.force),
                    pip_args=options.pip_args,
                    verbose=options.verbose,
                    backend=options.backend,
                    cooldown=CooldownOptions(cli_days=options.cooldown.days),
                    emit_output=False,
                ),
                venv_lock=venv_lock,
            )
            # install does not raise when it does not render, so surface a failed result here
            if installed.errors:
                raise installed.errors[0].to_error()
            messages.extend(installed.messages)
            return ()
        msg: Final[str] = f"""
            Package is not installed. Expected to find {venv_dir!s}, but it
            does not exist.
            """
        raise PipxError(msg)

    if options.venv_args and not options.install:
        _LOGGER.info("Ignoring %s as not combined with --install", ", ".join(options.venv_args))

    if options.python and not options.install:
        _LOGGER.info("Ignoring --python as not combined with --install")

    venv: Final[Venv] = _repaired_venv(
        venv_dir,
        options,
        venv_lock=venv_lock,
        messages=messages,
    )
    _validate_venv_for_upgrade(venv_dir, venv)
    return _upgrade_venv_packages(venv, options, packages_to_upgrade=None, main_specifier=request.specifier)


def _repaired_venv(
    venv_dir: Path,
    options: UpgradeOptions,
    *,
    venv_lock: BaseFileLock | None,
    messages: list[OutputMessage],
) -> Venv:
    venv_dir = recover_reinstall(venv_dir)
    if is_unfinished(venv_dir):
        _LOGGER.warning("%s was left half changed by an interrupted pipx run; reinstalling it first.", venv_dir.name)
        # rebuild on the Python the environment runs on, which only the interpreter knows on Windows, where the
        # environment's python.exe is a launcher rather than a link
        interrupted: Final[Venv] = Venv(venv_dir)
        base_python: Final[str] = (
            run_subprocess(
                [interrupted.maintenance_python, "-c", "import sys; print(sys._base_executable)"], log_stdout=False
            ).stdout.strip()
            if interrupted.python_path.is_file()
            else get_default_python()
        )
        messages.extend(
            reinstall(
                venv_dir,
                ReinstallOptions(
                    local_bin_dir=CTX.bin_dir,
                    local_man_dir=CTX.man_dir,
                    python=base_python,
                    verbose=options.verbose,
                    fetch_python=(
                        FetchPythonOptions.NEVER
                        if options.install and options.python_flag_passed
                        else options.fetch_python
                    ),
                    backend=options.backend,
                    # the rebuild installs what the upgrade then keeps, so it obeys the upgrade's index and cooldown
                    overrides=ReinstallOverrideOptions(
                        pip_args=options.pip_args,
                        cooldown=options.cooldown,
                        include_injected=options.include_injected,
                        prefer_recorded_injections=False,
                    ),
                ),
                venv_lock=venv_lock,
            ).messages
        )
        venv_dir = venv_dir.with_name(canonicalize_name(venv_dir.name))
    return Venv(venv_dir, verbose=options.verbose, backend=options.backend)


def _validate_venv_for_upgrade(venv_dir: Path, venv: Venv) -> None:
    if not venv.python_path.is_file():
        msg = (
            f"Not upgrading {RED(BOLD(venv_dir.name))}. It has an invalid python interpreter {venv.python_path}.\n"
            f"This usually happens after a system Python upgrade.\n"
            f"To fix, execute: pipx reinstall-all"
        )
        raise PipxError(msg, wrap_message=False)

    if not venv.package_metadata:
        msg = (
            f"Not upgrading {RED(BOLD(venv_dir.name))}. It has no internal pipx metadata.\n"
            "pipx versions before 0.15.0.0 did not record it.\n"
            "Uninstall and install this package to fix it."
        )
        raise PipxError(msg, wrap_message=False)


def _upgrade_venv_packages(
    venv: Venv,
    options: UpgradeOptions,
    *,
    packages_to_upgrade: Collection[str] | None,
    main_specifier: SpecifierSet | None = None,
) -> tuple[_PackageUpgradeResult, ...]:
    main_package: Final[PackageInfo] = venv.pipx_metadata.main_package
    if main_package.lock_file is not None:
        return (
            _PackageUpgradeResult(
                environment=venv.name,
                package=venv.name,
                previous_version=main_package.package_version,
                version=main_package.package_version,
                status=_UpgradeStatus.LOCKED,
                injected=False,
                location=str(venv.root),
                interpreter=venv.pipx_metadata.python_version,
                backend=venv.pipx_metadata.backend,
                suffix=main_package.exposure.suffix,
            ),
        )

    upgrading: Final[bool] = packages_to_upgrade is None or bool(packages_to_upgrade)
    main_pip_args: Final[list[str]] = (
        with_recorded_index(options.pip_args, main_package.pip_args, venv.root, venv.backend_name)
        if upgrading
        else main_package.pip_args
    )

    check_injections: Final[bool] = upgrading and bool(venv.pipx_metadata.injected_packages)
    rollback: Final[bool] = upgrading and (
        check_injections
        or runs_from_venv(venv.root)
        or any(package.expected_apps for package in venv.package_metadata.values())
    )
    publication: Final[RebuildPublication | None] = (
        RebuildPublication.capture(venv, CTX.bin_dir, CTX.man_dir)
        if rollback and venv.pipx_metadata.exposure_enabled
        else None
    )
    with (
        preserve_venv(venv.root, enabled=rollback) as backup,
        marked_unfinished(venv.root),
        defer_post_install_actions(enabled=rollback),
    ):
        results: Final[tuple[_PackageUpgradeResult, ...]] = _upgrade_packages(
            venv, main_pip_args, options, packages_to_upgrade=packages_to_upgrade, main_specifier=main_specifier
        )
        if check_injections:
            verify_injection_dependencies(venv)
        if publication is not None:
            packages: Final[list[str]] = [
                name
                for result in results
                if result.status in {_UpgradeStatus.UPGRADED, _UpgradeStatus.UNCHANGED}
                and (
                    (name := result.package.removesuffix(result.suffix)) in (packages_to_upgrade or ())
                    or packages_to_upgrade is None
                )
            ]
            publication.commit(backup, venv, packages, force_packages=set(packages) if options.force else set())
        return results


@dataclass(frozen=True, slots=True, kw_only=True)
class _PackageUpgradeResult:
    environment: str
    package: str
    previous_version: str
    version: str
    status: _UpgradeStatus
    injected: bool
    location: str
    interpreter: str | None
    backend: str
    suffix: str
    source: str | None = None


class _UpgradeStatus(StrEnum):
    LOCKED = "locked"
    PINNED = "pinned"
    UNCHANGED = "unchanged"
    UPGRADED = "upgraded"


def _upgrade_packages(
    venv: Venv,
    main_pip_args: list[str],
    options: UpgradeOptions,
    *,
    packages_to_upgrade: Collection[str] | None,
    main_specifier: SpecifierSet | None,
) -> tuple[_PackageUpgradeResult, ...]:
    package_names: Final[list[str]] = [venv.main_package_name]
    if options.include_injected:
        package_names.extend(
            package_name for package_name in venv.package_metadata if package_name != venv.main_package_name
        )

    selected: Final[set[str]] = (
        set(package_names) if packages_to_upgrade is None else set(package_names).intersection(packages_to_upgrade)
    )
    # checked before the cooldown write and the first upgrade, so a refused source changes nothing
    selected_pip_args: Final[dict[str, list[str]]] = {}
    packages = venv.package_metadata
    for name in selected:
        package = packages[name]
        if not package.pinned:
            validate_recorded_source(package.package_or_url, venv.root)
        selected_pip_args[name] = (
            main_pip_args
            if name == venv.main_package_name
            else with_recorded_index(options.pip_args, package.pip_args, venv.root, venv.backend_name)
        )
    cooldown_days: Final[int | None] = options.cooldown.days
    venv.check_upgrade_cutoffs(selected_pip_args, cooldown_days)
    if cooldown_days is not None:
        cooldown_packages: Final[tuple[str, ...]] = tuple(
            package_name
            for package_name in package_names
            if package_name not in selected
            and not venv.package_metadata[package_name].pinned
            and venv.package_metadata[package_name].cooldown_days != cooldown_days
        )
        venv.check_upgrade_cutoffs(
            {name: venv.package_metadata[name].pip_args for name in cooldown_packages}, cooldown_days
        )
        for package_name in cooldown_packages:
            updated: Final[PackageInfo] = replace(venv.package_metadata[package_name], cooldown_days=cooldown_days)
            if package_name == venv.main_package_name:
                venv.pipx_metadata.main_package = updated
            else:
                venv.pipx_metadata.injected_packages[package_name] = updated
        if cooldown_packages:
            venv.pipx_metadata.write()
    if selected:
        venv.check_upgrade_shared_libs(pip_args=main_pip_args, verbose=options.verbose)
        venv.upgrade_packaging_libraries(main_pip_args)
    return _upgrade_selected_packages(venv, package_names, selected_pip_args, options, main_specifier)


def _upgrade_selected_packages(
    venv: Venv,
    package_names: list[str],
    selected_pip_args: dict[str, list[str]],
    options: UpgradeOptions,
    main_specifier: SpecifierSet | None,
) -> tuple[_PackageUpgradeResult, ...]:
    results: Final[list[_PackageUpgradeResult]] = []
    with ExitStack() as cleanup:
        constraint_file: Path | None = None
        if main_specifier is not None and venv.main_package_name in selected_pip_args:
            constraint_file = Path(cleanup.enter_context(TemporaryDirectory())) / "constraints.txt"
            constraint_file.write_text(f"{venv.main_package_name}{main_specifier}\n", encoding="utf-8")
        for package_name in package_names:
            if package_name not in selected_pip_args:
                status = (
                    _UpgradeStatus.PINNED if venv.package_metadata[package_name].pinned else _UpgradeStatus.UNCHANGED
                )
                results.append(_package_result(venv, package_name, status))
                continue
            results.append(
                _upgrade_package(
                    venv,
                    package_name,
                    selected_pip_args[package_name],
                    options,
                    constraint_file if package_name == venv.main_package_name else None,
                )
            )
    return tuple(results)


def _package_result(venv: Venv, package_name: str, status: _UpgradeStatus) -> _PackageUpgradeResult:
    package_metadata: Final[PackageInfo] = venv.package_metadata[package_name]
    return _PackageUpgradeResult(
        environment=venv.name,
        package=f"{package_metadata.package}{package_metadata.exposure.suffix}",
        previous_version=package_metadata.package_version,
        version=package_metadata.package_version,
        status=status,
        injected=package_name != venv.main_package_name,
        location=str(venv.root),
        interpreter=venv.pipx_metadata.python_version,
        backend=venv.pipx_metadata.backend,
        source=_local_source(package_metadata),
        suffix=package_metadata.exposure.suffix,
    )


def _local_source(package_metadata: PackageInfo) -> str | None:
    if package_metadata.package_or_url is not None and valid_pypi_name(package_metadata.package_or_url) is None:
        return redact_url_credentials(package_metadata.package_or_url)
    return None


def _upgrade_package(
    venv: Venv,
    package_name: str,
    pip_args: list[str],
    options: UpgradeOptions,
    constraint_file: Path | None,
) -> _PackageUpgradeResult:
    package_metadata: Final[PackageInfo] = venv.package_metadata[package_name]
    if package_metadata.package_or_url is None:
        msg: Final[str] = f"Internal Error: package {package_name} has corrupt pipx metadata."
        raise PipxError(msg)
    if package_metadata.pinned:
        return _package_result(venv, package_name, _UpgradeStatus.PINNED)

    package_spec: Final[str] = parse_specifier_for_upgrade(package_metadata.package_or_url)
    is_main: Final[bool] = package_name == venv.main_package_name
    if constraint_file is not None and is_main and valid_pypi_name(package_spec) is None:
        msg = f"Cannot apply a version specifier to {venv.name}, which was installed from a direct source."
        raise PipxError(msg)
    previous_resource_paths: Final[set[Path]] = get_expected_venv_resource_paths(venv, CTX.bin_dir, CTX.man_dir)
    cooldown_days: Final[int | None] = options.cooldown.days
    with preserve_injection_sources(
        venv, package_name, enabled=bool(venv.pipx_metadata.injected_packages)
    ) as protected:
        constraints: Final[list[str]] = []
        add_replay_constraints(constraints, constraint_file)
        add_replay_constraints(constraints, protected)
        venv.upgrade_package(
            package_name,
            package_spec,
            pip_args,
            exposure=package_metadata.exposure,
            is_main_package=is_main,
            upgrade_only_pip_args=constraints,
            expected_apps=package_metadata.expected_apps,
            cooldown_days=cooldown_days if cooldown_days is not None else package_metadata.cooldown_days,
        )

    upgraded_metadata: Final[PackageInfo] = venv.package_metadata[package_name]
    validate_expected_apps(venv, package_name, upgraded_metadata.expected_apps)
    if venv.pipx_metadata.exposure_enabled:
        expose_package_resources(upgraded_metadata, CTX.bin_dir, CTX.man_dir, force=options.force)
        remove_stale_venv_resources(previous_resource_paths, venv, CTX.bin_dir, CTX.man_dir)

    return _PackageUpgradeResult(
        environment=venv.name,
        package=f"{upgraded_metadata.package}{upgraded_metadata.exposure.suffix}",
        previous_version=package_metadata.package_version,
        version=upgraded_metadata.package_version,
        status=(
            _UpgradeStatus.UNCHANGED
            if package_metadata.package_version == upgraded_metadata.package_version
            else _UpgradeStatus.UPGRADED
        ),
        injected=package_name != venv.main_package_name,
        location=str(venv.root),
        interpreter=venv.pipx_metadata.python_version,
        backend=venv.pipx_metadata.backend,
        source=_local_source(upgraded_metadata),
        suffix=upgraded_metadata.exposure.suffix,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _UpgradeRequest:
    spec: str
    specifier: SpecifierSet | None


@dataclass(frozen=True, slots=True, kw_only=True)
class _FailedUpgrade:
    environment: str
    error: str
    backend_output: str = ""


def _package_messages(
    result: _PackageUpgradeResult, *, upgrading_all: bool, main_specifier: SpecifierSet | None = None
) -> tuple[OutputMessage, ...]:
    if result.status is _UpgradeStatus.LOCKED:
        return (OutputMessage(text=locked_package_message(result.environment)),)
    if result.status is _UpgradeStatus.PINNED:
        subject: Final[str] = (
            f"package {result.package} in venv {result.environment}"
            if result.injected
            else f"package {result.environment}"
        )
        return (
            OutputMessage(
                text=f"Not upgrading pinned {subject}. Run `pipx unpin {result.environment}` to unpin it.",
                stream=OutputStream.LOG,
            ),
        )
    if result.status is _UpgradeStatus.UNCHANGED:
        if upgrading_all:
            return ()
        if result.source is not None:
            return (
                OutputMessage(
                    text=unwrapped(
                        f"""
                        {result.package} is unchanged at version {result.previous_version}
                        because it is installed from the local source {result.source};
                        no package index was checked.
                        """
                    ),
                    wrap_indent="",
                ),
                *(() if result.injected or is_script_spec(result.source) else _index_reinstall_hint(result)),
            )
        if main_specifier is None:
            version_message = f"is already at latest version {result.previous_version}"
        elif result.injected:
            version_message = f"is unchanged at version {result.previous_version}"
        else:
            version_message = f"is unchanged at version {result.previous_version} (requested {main_specifier})"
        return (
            OutputMessage(
                text=unwrapped(
                    f"""
                    {result.package} {version_message}
                    (location: {result.location})
                    """
                ),
                wrap_indent="",
            ),
        )
    return (
        OutputMessage(
            text=unwrapped(
                f"""
                upgraded package {result.package} from {result.previous_version} to
                {result.version} (location: {result.location})
                """
            ),
            wrap_indent="",
        ),
    )


def _index_reinstall_hint(result: _PackageUpgradeResult) -> tuple[OutputMessage, ...]:
    if canonicalize_name(result.package) != Path(result.location).name:
        return ()
    try:
        suffix = validate_suffix(result.suffix)
    except PipxError:
        return ()
    package_name: Final[str] = canonicalize_name(result.package.removesuffix(suffix))
    suffix_option: Final[str] = f"--suffix={suffix} " if suffix else ""
    # not wrapped, so the command stays on one line for a user to copy
    return (
        OutputMessage(
            text=f"To track index releases, reinstall by package name.\n"
            f"pipx install --force {suffix_option}{package_name}"
        ),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class UpgradeData(OperationData):
    """Result data of the upgrade commands.

    :ivar packages: the upgrade results of the packages.
    :ivar skipped: the packages that were skipped, with the reason.
    """

    packages: tuple[_PackageUpgradeResult, ...]
    skipped: tuple[_SkippedUpgrade, ...]


def _operation_errors(failures: Collection[_FailedUpgrade]) -> tuple[OperationError, ...]:
    return tuple(
        OperationError(
            code="package_upgrade_failed",
            message=failure.error,
            environment=failure.environment,
            backend_output=failure.backend_output,
        )
        for failure in failures
    )


def upgrade_all(venv_container: VenvContainer, options: UpgradeOptions) -> OperationResult[UpgradeData]:
    """Upgrade every environment that has a newer version of its package.

    :param venv_container: the container of the environments.
    :param options: the options of the upgrade.
    :returns: the result listing the upgraded packages and the skipped ones.
    """
    with animate("checking for updates", do_animation=not options.verbose):
        outdated: Final[OutdatedData] = inspect_outdated(
            venv_container,
            OutdatedOptions(
                include_injected=options.include_injected,
                upgradable_only=True,
                pip_args=options.pip_args,
                skip=options.skip,
                backend=options.backend,
            ),
        )
    candidates: Final[set[tuple[str, str]]] = {
        (package.environment, package.package) for package in outdated.packages
    } | {
        (package.environment, package.package)
        for package in outdated.skipped
        if package.reason in {"editable", "non-index"}
    }
    check_failures: Final[dict[str, list[_FailedUpgrade]]] = {}
    for failure in outdated.failures:
        check_failures.setdefault(failure.environment, []).append(
            _FailedUpgrade(environment=failure.environment, error=failure.error, backend_output=failure.backend_output)
        )

    venv_dirs: Final[list[Path]] = [*venv_container.iter_venv_dirs(), *sorted(missing_reinstall_venvs())]
    with expose_shared_resources_in_order(
        (reinstall_metadata(venv_dir) for venv_dir in venv_dirs), CTX.bin_dir, CTX.man_dir
    ):
        venv_upgrades: Final[list[_VenvUpgrade]] = fan_out(
            [
                partial(
                    _upgrade_listed_venv,
                    venv_container,
                    venv_dir,
                    options,
                    candidates=candidates,
                    check_failures=check_failures,
                )
                for venv_dir in venv_dirs
            ],
            sequential=options.verbose,
            interrupted=lambda index: _interrupted_upgrade(venv_dirs[index]),
        )
    failures: Final[list[_FailedUpgrade]] = []
    interrupted: Final[list[str]] = []
    messages: Final[list[OutputMessage]] = []
    results: Final[list[_PackageUpgradeResult]] = []
    skipped: Final[list[_SkippedUpgrade]] = []
    reported_errors: Final[set[str]] = set()
    for venv_upgrade in venv_upgrades:
        interrupted.extend(venv_upgrade.interrupted)
        for message in venv_upgrade.messages:
            if message.level is OutputLevel.ERROR:
                if message.text in reported_errors:
                    continue
                reported_errors.add(message.text)
            messages.append(message)
        results.extend(venv_upgrade.results)
        skipped.extend(venv_upgrade.skipped)
        failures.extend(venv_upgrade.failures)
    if not any(result.status is _UpgradeStatus.UPGRADED for result in results):
        messages.append(OutputMessage(text=f"No packages upgraded after running 'pipx upgrade-all' {SLEEP}"))
    if failures:
        failed: Final[str] = ",".join(failure.environment for failure in failures)
        messages.append(
            OutputMessage(
                text=f"The following package(s) failed to upgrade: {failed}",
                stream=OutputStream.STDERR,
                level=OutputLevel.ERROR,
            )
        )
    if interrupted:
        messages.append(
            OutputMessage(
                text=f"Interrupted before upgrading: {','.join(interrupted)}",
                stream=OutputStream.STDERR,
                level=OutputLevel.ERROR,
            )
        )
    return OperationResult(
        command=("upgrade-all",),
        data=UpgradeData(packages=tuple(results), skipped=tuple(skipped)),
        messages=tuple(messages),
        exit_code=ExitCode(1 if failures or interrupted else 0),
        errors=_operation_errors(failures),
        succeeded=bool(results or skipped),
    )


def _upgrade_listed_venv(
    venv_container: VenvContainer,
    venv_dir: Path,
    options: UpgradeOptions,
    *,
    candidates: set[tuple[str, str]],
    check_failures: dict[str, list[_FailedUpgrade]],
) -> _VenvUpgrade:
    if venv_dir.name in options.skip:
        return _VenvUpgrade(skipped=(_SkippedUpgrade(environment=venv_dir.name, reason="requested"),))
    with locked_in_order(venv_container.venv_lock(venv_dir)) as venv_lock:
        messages: Final[list[OutputMessage]] = []
        try:  # ruff:ignore[too-many-statements-in-try-clause]  # inspection, recovery and upgrade report failures together
            recovering: Final[bool] = find_reinstall_backup(venv_dir) is not None
            # A recovered environment differs from the one the initial scan inspected.
            checked: Final[bool] = not recovering and not is_unfinished(venv_dir)
            venv: Final[Venv] = _repaired_venv(
                venv_dir,
                options,
                venv_lock=venv_lock,
                messages=messages,
            )
            if installs_editable(venv.pipx_metadata.main_package.pip_args, venv.main_package_name):
                return _VenvUpgrade(
                    messages=tuple(messages),
                    skipped=(_SkippedUpgrade(environment=venv_dir.name, reason="editable"),),
                )
            _validate_venv_for_upgrade(venv_dir, venv)
            if (
                checked
                and venv.pipx_metadata.main_package.lock_file is None
                and (errors := check_failures.get(venv.name))
            ):
                return _failed_checks(venv.name, errors, messages)
            package_results: Final[tuple[_PackageUpgradeResult, ...]] = _upgrade_venv_packages(
                venv,
                options,
                packages_to_upgrade=None
                if recovering
                else {
                    package_name
                    for package_name, package in venv.package_metadata.items()
                    if (package_name == venv.main_package_name or options.include_injected)
                    and (venv.name, f"{package_name}{package.exposure.suffix}") in candidates
                },
            )
        except PipxError as error:
            messages.append(OutputMessage(text=str(error), stream=OutputStream.STDERR, level=OutputLevel.ERROR))
            return _VenvUpgrade(
                messages=tuple(messages),
                failures=(
                    _FailedUpgrade(
                        environment=venv_dir.name, error=error.raw_message, backend_output=error.backend_output
                    ),
                ),
            )
    return _VenvUpgrade(
        messages=(
            *messages,
            *(message for result in package_results for message in _package_messages(result, upgrading_all=True)),
        ),
        results=package_results,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _VenvUpgrade:
    messages: tuple[OutputMessage, ...] = ()
    results: tuple[_PackageUpgradeResult, ...] = ()
    skipped: tuple[_SkippedUpgrade, ...] = ()
    failures: tuple[_FailedUpgrade, ...] = ()
    interrupted: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class _SkippedUpgrade:
    environment: str
    reason: str


def _failed_checks(name: str, errors: list[_FailedUpgrade], messages: list[OutputMessage]) -> _VenvUpgrade:
    messages.extend(
        OutputMessage(text=error.error, stream=OutputStream.STDERR, level=OutputLevel.ERROR) for error in errors
    )
    return _VenvUpgrade(
        messages=tuple(messages),
        failures=(
            _FailedUpgrade(
                environment=name,
                error="\n".join(error.error for error in errors),
                backend_output="\n".join(error.backend_output for error in errors if error.backend_output),
            ),
        ),
    )


def _interrupted_upgrade(venv_dir: Path) -> _VenvUpgrade:
    if not is_unfinished(venv_dir):
        return _VenvUpgrade(interrupted=(venv_dir.name,))
    error: Final[str] = (
        f"Interrupted while upgrading {venv_dir.name}; the next `pipx upgrade-all`, `pipx upgrade {venv_dir.name}` or "
        f"`pipx reinstall {venv_dir.name}` reinstalls it."
    )
    return _VenvUpgrade(
        messages=(OutputMessage(text=error, stream=OutputStream.STDERR, level=OutputLevel.ERROR),),
        failures=(_FailedUpgrade(environment=venv_dir.name, error=error),),
    )


def upgrade_shared(pip_args: list[str], *, verbose: bool) -> OperationResult[SharedData]:
    """Upgrade the shared libraries that pipx's own environment uses.

    :param pip_args: extra arguments for pip.
    :param verbose: show the output of pip.
    :returns: the result with the location of the shared libraries.
    :raises PipxError: when the shared libraries cannot be upgraded.
    """
    # pip-backed installs use this environment regardless of the installed environments' backends
    SHARED_LIBS.upgrade(verbose=verbose, pip_args=pip_args, raises=True)
    return OperationResult(
        command=("upgrade-shared",),
        data=SharedData(location=str(SHARED_LIBS.root)),
        messages=(OutputMessage(text=f"Upgraded the shared libraries in {SHARED_LIBS.root}."),),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class SharedData(OperationData):
    """Result data of the upgrade-shared command.

    :ivar location: the directory of the shared libraries.
    """

    location: str


__all__ = [
    "SharedData",
    "UpgradeData",
    "upgrade",
    "upgrade_all",
    "upgrade_shared",
]
